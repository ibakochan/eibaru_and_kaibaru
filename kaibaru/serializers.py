from rest_framework import serializers
from .models import TicketPurchase, TicketType, TicketPackage, Reservation, Event, EventAddon, EventPrice, EventReservation, MemberRecord, MembershipPlanGroup, MemberPricingAdjustment, Discount, DiscountCondition, Member, Club, ClubNews, Lesson, Participation, SlateImage, JoinRequest, JoinRequestLevel, InvoiceItem, Invoice, Subscription, SubscriptionItem, LevelSystem
from types import SimpleNamespace
from django.core.exceptions import ValidationError as DjangoValidationError

from google.cloud import storage
from django.db.models import Q
from .permissions import IsSuperuser
from django.utils import timezone
from django.utils.timezone import now

from collections import defaultdict

import json
import re
from django.db.models import Sum
from datetime import date

from .club_access import UNSUBSCRIBED_DELETE_DAYS, unsubscribed_open_days
from .club_language import pick



from .models import MembershipPlan

from django.db import transaction
from .rules_plans import enforce_membership_plan_invariants
from .rules_subscriptions import plan_price_edit_block
from .rules_eligibility import assert_member_eligible_for_plan
from .user_errors import format_validation_error
from .level_progress import (
    clean_level_names,
    clean_milestones,
    member_level_data,
    member_levels_data,
    sync_join_request_levels,
    sync_member_levels,
)

from django.utils.timezone import now

NOW = now()


def other_owned_club_subdomains_map(club, members):
    """user_id -> subdomains of other clubs under the same owner."""
    user_ids = {member.user_id for member in members if member.user_id}
    if not user_ids:
        return {}

    rows = (
        Member.objects.filter(
            user_id__in=user_ids,
            club__owner_id=club.owner_id,
            club__is_deleted=False,
        )
        .exclude(club_id=club.id)
        .values_list("user_id", "club__subdomain")
        .distinct()
    )
    result = defaultdict(list)
    for user_id, subdomain in rows:
        if not subdomain or subdomain in result[user_id]:
            continue
        result[user_id].append(subdomain)
    return dict(result)


class BlankableIntegerField(serializers.IntegerField):
    def to_internal_value(self, data):
        if data in ("", None, "null"):
            if self.allow_null:
                return None
        return super().to_internal_value(data)


class BlankableIdListField(serializers.ListField):
    """A list of whole numbers where blank entries are ignored.

    A form that sends an empty value (`instructor_ids=`) means "nobody", which
    must not fail as an invalid integer at position 0.
    """

    child = serializers.IntegerField()

    def to_internal_value(self, data):
        if isinstance(data, str):
            data = data.split(",")
        if isinstance(data, (list, tuple)):
            data = [
                item
                for item in data
                if item not in (None, "", "null")
                and not (isinstance(item, str) and not item.strip())
            ]
        return super().to_internal_value(data)


def validate_age_range_attrs(attrs, instance=None):
    age_min = (
        attrs["age_min"]
        if "age_min" in attrs
        else (instance.age_min if instance else None)
    )
    age_max = (
        attrs["age_max"]
        if "age_max" in attrs
        else (instance.age_max if instance else None)
    )

    if (
        age_min is not None
        and age_max is not None
        and age_min > age_max
    ):
        raise serializers.ValidationError({
            "age_max": "最大年齢は最小年齢以上にしてください。"
        })


def validate_reservation_cap_attrs(attrs, instance=None):
    cap_fields = (
        "member_reservation_max_count",
        "visitor_reservation_max_count",
    )
    day_fields = (
        "member_reservation_max_days_ahead",
        "visitor_reservation_max_days_ahead",
    )

    errors = {}

    for field in cap_fields:
        value = (
            attrs[field]
            if field in attrs
            else (getattr(instance, field, None) if instance else None)
        )
        if value is not None and value < 1:
            errors[field] = "予約上限は1以上にしてください。"

    for field in day_fields:
        value = (
            attrs[field]
            if field in attrs
            else (getattr(instance, field, None) if instance else None)
        )
        if value is not None and value < 0:
            errors[field] = "予約できる日数は0以上にしてください。"

    if errors:
        raise serializers.ValidationError(errors)


def validate_allowed_gender_value(value):
    """Blank means no gender restriction; anything else must be a known gender."""
    if value in ("", None):
        return None
    if value not in ("male", "female"):
        raise serializers.ValidationError(
            "性別の指定が正しくありません。"
        )
    return value

def get_visible_membership_plan_ids(club, request):
    now = timezone.now()

    # Always visible: normal active plans.
    # scheduled_for_deletion / is_deleted plans are opt-in below,
    # and only for members who still have a qualifying item.
    visible_plan_ids = set(
        club.membership_plans.filter(
            is_deleted=False,
            scheduled_for_deletion=False,
        ).values_list("id", flat=True)
    )

    if not request or not request.user.is_authenticated:
        return visible_plan_ids

    user = request.user

    # ---------------------------------------------------------
    # Deleted / scheduled-for-deletion plans that this viewer
    # should still see:
    #
    # - access_until is still in the future (grace period), OR
    # - the item is still fully active (deleted_at and
    #   access_until both null) because cancellation has not
    #   finished yet.
    # ---------------------------------------------------------

    qs = SubscriptionItem.objects.filter(
        subscription__club=club,
    ).filter(
        Q(plan__is_deleted=True) | Q(plan__scheduled_for_deletion=True),
    ).filter(
        Q(deleted_at__isnull=True, access_until__isnull=True)
        | Q(access_until__gt=now)
    )

    # Club owner sees those plans still used by ANY member.
    if user.id != club.owner_id:
        # Normal user only sees plans belonging to their own
        # billing/subscription owner.
        qs = qs.filter(
            subscription__owner=user,
        )

    visible_plan_ids.update(
        qs.values_list("plan_id", flat=True)
    )

    return visible_plan_ids

class MemberPricingAdjustmentSerializer(serializers.ModelSerializer):
    class Meta:
        model = MemberPricingAdjustment
        fields = [
            "id",
            "member",
            "club",
            "discount_type",
            "value",
            "reason",
            "active",
            "valid_from",
            "valid_until",
            "created_at",
            "plans",
        ]
        read_only_fields = ["id", "created_at"]

    def validate_value(self, value):
        if value < 0:
            raise serializers.ValidationError("値は0以上にしてください。")
        return value

    def validate(self, data):
        if data["discount_type"] == "percentage" and data["value"] > 100:
            raise serializers.ValidationError("割引率は100%以下にしてください。")
        return data


class DiscountConditionSerializer(serializers.ModelSerializer):
    class Meta:
        model = DiscountCondition
        fields = [
            "id",
            "type",
            "value",
        ]
        read_only_fields = ["id"]

    def validate(self, data):
        ctype = data.get("type")
        value = data.get("value")
    
        if ctype == "gender":
            if value not in ["male", "female"]:
                raise serializers.ValidationError(
                    {"value": "性別は male または female のみです"}
                )
        else:
            try:
                value = int(value)  # 👈 convert here
            except (TypeError, ValueError):
                raise serializers.ValidationError(
                    {"value": "数値を入力してください"}
                )
    
            if value < 0:
                raise serializers.ValidationError(
                    {"value": "0以上である必要があります"}
                )
    
            if ctype == "plan_count_gte" and value < 2:
                raise serializers.ValidationError(
                    {"value": "プラン数は2以上である必要があります"}
                )
    
            if ctype == "is_family" and value < 1:
                raise serializers.ValidationError(
                    {"value": "家族人数は1以上である必要があります"}
                )
    
            data["value"] = value  # 👈 IMPORTANT: save converted int
    
        return data

class DiscountSerializer(serializers.ModelSerializer):
    conditions = DiscountConditionSerializer(many=True)
    plans = serializers.PrimaryKeyRelatedField(
        many=True,
        queryset=MembershipPlan.objects.all(),
        required=False
    )

    class Meta:
        model = Discount
        fields = [
            "id",
            "club",
            "name",
            "discount_type",
            "value",
            "active",
            "priority",
            "valid_from",
            "valid_until",
            "conditions",
            "apply_to",
            "plans", 
        ]
        read_only_fields = ["id", "club"]

    def get_serializer_context(self):
        context = super().get_serializer_context()

        club_id = self.request.data.get("club") or self.request.query_params.get("club")
        if club_id:
            club = Club.objects.filter(id=club_id).first()
            if club:
                context["club"] = club

        return context
    
    def validate(self, data):
        club = self.context.get("club")
        discount_type = data.get("discount_type")
        value = data.get("value")
        apply_to = data.get("apply_to")
        plans = data.get("plans", [])

        if discount_type == "percentage":
            if value > 100:
                raise serializers.ValidationError(
                    {"value": "割引率は100%以下にしてください"}
                )
            if value < 0:
                raise serializers.ValidationError(
                    {"value": "割引率は0%以上にしてください"}
                )

        elif discount_type == "fixed":
            if value < 0:
                raise serializers.ValidationError(
                    {"value": "割引額は0以上にしてください"}
                )

        if apply_to == "joining_fee" and plans:
            raise serializers.ValidationError(
                {
                    "plans":
                    "入会金割引は対象プランを指定できません。"
                    "すべてのプランに適用されます。"
                }
            )

        conditions = data.get("conditions", [])
        types = [c.get("type") for c in conditions if c.get("type")]

        if len(types) != len(set(types)):
            raise serializers.ValidationError(
                {"conditions": "同じ条件タイプは複数設定できません"}
            )

        return data

    def create(self, validated_data):


        conditions_data = validated_data.pop("conditions", [])
        plans = validated_data.pop("plans", [])
        discount = Discount.objects.create(**validated_data)

        discount.plans.set(plans)

        for cond in conditions_data:
            DiscountCondition.objects.create(discount=discount, **cond)

        return discount

    def update(self, instance, validated_data):

        conditions_data = validated_data.pop("conditions", None)
        plans = validated_data.pop("plans", None)

        for attr, value in validated_data.items():
            setattr(instance, attr, value)
        instance.save()

        if plans is not None:
            instance.plans.set(plans)

        if conditions_data is not None:
            instance.conditions.all().delete()
            for cond in conditions_data:
                DiscountCondition.objects.create(discount=instance, **cond)

        return instance



class SubscriptionItemSerializer(serializers.ModelSerializer):
    plan_id = serializers.IntegerField(source="plan.id", read_only=True)
    plan_name = serializers.SerializerMethodField()
    member_id = serializers.IntegerField(source="member.id", read_only=True)
    source_item = serializers.SerializerMethodField()
    next_item = serializers.SerializerMethodField()
    is_scheduled_change = serializers.SerializerMethodField()






    class Meta:
        model = SubscriptionItem
        fields = [
            "plan_id",
            "plan_name",
            "deleted_at",
            "access_until",
            "member_id",
            "id",
            "price_at_subscription",
            "source_item",
            "next_item",
            "is_scheduled_change",
            "access_start",
            "plan_change_locked",
        ]

    def get_source_item(self, obj):
        if not obj.source_item:
            return None

        return {
            "id": obj.source_item.id,
            "plan_id": obj.source_item.plan.id if obj.source_item.plan else None,
            "plan_name": obj.source_item.plan.visible_name() if obj.source_item.plan else None,
            "access_start": obj.source_item.access_start,
        }

    def get_next_item(self, obj):
        next_item = obj.replacement_for.first()
        if not next_item:
            return None

        return {
            "id": next_item.id,
            "plan_id": next_item.plan.id if next_item.plan else None,
            "plan_name": next_item.plan.visible_name() if next_item.plan else None,
        }
    
    def get_is_scheduled_change(self, obj):
        return obj.source_item_id is not None or obj.replacement_for.all().exists()

    def get_plan_name(self, obj):
        return obj.plan.visible_name() if obj.plan else None




class MemberSubscriptionSerializer(serializers.ModelSerializer):
    items = serializers.SerializerMethodField()

    class Meta:
        model = Subscription
        fields = [
            "id",
            "status",
            "current_period_end",
            "access_until",
            "cancel_at_period_end",
            "billing_anchor_day",
            "billing_mode",
            "items",
            "billing_method",
        ]

    def get_items(self, obj):
        items = getattr(obj, "active_subscription_items", [])
        return SubscriptionItemSerializer(items, many=True).data

class SubscriptionSerializer(serializers.ModelSerializer):
    items = SubscriptionItemSerializer(many=True, read_only=True)

    class Meta:
        model = Subscription
        fields = [
            "id",
            "status",
            "current_period_end",
            "access_until",
            "cancel_at_period_end",

            # 👇 ADD THESE
            "billing_anchor_day",
            "billing_mode",

            "items",
            "billing_method",
        ]




class MembershipPlanSerializer(serializers.ModelSerializer):
    group = serializers.PrimaryKeyRelatedField(read_only=True)
    group_id = serializers.IntegerField(
        write_only=True,
        required=False,
        allow_null=True
    )
    merge_plan_id = serializers.IntegerField(
        write_only=True,
        required=False,
        allow_null=True
    )
    default_plan_id = serializers.IntegerField(
        write_only=True,
        required=False,
        allow_null=True
    )
    age_min = BlankableIntegerField(
        required=False,
        allow_null=True,
    )
    age_max = BlankableIntegerField(
        required=False,
        allow_null=True,
    )
    allowed_gender = serializers.CharField(
        required=False,
        allow_blank=True,
        allow_null=True,
    )

    class Meta:
        model = MembershipPlan
        fields = [
            "id",
            "club",
            "name",
            "name_before_deleted",
            "description",
            "price",
            "currency",
            "interval",

            "age_min",
            "age_max",
            "allowed_gender",

            "bundled_plans",

            "active",
            "created_at",
            "updated_at",

            "group",
            "group_id",
            "merge_plan_id",
            "default_plan_id",

            "deleted_at",
            "apply_current_price_to_existing",
            "is_deleted",
            "scheduled_for_deletion",

            # Plan type
            "plan_type",

            # Ticket plan configuration
            "ticket_type",
            "ticket_quantity",
            "ticket_expiration_mode",
            "ticket_expiration_days",
        ]

        read_only_fields = [
            "id",
            "club",
            "name_before_deleted",
            "created_at",
            "updated_at",
        ]

    def to_representation(self, instance):
        data = super().to_representation(instance)
        data["name"] = instance.visible_name()
        return data

    def validate_allowed_gender(self, value):
        return validate_allowed_gender_value(value)

    def validate(self, attrs):
        club = self.context.get("club")

        if not club:
            raise serializers.ValidationError({
                "club_subdomain": "クラブの指定が必要です。"
            })

        validate_age_range_attrs(attrs, self.instance)

        if "price" in attrs:
            from .charge_amounts import invalid_set_price

            message = invalid_set_price(attrs.get("price"), allow_free=False)
            if message:
                raise serializers.ValidationError({"price": message})

        bundled = attrs.get("bundled_plans")

        # =========================================================
        # CREATE
        # =========================================================

        if self.instance is None:

            bundled = list(bundled or [])

            # -----------------------------------------------------
            # Bundle determination
            #
            # 2+ bundled plans ALWAYS means BUNDLE.
            # The frontend does not need to send "bundle".
            # -----------------------------------------------------

            if len(bundled) >= 2:
                attrs["plan_type"] = (
                    MembershipPlan.PlanType.BUNDLE
                )

            elif len(bundled) == 1:
                raise serializers.ValidationError({
                        "bundled_plans": (
                            "セットプランには2つ以上のプランが必要です。"
                        )
                })

            else:
                plan_type = attrs.get(
                    "plan_type",
                    MembershipPlan.PlanType.NORMAL,
                )

                if plan_type not in [
                    MembershipPlan.PlanType.NORMAL,
                    MembershipPlan.PlanType.TICKET_PLAN,
                ]:
                    raise serializers.ValidationError({
                        "plan_type": "プランの種類が正しくありません。"
                    })

            # -----------------------------------------------------
            # Ticket plan validation
            # -----------------------------------------------------

            plan_type = attrs.get(
                "plan_type",
                MembershipPlan.PlanType.NORMAL,
            )

            if plan_type == MembershipPlan.PlanType.TICKET_PLAN:

                if not attrs.get("ticket_type"):
                    raise serializers.ValidationError({
                        "ticket_type": (
                            "チケットプランでは、発行するチケット種類を選択してください。"
                        )
                    })

                if not attrs["ticket_type"].active:
                    raise serializers.ValidationError({
                        "ticket_type": "このチケットタイプは現在無効です。"
                    })

                ticket_quantity = attrs.get(
                    "ticket_quantity"
                )

                if not ticket_quantity or ticket_quantity <= 0:
                    raise serializers.ValidationError({
                        "ticket_quantity": (
                            "毎月付与するチケット枚数は1以上にしてください。"
                        )
                    })

                expiration_mode = attrs.get(
                    "ticket_expiration_mode",
                    MembershipPlan.TicketExpirationMode.ONE_MONTH,
                )

                expiration_days = attrs.get(
                    "ticket_expiration_days"
                )

                if (
                    expiration_mode
                    == MembershipPlan.TicketExpirationMode.DAYS_AFTER_GRANT
                ):
                    if not expiration_days or expiration_days <= 0:
                        raise serializers.ValidationError({
                            "ticket_expiration_days": (
                                "チケットの有効期限日数は1以上にしてください。"
                            )
                        })
                else:
                    attrs["ticket_expiration_days"] = None

            else:
                # Normal and bundle plans cannot have ticket config.
                attrs["ticket_type"] = None
                attrs["ticket_quantity"] = None
                attrs["ticket_expiration_mode"] = (
                    MembershipPlan.TicketExpirationMode.ONE_MONTH
                )
                attrs["ticket_expiration_days"] = None

            # -----------------------------------------------------
            # Validate bundled plans
            # -----------------------------------------------------

            if bundled:

                new_set = {
                    p.id
                    for p in bundled
                }

                if len(new_set) < 2:
                    raise serializers.ValidationError({
                        "bundled_plans": (
                            "セットプランには2つ以上のプランが必要です。"
                        )
                    })

                # All plans must belong to this club and be active.
                invalid_plans = [
                    p
                    for p in bundled
                    if (
                        p.club_id != club.id
                        or p.is_deleted
                        or not p.active
                    )
                ]

                if invalid_plans:
                    raise serializers.ValidationError({
                        "bundled_plans": (
                            "セットに含めるプランは、このクラブの有効なプランである必要があります。"
                        )
                    })

                # Prevent nested bundles.
                nested_bundles = MembershipPlan.objects.filter(
                    id__in=new_set,
                    bundled_plans__isnull=False
                ).distinct()

                if nested_bundles.exists():
                    raise serializers.ValidationError({
                        "bundled_plans": (
                            "セットプランの中に、別のセットプランを含めることはできません。"
                        )
                    })

                # Prevent identical bundles.
                qs = MembershipPlan.objects.filter(
                    club=club
                )

                for p in qs:

                    existing_set = set(
                        p.bundled_plans.values_list(
                            "id",
                            flat=True
                        )
                    )

                    if existing_set == new_set:
                        raise serializers.ValidationError({
                            "bundled_plans": (
                                "同じ組み合わせのセットプランがすでに存在します。"
                            )
                        })

            return attrs

        # =========================================================
        # UPDATE
        # =========================================================

        submitted_plan_type = attrs.get("plan_type")

        # ---------------------------------------------------------
        # Plan type is immutable.
        # ---------------------------------------------------------

        if (
            submitted_plan_type is not None
            and submitted_plan_type != self.instance.plan_type
        ):
            raise serializers.ValidationError({
                "plan_type": (
                    "プランの種類は作成後に変更できません。"
                )
            })

        # ---------------------------------------------------------
        # Bundle rules are based on plan_type, NOT merely on
        # whether bundled_plans happens to contain records.
        # ---------------------------------------------------------

        if bundled is not None:

            bundled = list(bundled)

            is_bundle = (
                self.instance.plan_type
                == MembershipPlan.PlanType.BUNDLE
            )

            if is_bundle:

                if len(bundled) < 2:
                    raise serializers.ValidationError({
                        "bundled_plans": (
                            "セットプランには2つ以上のプランが必要です。"
                        )
                    })

            else:

                if len(bundled) > 0:
                    raise serializers.ValidationError({
                        "bundled_plans": (
                            "セットプラン以外に、他のプランを含めることはできません。"
                        )
                    })

            # -----------------------------------------------------
            # Validate bundle contents
            # -----------------------------------------------------

            if is_bundle:

                new_set = {
                    p.id
                    for p in bundled
                }

                if self.instance.id in new_set:
                    raise serializers.ValidationError({
                        "bundled_plans": (
                            "プラン自身をセットの内訳に含めることはできません。"
                        )
                    })

                invalid_plans = [
                    p
                    for p in bundled
                    if (
                        p.club_id != self.instance.club_id
                        or p.is_deleted
                        or not p.active
                    )
                ]

                if invalid_plans:
                    raise serializers.ValidationError({
                        "bundled_plans": (
                            "セットに含めるプランは、このクラブの有効なプランである必要があります。"
                        )
                    })

                nested_bundles = MembershipPlan.objects.filter(
                    id__in=new_set,
                    bundled_plans__isnull=False
                ).exclude(
                    id=self.instance.id
                ).distinct()

                if nested_bundles.exists():
                    raise serializers.ValidationError({
                        "bundled_plans": (
                            "セットプランの中に、別のセットプランを含めることはできません。"
                        )
                    })

                qs = MembershipPlan.objects.filter(
                    club=self.instance.club
                ).exclude(
                    id=self.instance.id
                )

                for p in qs:

                    existing_set = set(
                        p.bundled_plans.values_list(
                            "id",
                            flat=True
                        )
                    )

                    if existing_set == new_set:
                        raise serializers.ValidationError({
                            "bundled_plans": (
                                "同じ組み合わせのセットプランがすでに存在します。"
                            )
                        })

        # ---------------------------------------------------------
        # Ticket-plan validation on update.
        #
        # The type itself cannot change, but ticket configuration can.
        # ---------------------------------------------------------

        if (
            self.instance.plan_type
            == MembershipPlan.PlanType.TICKET_PLAN
        ):

            ticket_type = attrs.get(
                "ticket_type",
                self.instance.ticket_type,
            )

            ticket_quantity = attrs.get(
                "ticket_quantity",
                self.instance.ticket_quantity,
            )

            expiration_mode = attrs.get(
                "ticket_expiration_mode",
                self.instance.ticket_expiration_mode,
            )

            expiration_days = attrs.get(
                "ticket_expiration_days",
                self.instance.ticket_expiration_days,
            )

            if not ticket_type:
                raise serializers.ValidationError({
                    "ticket_type": (
                        "チケットプランでは、発行するチケット種類を選択してください。"
                    )
                })

            if not ticket_quantity or ticket_quantity <= 0:
                raise serializers.ValidationError({
                    "ticket_quantity": (
                        "毎月付与するチケット枚数は1以上にしてください。"
                    )
                })

            if (
                expiration_mode
                == MembershipPlan.TicketExpirationMode.DAYS_AFTER_GRANT
            ):

                if not expiration_days or expiration_days <= 0:
                    raise serializers.ValidationError({
                        "ticket_expiration_days": (
                            "チケットの有効期限日数は1以上にしてください。"
                        )
                    })

            else:
                attrs["ticket_expiration_days"] = None

        else:

            # Normal/bundle plans cannot acquire ticket settings.
            if (
                attrs.get("ticket_type") is not None
                or attrs.get("ticket_quantity") is not None
                or attrs.get("ticket_expiration_days") is not None
            ):
                raise serializers.ValidationError({
                    "plan_type": (
                        "チケット設定はチケットプランのみで利用できます。"
                    )
                })

        if "price" in attrs or "apply_current_price_to_existing" in attrs:
            blocked = plan_price_edit_block(
                plan=self.instance,
                new_price=attrs.get("price", self.instance.price),
                new_apply=attrs.get(
                    "apply_current_price_to_existing",
                    self.instance.apply_current_price_to_existing,
                ),
                today=timezone.localtime().date(),
            )
            if blocked:
                raise serializers.ValidationError({"price": blocked})

        return attrs

    def create(self, validated_data):
        bundled = validated_data.pop(
            "bundled_plans",
            []
        )

        group_id = validated_data.pop(
            "group_id",
            None
        )

        merge_plan_id = validated_data.pop(
            "merge_plan_id",
            None
        )

        default_plan_id = validated_data.pop(
            "default_plan_id",
            None
        )

        club = (
            self.context.get("club")
            or validated_data.get("club")
        )

        # ---------------------------------------------------------
        # 2+ bundled plans ALWAYS create a BUNDLE.
        # ---------------------------------------------------------

        if len(bundled) >= 2:
            validated_data["plan_type"] = (
                MembershipPlan.PlanType.BUNDLE
            )

        with transaction.atomic():

            plan = MembershipPlan.objects.create(
                **validated_data
            )

            group = None

            # CASE 1: join existing group
            if group_id:

                group = MembershipPlanGroup.objects.get(
                    id=group_id,
                    club=club
                )

                plan.group = group

                plan.save(
                    update_fields=["group"]
                )

            # CASE 2: merge with single plan → create group
            elif merge_plan_id:

                other = MembershipPlan.objects.get(
                    id=merge_plan_id,
                    club=club
                )

                if other.group:
                    group = other.group

                else:
                    group = MembershipPlanGroup.objects.create(
                        club=club
                    )

                    other.group = group

                    other.save(
                        update_fields=["group"]
                    )

                plan.group = group

                plan.save(
                    update_fields=["group"]
                )

            # DEFAULT PLAN LOGIC
            if group:

                if default_plan_id:

                    default_plan = (
                        MembershipPlan.objects.get(
                            id=default_plan_id,
                            club=club
                        )
                    )

                    if default_plan.group_id != group.id:
                        raise serializers.ValidationError({
                            "default_plan_id": (
                                "デフォルトプランは、同じグループに属するプランを選んでください。"
                            )
                        })

                    group.default_plan = default_plan

                else:

                    group.default_plan = plan

                group.save(
                    update_fields=["default_plan"]
                )

            plan.bundled_plans.set(
                bundled
            )

            enforce_membership_plan_invariants(
                club
            )

        return plan

    def update(self, instance, validated_data):

        bundled = validated_data.pop(
            "bundled_plans",
            None
        )

        group_id = validated_data.pop(
            "group_id",
            None
        )

        merge_plan_id = validated_data.pop(
            "merge_plan_id",
            None
        )

        default_plan_id = validated_data.pop(
            "default_plan_id",
            None
        )

        # ---------------------------------------------------------
        # Plan type is immutable.
        #
        # Remove it from validated_data so it can never be
        # changed by instance.save().
        # ---------------------------------------------------------

        validated_data.pop(
            "plan_type",
            None
        )

        # The API still shows name_before_deleted. Writing it back would
        # occupy the unique name again.
        if instance.is_deleted:
            validated_data.pop("name", None)

        # ---------------------------------------------------------
        # Bundle determination is based on plan_type.
        # ---------------------------------------------------------

        if bundled is not None:

            is_current_bundle = (
                instance.plan_type
                == MembershipPlan.PlanType.BUNDLE
            )

            new_count = len(bundled)

            if is_current_bundle:

                if new_count < 2:
                    raise serializers.ValidationError({
                        "bundled_plans": (
                            "セットプランは2つ以上の"
                            "プランが必要です。"
                        )
                    })

            else:

                if new_count > 0:
                    raise serializers.ValidationError({
                        "bundled_plans": (
                            "通常プランまたはチケットプランを"
                            "セットプランに変更することはできません。"
                        )
                    })

        with transaction.atomic():

            old_group = instance.group

            for attr, value in validated_data.items():
                setattr(
                    instance,
                    attr,
                    value
                )

            if group_id is not None:

                if group_id == 0:
                    instance.group = None

                else:
                    instance.group = (
                        MembershipPlanGroup.objects.get(
                            id=group_id,
                            club=instance.club
                        )
                    )

            elif merge_plan_id:

                other = MembershipPlan.objects.get(
                    id=merge_plan_id,
                    club=instance.club
                )

                if other.group:

                    instance.group = other.group

                else:

                    group = (
                        MembershipPlanGroup.objects.create(
                            club=instance.club
                        )
                    )

                    other.group = group

                    other.save(
                        update_fields=["group"]
                    )

                    instance.group = group

            else:

                instance.group = None

            instance.save()

            # CLEANUP: ensure default still valid
            if (
                instance.group
                and instance.group.default_plan
            ):

                if (
                    instance.group.default_plan.group_id
                    != instance.group_id
                ):

                    instance.group.default_plan = max(
                        instance.group.plans.all(),
                        key=lambda p: p.price,
                        default=None
                    )

                    instance.group.save(
                        update_fields=["default_plan"]
                    )

            # CLEANUP groups
            if old_group:

                if old_group.plans.count() < 2:

                    old_group.plans.update(
                        group=None
                    )

                    old_group.delete()

            if bundled is not None:

                if len(bundled) >= 2:
                    instance.bundled_plans.set(
                        bundled
                    )

            if default_plan_id and instance.group:

                default_plan = (
                    MembershipPlan.objects.get(
                        id=default_plan_id,
                        club=instance.club
                    )
                )

                if (
                    default_plan.group_id
                    != instance.group_id
                ):
                    raise serializers.ValidationError({
                        "default_plan_id": (
                            "デフォルトプランは、同じグループに属するプランを選んでください。"
                        )
                    })

                instance.group.default_plan = (
                    default_plan
                )

                instance.group.save(
                    update_fields=["default_plan"]
                )

        transaction.on_commit(
            lambda: enforce_membership_plan_invariants(
                instance.club
            )
        )

        return instance


class MembershipPlanGroupSerializer(serializers.ModelSerializer):
    default_plan_id = serializers.IntegerField(required=False, allow_null=True)
    plans = serializers.SerializerMethodField()

    class Meta:
        model = MembershipPlanGroup
        fields = ["id", "plans", "default_plan_id"]

    def get_plans(self, obj):
        request = self.context.get("request")

        visible_plan_ids = get_visible_membership_plan_ids(
            obj.club,
            request,
        )

        plans = obj.plans.filter(
            id__in=visible_plan_ids,
        )

        return MembershipPlanSerializer(
            plans,
            many=True,
            context=self.context,
        ).data
    
class InvoiceItemSerializer(serializers.ModelSerializer):
    class Meta:
        model = InvoiceItem
        fields = [
            "description",
            "amount",
        ]

class PaymentHistoryInvoiceSerializer(serializers.ModelSerializer):
    billing_member_name = serializers.SerializerMethodField()
    billing_member_furigana = serializers.SerializerMethodField()
    billing_method = serializers.SerializerMethodField()
    items = InvoiceItemSerializer(many=True, read_only=True)

    class Meta:
        model = Invoice
        fields = [
            "id",
            "billing_member_name",
            "amount_due",
            "amount_paid",
            "billing_member_furigana",
            "currency",
            "status",
            "billing_method",
            "due_date",
            "issued_at",
            "billing_reason",
            "items",
        ]


class PlatformBillingCashInvoiceSerializer(PaymentHistoryInvoiceSerializer):
    """Cash/bank invoices that feed the next platform 1% fee (open + paid)."""

    club_id = serializers.IntegerField(source="club.id", read_only=True)
    club_subdomain = serializers.CharField(source="club.subdomain", read_only=True)
    club_custom_domain = serializers.CharField(
        source="club.custom_domain",
        read_only=True,
        allow_null=True,
    )
    payment_method = serializers.CharField(read_only=True)
    kind = serializers.SerializerMethodField()

    class Meta(PaymentHistoryInvoiceSerializer.Meta):
        fields = PaymentHistoryInvoiceSerializer.Meta.fields + [
            "club_id",
            "club_subdomain",
            "club_custom_domain",
            "payment_method",
            "kind",
        ]

    def get_kind(self, obj):
        return "invoice"

    def get_billing_member_name(self, obj):
        if not obj.payer:
            return obj.payer_name

        member = Member.objects.filter(
            user=obj.payer,
            owner=obj.payer,
            club=obj.club,
        ).first()

        if member:
            return member.full_name

        return obj.payer_name

    def get_billing_member_furigana(self, obj):
        if not obj.payer:
            return None

        member = Member.objects.filter(
            user=obj.payer,
            owner=obj.payer,
            club=obj.club,
        ).first()

        if member:
            return member.furigana

        return None

    def get_billing_method(self, obj):
        if not obj.subscription:
            return None

        return obj.subscription.billing_method


class MemberIncomeInvoiceSerializer(PlatformBillingCashInvoiceSerializer):
    """A paid member invoice on the club income history."""

    paid_on = serializers.SerializerMethodField()
    fee_yen = serializers.IntegerField(read_only=True, allow_null=True)
    net_yen = serializers.IntegerField(read_only=True, allow_null=True)

    class Meta(PlatformBillingCashInvoiceSerializer.Meta):
        fields = PlatformBillingCashInvoiceSerializer.Meta.fields + [
            "paid_on",
            "fee_yen",
            "net_yen",
        ]

    def get_paid_on(self, obj):
        paid_at = getattr(obj, "income_at", None)
        if not paid_at:
            return None
        return timezone.localtime(paid_at).date().isoformat()


class InvoiceSerializer(serializers.ModelSerializer):
    billing_member_name = serializers.SerializerMethodField()
    billing_member_furigana = serializers.SerializerMethodField()
    billing_method = serializers.SerializerMethodField()
    billing_member_picture = serializers.SerializerMethodField()
    items = InvoiceItemSerializer(many=True, read_only=True)

    class Meta:
        model = Invoice
        fields = [
            "id",
            "billing_member_name",
            "amount_due",
            "billing_member_furigana",
            "amount_paid",
            "currency",
            "status",
            "billing_method",
            "due_date",
            "issued_at",
            "items",
            "billing_member_picture",
        ]

    def get_billing_member_picture(self, obj):
        if not obj.payer:
            return None

        member = Member.objects.filter(
            user=obj.payer,
            owner=obj.payer,
            club=obj.club,
        ).first()

        if member and member.picture:
            return member.picture.url

        return None

    def get_billing_member_name(self, obj):
        if not obj.payer:
            return obj.payer_name

        member = Member.objects.filter(
            user=obj.payer,
            owner=obj.payer,
            club=obj.club,
        ).first()

        if member:
            return member.full_name

        return obj.payer_name

    def get_billing_member_furigana(self, obj):
        if not obj.payer:
            return None

        member = Member.objects.filter(
            user=obj.payer,
            owner=obj.payer,
            club=obj.club,
        ).first()

        if member:
            return member.furigana

        return None

    def get_billing_method(self, obj):
        if not obj.subscription:
            return None

        return obj.subscription.billing_method

class MyJoinRequestSerializer(serializers.ModelSerializer):
    class Meta:
        model = JoinRequest
        fields = [
            "id",
            "full_name",
            "created_at",
            "owner",
            "user",
            "already_subscribed_plans",
        ]


class JoinRequestLevelSerializer(serializers.ModelSerializer):
    level_system_name = serializers.CharField(source="level_system.name", read_only=True)

    class Meta:
        model = JoinRequestLevel
        fields = [
            "id",
            "level_system",
            "level_system_name",
            "level",
            "manual_level_counts",
        ]
        read_only_fields = ["id", "level_system_name"]


def _terms_accepted(request):
    if request is None:
        return False
    value = request.data.get("terms_accepted")
    return value is True or str(value or "").strip().lower() in {"1", "true", "on", "yes"}


def assert_join_request_picture(club, birth_date, picture):
    """Refuse a join request that is missing a photo the club requires."""
    from .discounts import calculate_age

    mode = getattr(club, "join_picture_mode", None) or "off"
    if mode == "age" and birth_date is None:
        raise serializers.ValidationError({
            "birth_date": "生年月日を入力してください。"
        })
    required = mode == "all"
    if mode == "age":
        min_age = club.join_picture_min_age
        age = calculate_age(birth_date)
        required = min_age is not None and age is not None and age >= min_age
    if required and not picture:
        raise serializers.ValidationError({
            "picture": "写真を選択してください。"
        })


class JoinRequestSerializer(serializers.ModelSerializer):
    levels = JoinRequestLevelSerializer(many=True, read_only=True)

    class Meta:
        model = JoinRequest
        fields = [
            "id",
            "full_name",
            "furigana",
            "phone_number",
            "owner",
            "user",
            "emergency_number",
            "other_information",
            "picture",
            "levels",
            "created_at",
            "birth_date",
            "gender",
            "already_subscribed_plans",
            "is_worker",
        ]
        read_only_fields = ["id", "status", "created_at", "levels"]

    def create(self, validated_data):
        instance = super().create(validated_data)
        if "levels" in getattr(self, "initial_data", {}):
            sync_join_request_levels(instance, self.initial_data.get("levels"))
        return instance

    def update(self, instance, validated_data):
        updated = super().update(instance, validated_data)
        if "levels" in getattr(self, "initial_data", {}):
            sync_join_request_levels(updated, self.initial_data.get("levels"))
        return updated

    def _join_request_club(self):
        if self.instance is not None and getattr(self.instance, "club_id", None):
            return self.instance.club
        request = self.context.get("request")
        subdomain = getattr(request, "data", {}).get("club_subdomain") if request else None
        if not subdomain:
            return None
        return Club.objects.filter(subdomain=subdomain, is_deleted=False).first()

    def validate(self, attrs):
        is_worker = attrs.get(
            "is_worker",
            getattr(self.instance, "is_worker", False),
        )
        raw = getattr(self, "initial_data", {}) or {}
        if "is_worker" in raw:
            is_worker = str(raw.get("is_worker")).lower() in ("true", "1", "yes")
            attrs["is_worker"] = is_worker
        if is_worker:
            attrs["already_subscribed_plans"] = []
            plans = []
        else:
            plans = attrs.get("already_subscribed_plans") or []
        birth_date = attrs.get("birth_date", getattr(self.instance, "birth_date", None))
        gender = attrs.get("gender")

        fake_member = SimpleNamespace(
            birth_date=birth_date,
            gender=gender,
        )

        for plan in plans:
            try:
                assert_member_eligible_for_plan(fake_member, plan)
            except DjangoValidationError as e:
                raise serializers.ValidationError({
                    "already_subscribed_plans": format_validation_error(e)
                })

        club = self._join_request_club()
        if club is not None and (
            self.instance is None or "picture" in attrs or "birth_date" in attrs
        ):
            if "picture" in attrs:
                picture = attrs.get("picture")
            elif self.instance is not None:
                picture = self.instance.picture
            else:
                picture = None
            assert_join_request_picture(club, birth_date, picture)

        if self.instance is None and club is not None:
            terms = (club.join_terms or "").strip()
            if terms and not _terms_accepted(self.context.get("request")):
                raise serializers.ValidationError({
                    "terms_accepted": "入会条件を開いて同意してください。"
                })
            self._accepted_join_terms = terms

        return attrs

class SlateImageSerializer(serializers.ModelSerializer):

    class Meta:
        model = SlateImage
        fields = [ "created_at", "id", "image", "hash"]

class ParticipationMiniSerializer(serializers.ModelSerializer):
    class Meta:
        model = Participation
        fields = ["id", "lesson", "last_participation_date"]


class ParticipationSerializer(serializers.ModelSerializer):
    member_name = serializers.CharField(source='member.full_name', read_only=True)
    lesson_title = serializers.CharField(source='lesson.title', read_only=True)

    class Meta:
        model = Participation
        fields = [
            "id",
            "member",
            "lesson",
            "total_count",
            "monthly_count",
            "last_participation_date",
            "member_name",
            "lesson_title",
        ]
        read_only_fields = ["id", "member_name", "lesson_title"]


class LevelSystemSerializer(serializers.ModelSerializer):
    lessons = serializers.PrimaryKeyRelatedField(
        many=True,
        queryset=Lesson.objects.all(),
        required=False,
    )

    class Meta:
        model = LevelSystem
        fields = [
            "id",
            "club",
            "name",
            "level_names",
            "level_milestones",
            "milestone_auto_promote",
            "lessons",
        ]
        read_only_fields = ["id", "club"]

    def validate_name(self, value):
        name = str(value or "").strip()
        if not name:
            raise serializers.ValidationError("レベル名を入力してください。")
        return name[:40]

    def validate(self, attrs):
        club = self.instance.club if self.instance else self.context.get("club")
        if "level_names" in attrs:
            attrs["level_names"] = clean_level_names(attrs.get("level_names"))
        if "level_milestones" in attrs:
            attrs["level_milestones"] = clean_milestones(attrs.get("level_milestones"))
        lessons = attrs.get("lessons")
        if club is not None and lessons is not None:
            if any(lesson.club_id != club.id for lesson in lessons):
                raise serializers.ValidationError({
                    "lessons": "このクラブのレッスンだけを選べます。"
                })
        if club is not None and "name" in attrs:
            clash = LevelSystem.objects.filter(club=club, name=attrs["name"])
            if self.instance is not None:
                clash = clash.exclude(pk=self.instance.pk)
            if clash.exists():
                raise serializers.ValidationError({
                    "name": "同じ名前のレベルがすでにあります。"
                })
        return attrs



class MemberSerializer(serializers.ModelSerializer):
    total_participation = serializers.SerializerMethodField()
    this_month_participation = serializers.SerializerMethodField()
    levels = serializers.SerializerMethodField()
    age = serializers.SerializerMethodField()
    subscription_state = serializers.SerializerMethodField()
    subscription_items = serializers.SerializerMethodField()
    tickets = serializers.SerializerMethodField()
    pending_ticket_purchases = serializers.SerializerMethodField()
    other_owned_club_subdomains = serializers.SerializerMethodField()
    manager_permissions = serializers.SerializerMethodField()
    service_courses = serializers.SerializerMethodField()

    class Meta:
        model = Member
        fields = [
            "id",
            "user",
            "owner",
            "introduction",
            "full_name",
            "furigana",
            "phone_number",
            "emergency_number",
            "other_information",
            "picture",
            "total_participation",
            "this_month_participation",
            "levels",
            "manual_total_participation",
            "is_manager",
            "is_instructor",
            "is_worker",
            "manager_permissions",
            "birth_date",
            "gender",
            "age",
            "has_paid_joining_fee",
            "has_been_charged_joining_fee",
            "subscription_state",
            "subscription_items",
            "counts_for_family_discount",
            "tickets",
            "pending_ticket_purchases",
            "other_owned_club_subdomains",
            "accepted_join_terms",
            "service_courses",
        ]
        read_only_fields = [
            "id",
            "user",
            "is_manager",
            "is_instructor",
            "is_worker",
            "manager_permissions",
            "accepted_join_terms",
            "service_courses",
        ]

    def get_service_courses(self, member):
        """Course names this worker can perform. Empty for anyone else."""
        if not member.is_worker:
            return []
        from django.core.exceptions import ObjectDoesNotExist

        try:
            profile = member.worker_profile
        except ObjectDoesNotExist:
            return []
        return [
            course.name
            for course in profile.courses.all()
            if course.active
        ]

    def _apply_role_flags(self, instance):
        request = self.context.get("request")
        user = getattr(request, "user", None)
        club = getattr(instance, "club", None)
        if not user or not user.is_authenticated or not club:
            return

        from .manager_permissions import has_permission

        is_owner = club.owner_id == user.id
        data = getattr(self, "initial_data", {}) or {}

        if not is_owner and ("is_manager" in data or "manager_permissions" in data):
            raise serializers.ValidationError(
                {"detail": "管理人の設定はオーナーだけが変更できます。"}
            )

        if (is_owner or has_permission(user, club, "members")) and "is_instructor" in data:
            if not is_owner and instance.user_id == user.id:
                pass
            else:
                instance.is_instructor = str(data.get("is_instructor")).lower() in ("true", "1", "yes")

        if (is_owner or has_permission(user, club, "members")) and "is_worker" in data:
            instance.is_worker = str(data.get("is_worker")).lower() in ("true", "1", "yes")

        is_representative = (
            instance.user_id is not None and instance.user_id == instance.owner_id
        )
        wants_manager = str(data.get("is_manager", "")).lower() in ("true", "1", "yes")
        if not is_representative:
            if wants_manager:
                raise serializers.ValidationError(
                    {"is_manager": "サブ会員は管理人にできません。代表者だけが管理人になれます。"}
                )
            instance.is_manager = False
        elif is_owner and "is_manager" in data:
            instance.is_manager = wants_manager

    def _sync_manager_role(self, instance):
        from .models import ClubManager
        from .manager_permissions import PERMISSION_FIELDS

        if not instance.is_manager:
            ClubManager.objects.filter(member=instance).delete()
            return
        role, _created = ClubManager.objects.get_or_create(member=instance)
        request = self.context.get("request")
        user = getattr(request, "user", None)
        club = instance.club
        if not user or not club or club.owner_id != user.id:
            return
        raw = (getattr(self, "initial_data", {}) or {}).get("manager_permissions")
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except (TypeError, ValueError):
                return
        if not isinstance(raw, dict):
            return
        for field in PERMISSION_FIELDS:
            if field in raw:
                setattr(role, field, str(raw[field]).lower() in ("true", "1", "yes", "True"))
        role.save()

    def get_manager_permissions(self, obj):
        from .manager_permissions import permission_map

        if not obj.is_manager:
            return None
        request = self.context.get("request")
        user = getattr(request, "user", None)
        club = obj.club
        if not user or not getattr(user, "is_authenticated", False) or club is None:
            return None
        if club.owner_id != user.id and obj.user_id != user.id:
            return None
        try:
            role = obj.manager_role
        except Exception:
            role = None
        return permission_map(role)

    def _sync_levels(self, instance):
        raw = getattr(self, "initial_data", {}) or {}
        if "levels" not in raw:
            return
        request = self.context.get("request")
        user = getattr(request, "user", None)
        club = instance.club
        if not user or not getattr(user, "is_authenticated", False) or club is None:
            return
        from .manager_permissions import has_permission
        if club.owner_id != user.id and not has_permission(user, club, "members"):
            return
        sync_member_levels(instance, raw.get("levels"))

    def create(self, validated_data):
        instance = super().create(validated_data)
        self._apply_role_flags(instance)
        instance.save(update_fields=["is_instructor", "is_worker", "is_manager"])
        if instance.is_worker:
            from .service_worker_schedule import ensure_worker_profile
            ensure_worker_profile(instance)
        self._sync_manager_role(instance)
        self._sync_levels(instance)
        return instance

    def update(self, instance, validated_data):
        from .manager_permissions import has_permission

        request = self.context.get("request")
        user = getattr(request, "user", None)
        club = instance.club
        is_owner = False
        if user and getattr(user, "is_authenticated", False) and club is not None:
            is_owner = club.owner_id == user.id
            is_self = instance.user_id == user.id or instance.owner_id == user.id
            if not is_owner and not is_self and not has_permission(user, club, "members"):
                raise serializers.ValidationError({"detail": "許可なし"})
            if not is_owner and not has_permission(user, club, "members"):
                validated_data.pop("manual_total_participation", None)
            if not is_owner and instance.user_id == user.id:
                validated_data.pop("has_paid_joining_fee", None)
                validated_data.pop("has_been_charged_joining_fee", None)
        if not is_owner:
            validated_data.pop("birth_date", None)
            validated_data.pop("gender", None)
        self._apply_role_flags(instance)
        with transaction.atomic():
            updated = super().update(instance, validated_data)
            if not updated.is_instructor:
                from .service_instructor_sessions import drop_live_instructor_assignments

                drop_live_instructor_assignments(updated)
            self._sync_manager_role(updated)
            self._sync_levels(updated)
        return updated

    def get_tickets(self, obj):
        grants = getattr(
            obj,
            "_prefetched_objects_cache",
            {},
        ).get(
            "ticket_grants",
            obj.ticket_grants.all(),
        )
    
        now = timezone.now()
    
        result = []
    
        for grant in grants:
            if not grant.ticket_type.active:
                continue
    
            if (
                grant.expires_at is not None
                and grant.expires_at < now
            ):
                continue
    
            used_quantity = sum(
                usage.quantity
                for usage in grant.usages.all()
                if usage.refunded_at is None
            )
    
            remaining_quantity = (
                grant.quantity - used_quantity
            )
    
            if remaining_quantity <= 0:
                continue
    
            result.append({
                "id": grant.id,
                "ticket_type_id": grant.ticket_type_id,
                "ticket_type_name": grant.ticket_type.name,
                "eligible_plan_ids": list(
                    grant.ticket_type.eligible_plans.values_list(
                        "id",
                        flat=True,
                    )
                ),
                "remaining_quantity": remaining_quantity,
                "expires_at": grant.expires_at,
            })
    
        return result   

    def get_pending_ticket_purchases(self, obj):
        """Pay-in-person ticket requests the club has not marked paid yet."""
        purchases = getattr(
            obj,
            "_prefetched_objects_cache",
            {},
        ).get(
            "ticket_purchases",
            obj.ticket_purchases.all(),
        )
        return [
            {
                "id": purchase.id,
                "package_name": purchase.package.name,
                "ticket_type_name": purchase.package.ticket_type.name,
                "quantity": purchase.quantity,
                "amount": purchase.amount,
                "created_at": purchase.created_at,
            }
            for purchase in sorted(purchases, key=lambda p: (p.created_at, p.id))
            if purchase.payment_method == "cash"
            and purchase.status == "pending"
        ]

    def get_subscription_items(self, obj):
        items = getattr(
            obj,
            "_prefetched_objects_cache",
            {}
        ).get(
            "subscription_items",
            obj.subscription_items.all()
        )
        return SubscriptionItemSerializer(items, many=True).data
    
    def get_subscription_state(self, obj):
        items = getattr(
            obj,
            "_prefetched_objects_cache",
            {}
        ).get(
            "subscription_items",
            obj.subscription_items.select_related("subscription").all()
        )
    
        def sort_key(x):
            if not x.subscription:
                return 0
            if not x.subscription.current_period_end:
                return 0
            return x.subscription.current_period_end
    
        item = max(items, key=sort_key, default=None)
    
        if not item or not item.subscription:
            return None
    
        sub = item.subscription
    
        return {
            "id": sub.id,
            "status": sub.status,
            "current_period_end": sub.current_period_end,
            "access_until": sub.access_until,
            "cancel_at_period_end": sub.cancel_at_period_end,
            "billing_anchor_day": sub.billing_anchor_day,
            "billing_mode": sub.billing_mode,
            "billing_method": sub.billing_method,
        }

    
            
    def get_age(self, obj):
        if not obj.birth_date:
            return None

        today = date.today()
        return (
            today.year
            - obj.birth_date.year
            - (
                (today.month, today.day)
                < (obj.birth_date.month, obj.birth_date.day)
            )
        )

    def get_other_owned_club_subdomains(self, obj):
        if not obj.user_id:
            return []

        cached = self.context.get("other_owned_club_subdomains")
        if cached is not None:
            return cached.get(obj.user_id, [])

        club = getattr(obj, "club", None)
        request = self.context.get("request")
        user = getattr(request, "user", None)
        if (
            not club
            or not user
            or not user.is_authenticated
            or club.owner_id != user.id
        ):
            return []

        return list(
            Member.objects.filter(
                user_id=obj.user_id,
                club__owner_id=club.owner_id,
                club__is_deleted=False,
            )
            .exclude(club_id=club.id)
            .values_list("club__subdomain", flat=True)
            .distinct()
        )

    
    def to_representation(self, instance):
        data = super().to_representation(instance)
        data.pop("participations", None)
        request = self.context.get("request")
        user = getattr(request, "user", None)
        owns_member = (
            user
            and getattr(user, "is_authenticated", False)
            and (user.id == instance.user_id or user.id == instance.owner_id)
        )
        if not owns_member:
            data.pop("accepted_join_terms", None)

        if not user or not user.is_authenticated:
            for field in [
                "subscription_state",
                "subscription_items",
                "participations",
                "total_participation",
                "this_month_participation",
                "manual_total_participation",
                "pending_ticket_purchases",
            ]:
                data.pop(field, None)
            self._hide_level_counts(data)
            self._hide_public_worker_private(data, instance)
            return data

        club = getattr(instance, "club", None)

        from .manager_permissions import has_permission

        if "viewer_is_manager" in self.context:
            viewer_is_manager = bool(self.context["viewer_is_manager"])
        elif club is not None:
            viewer_is_manager = (
                has_permission(user, club, "members")
                or has_permission(user, club, "member_payments")
            )
        else:
            viewer_is_manager = False

        can_see_financials = (
            user.id == instance.user_id           # self
            or user.id == instance.owner_id       # owns this member
            or (club and club.owner_id == user.id)  # club owner
            or viewer_is_manager
        )

        if not can_see_financials:
            data.pop("subscription_state", None)
            data.pop("subscription_items", None)
            data.pop("pending_ticket_purchases", None)
    

        if club is None:
            members = []
        else:
            members = getattr(instance, "_prefetched_objects_cache", {}).get(
                "members",
                club.members.all(),
            )

        if not isinstance(members, (list, tuple)):
            members = list(members)
        user_member = next((m for m in members if m.user_id == user.id), None)
        household_instructor = any(
            member.is_instructor
            and (member.user_id == user.id or member.owner_id == user.id)
            for member in members
        )

        if instance.user == user:
            return data

        if instance.owner == user:
            return data

        if household_instructor or (club is not None and club.owner_id == user.id) or (
            user_member and user_member.is_manager
        ):
            return data

        for field in [
            "participations",
            "total_participation",
            "this_month_participation",
            "manual_total_participation",
        ]:
            data.pop(field, None)
        self._hide_level_counts(data)
        self._hide_public_worker_private(data, instance)

        return data

    def _hide_public_worker_private(self, data, instance):
        """A salon worker shown on the public staff list keeps name, photo, intro, and courses."""
        club = getattr(instance, "club", None)
        owner_id = club.owner_id if club is not None else None
        if (
            not instance.is_worker
            or instance.is_instructor
            or instance.is_manager
            or instance.user_id == owner_id
        ):
            return
        for field in (
            "phone_number",
            "emergency_number",
            "birth_date",
            "gender",
            "furigana",
            "other_information",
            "tickets",
            "pending_ticket_purchases",
            "has_paid_joining_fee",
            "has_been_charged_joining_fee",
            "counts_for_family_discount",
        ):
            data.pop(field, None)

    def _hide_level_counts(self, data):
        levels = data.get("levels")
        if not isinstance(levels, list):
            return
        for row in levels:
            if not isinstance(row, dict):
                continue
            row.pop("manual_level_counts", None)
            row.pop("level_counts", None)
            row.pop("level_participation", None)

    def _participations(self, obj):
        prefetched = getattr(obj, "_prefetched_objects_cache", {}).get("participations")
        if prefetched is not None:
            return prefetched

        club_id = getattr(obj, "club_id", None)
        if not club_id:
            return obj.participations.all()

        grouped = self.context.get("_participation_by_member")
        if grouped is None:
            grouped = defaultdict(list)
            rows = Participation.objects.filter(member__club_id=club_id).only(
                "id",
                "member_id",
                "total_count",
                "monthly_count",
            )
            for row in rows:
                grouped[row.member_id].append(row)
            self.context["_participation_by_member"] = grouped
        return grouped.get(obj.id, [])

    def get_total_participation(self, obj):
        parts = self._participations(obj)
        return obj.manual_total_participation + sum(p.total_count for p in parts)

    def get_this_month_participation(self, obj):
        parts = self._participations(obj)
        return sum(p.monthly_count for p in parts)

    def get_levels(self, obj):
        prefetched = getattr(obj, "_prefetched_objects_cache", {}).get("levels")
        if prefetched is not None:
            return [member_level_data(row) for row in prefetched]
        return member_levels_data(obj)


class LessonSerializer(serializers.ModelSerializer):
    instructor = serializers.SerializerMethodField()
    instructors = serializers.SerializerMethodField()
    near_substitution = serializers.SerializerMethodField()
    near_cancel = serializers.SerializerMethodField()
    instructor_id = serializers.IntegerField(write_only=True, required=False, allow_null=True)
    instructor_ids = BlankableIdListField(
        write_only=True,
        required=False,
    )
    instructor_fee = BlankableIntegerField(required=False, allow_null=True)
    club = serializers.PrimaryKeyRelatedField(read_only=True)

    allowed_plans = serializers.PrimaryKeyRelatedField(many=True, queryset=MembershipPlan.objects.all(), required=False)

    # NEW: Lesson background color.
    background_color = serializers.CharField(max_length=7, required=False, default="#FFFFFF")

    age_min = BlankableIntegerField(
        required=False,
        allow_null=True,
    )
    age_max = BlankableIntegerField(
        required=False,
        allow_null=True,
    )
    allowed_gender = serializers.CharField(
        required=False,
        allow_blank=True,
        allow_null=True,
    )
    member_reservation_max_count = BlankableIntegerField(
        required=False,
        allow_null=True,
    )
    member_reservation_max_days_ahead = BlankableIntegerField(
        required=False,
        allow_null=True,
    )
    visitor_reservation_max_count = BlankableIntegerField(
        required=False,
        allow_null=True,
    )
    visitor_reservation_max_days_ahead = BlankableIntegerField(
        required=False,
        allow_null=True,
    )

    total_participation = serializers.SerializerMethodField()
    monthly_participation = serializers.SerializerMethodField()
    monthly_average = serializers.SerializerMethodField()
    reservation_menu = serializers.SerializerMethodField()
    expected_member_ids = serializers.SerializerMethodField()
    canceled_dates = serializers.SerializerMethodField()
    reservation_catalog = serializers.SerializerMethodField()


    class Meta:
        model = Lesson
        fields = [
            "id",
            "club",
            "instructor",
            "instructors",
            "near_substitution",
            "near_cancel",
            "section_id",
            "instructor_id",
            "instructor_ids",
            "instructor_fee",
            "title",
            "weekday",
            "start_time",
            "end_time",
            "description",
            "picture",
            "total_participation",
            "monthly_participation",
            "monthly_average",
            "background_color",

            "allowed_plans",
            "reservation_limit",
            "reservation_only",
            "trial_disabled",


            # Visitor
            "visitor_reservation_disabled",

            # Member
            "member_reservation_disabled",

            "member_reservation_max_count",
            "member_reservation_max_days_ahead",
            "visitor_reservation_max_count",
            "visitor_reservation_max_days_ahead",

            "reservation_payment_options",
            "reservation_menu",
            "reservation_catalog",

            "age_min",
            "age_max",
            "allowed_gender",
            "occurs_on",
            "makeup_source",
            "replaces_on",
            "expected_member_ids",
            "canceled_dates",
            "inactivated_at",
        ]
        read_only_fields = [
            "id",
            "inactivated_at",
            "reservation_menu",
            "reservation_catalog",
            "instructors",
            "near_substitution",
            "near_cancel",
            "expected_member_ids",
            "canceled_dates",
            "makeup_source",
            "replaces_on",
        ]

    def get_expected_member_ids(self, obj):
        return list(obj.expected_members.values_list("id", flat=True))

    def get_canceled_dates(self, obj):
        rows = getattr(obj, "bookable_date_cancels", None)
        if rows is None:
            from datetime import timedelta

            from django.utils import timezone

            from .models import LessonDateCancel

            today = timezone.localdate()
            rows = LessonDateCancel.objects.filter(
                lesson=obj,
                date__gte=today,
                date__lte=today + timedelta(days=400),
            ).order_by("date")
        return [row.date.isoformat() for row in rows]

    def get_reservation_menu(self, obj):
        from .service_reservation_catalog import lesson_menu

        return lesson_menu(obj)

    def get_reservation_catalog(self, obj):
        from .service_reservation_catalog import lesson_catalog_payload

        return lesson_catalog_payload(obj)

    def create(self, validated_data):
        with transaction.atomic():
            lesson = super().create(validated_data)
            _sync_reservation_catalog(self, lesson, "lesson")
        return lesson

    def validate_allowed_gender(self, value):
        return validate_allowed_gender_value(value)

    def validate_reservation_payment_options(self, value):
        from .cash_reservations import PAYMENT_OPTIONS, clean_payment_option

        try:
            option = clean_payment_option(value)
        except ValueError as exc:
            raise serializers.ValidationError(str(exc)) from exc
        if option not in PAYMENT_OPTIONS:
            raise serializers.ValidationError("支払い方法の設定が正しくありません。")
        return option

    def validate(self, attrs):
        club = (
            self.instance.club
            if self.instance
            else self.context.get("club")
        )

        if not club:
            raise serializers.ValidationError({
                "club": (
                    "このレッスンを追加するクラブを特定できませんでした。"
                    "ページを再読み込みしてから、もう一度お試しください。"
                )
            })

        validate_age_range_attrs(attrs, self.instance)
        validate_reservation_cap_attrs(attrs, self.instance)

        from .cash_reservations import OPTION_CASH, card_payments_ready

        if "reservation_payment_options" in attrs:
            if not card_payments_ready(club):
                attrs["reservation_payment_options"] = OPTION_CASH
        elif not self.instance and not card_payments_ready(club):
            attrs["reservation_payment_options"] = OPTION_CASH

        from .layout_templates import club_has_member_section

        if not club_has_member_section(club.page_content):
            attrs["trial_disabled"] = True
            attrs["member_reservation_disabled"] = True

        allowed_plans = attrs.get(
            "allowed_plans",
            list(self.instance.allowed_plans.all())
            if self.instance
            else []
        )



        reservation_only = attrs.get(
            "reservation_only",
            self.instance.reservation_only
            if self.instance
            else False
        )

        reservation_limit = attrs.get(
            "reservation_limit",
            self.instance.reservation_limit
            if self.instance
            else None
        )

        invalid_plans = [
            plan
            for plan in allowed_plans
            if plan.club_id != club.id
        ]

        if invalid_plans:
            raise serializers.ValidationError({
                "allowed_plans": (
                    "レッスンの対象プランは、このクラブのプランのみ選択できます。"
                )
            })

        bundle_plans = [
            plan
            for plan in allowed_plans
            if plan.bundled_plans.exists()
        ]

        if bundle_plans:
            raise serializers.ValidationError({
                "allowed_plans": (
                    "セットプランはレッスンの対象プランに指定できません。内訳の個別プランを選んでください。"
                )
            })



        if (
            reservation_limit is not None
            and reservation_limit < 1
        ):
            raise serializers.ValidationError({
                "reservation_limit": (
                    "予約上限は1以上にしてください。"
                )
            })


        if reservation_only and allowed_plans:
            raise serializers.ValidationError({
                "allowed_plans": (
                    "予約専用レッスンには会員プランを設定できません。"
                )
            })

        start_time = attrs.get(
            "start_time",
            self.instance.start_time if self.instance else None
        )

        end_time = attrs.get(
            "end_time",
            self.instance.end_time if self.instance else None
        )

        section_id = attrs.get(
            "section_id",
            self.instance.section_id if self.instance else None
        )

        weekday = attrs.get(
            "weekday",
            self.instance.weekday if self.instance else None
        )

        if start_time is not None and end_time is not None:
            if start_time >= end_time:
                raise serializers.ValidationError({
                    "end_time": "終了時間は開始時間より後にしてください。"
                })

            # A lesson with no schedule is inactive and cannot overlap with
            # anything. One in a schedule never overlaps another there.
            if section_id is not None:
                from .service_lesson_inactive import (
                    NO_SCHEDULE_MESSAGE,
                    OVERLAP_MESSAGE,
                    club_schedule_section_ids,
                    overlapping_lessons,
                )

                moving = (
                    self.instance is not None
                    and "section_id" in attrs
                    and attrs["section_id"] != self.instance.section_id
                )
                if moving and section_id not in club_schedule_section_ids(club):
                    raise serializers.ValidationError({
                        "section_id": NO_SCHEDULE_MESSAGE
                    })

                if overlapping_lessons(
                    club,
                    section_id,
                    weekday,
                    start_time,
                    end_time,
                    self.instance.id if self.instance else None,
                ).exists():
                    if moving:
                        raise serializers.ValidationError({
                            "section_id": OVERLAP_MESSAGE
                        })
                    raise serializers.ValidationError({
                        "start_time": (
                            "同じ曜日・セクションに、時間が重なるレッスンが既にあります。"
                        )
                    })

        if (
            self.instance is not None
            and "section_id" in attrs
            and attrs["section_id"] is None
            and self.instance.section_id is not None
        ):
            raise serializers.ValidationError({
                "section_id": (
                    "スケジュールから外すには「非稼働にする」を使ってください。"
                )
            })

        return attrs  
  
    def get_instructor(self, obj):
        instructors = self.get_instructors(obj)
        return instructors[0] if instructors else None

    def get_instructors(self, obj):
        from .models import LessonInstructor

        links = list(
            LessonInstructor.objects.filter(lesson=obj)
            .select_related("instructor")
            .order_by("position", "id")
        )
        if links:
            return [
                {"id": link.instructor_id, "full_name": link.instructor.full_name}
                for link in links
                if link.instructor_id
            ]
        if obj.instructor_id and obj.instructor:
            return [{"id": obj.instructor.id, "full_name": obj.instructor.full_name}]
        return []

    def get_near_substitution(self, obj):
        from .service_instructor_sessions import near_lesson_substitution

        return near_lesson_substitution(obj)

    def get_near_cancel(self, obj):
        from datetime import timedelta

        from django.utils import timezone

        start = timezone.localdate()
        end = start + timedelta(days=6)
        rows = getattr(obj, "near_date_cancels", None)
        if rows is None:
            from .models import LessonDateCancel

            rows = LessonDateCancel.objects.filter(
                lesson=obj,
                date__gte=start,
                date__lte=end,
            ).order_by("date")
        else:
            rows = [row for row in rows if start <= row.date <= end]
        row = min(rows, key=lambda item: item.date, default=None)
        if row is None:
            return None
        makeups = getattr(obj, "linked_makeups", None)
        if makeups is None:
            makeups = obj.makeup_lessons.filter(replaces_on=row.date)
        makeup = next((item for item in makeups if item.replaces_on == row.date), None)
        payload = {"date": row.date.isoformat(), "note": row.note or ""}
        if makeup is not None and makeup.occurs_on and makeup.occurs_on >= start:
            payload["makeup_date"] = makeup.occurs_on.isoformat()
            payload["makeup_start"] = makeup.start_time.strftime("%H:%M")
            payload["makeup_end"] = makeup.end_time.strftime("%H:%M")
        return payload

    def get_total_participation(self, obj):
        annotated = getattr(obj, "annotated_total_participation", None)
        if annotated is not None:
            return annotated
        return obj.participations.aggregate(total=Sum("total_count"))["total"] or 0

    def get_monthly_participation(self, obj):
        annotated = getattr(obj, "annotated_monthly_participation", None)
        if annotated is not None:
            return annotated
        return obj.participations.aggregate(total=Sum("monthly_count"))["total"] or 0


    def get_monthly_average(self, obj):
        total = self.get_total_participation(obj)
        if hasattr(obj, 'created') and obj.created:
            days = (timezone.localdate() - obj.created.date()).days
        else:
            days = 30
        months = max(days / 30, 1)  
        return round(total / months, 2)

    def _sync_instructors(self, instance):
        from .service_instructor_sessions import set_default_instructors

        data = getattr(self, "initial_data", {}) or {}
        if "instructor_ids" in data:
            if hasattr(data, "getlist"):
                raw = data.getlist("instructor_ids")
            else:
                raw = data.get("instructor_ids")
            if isinstance(raw, str):
                raw = [part for part in raw.split(",") if part.strip()]
            if not isinstance(raw, list):
                raw = [raw] if raw not in (None, "") else []
            raw = [item for item in raw if item not in (None, "")]
            payload, message = set_default_instructors(instance, raw)
            if message:
                raise serializers.ValidationError({"instructor_ids": message})
            return payload
        if "instructor_id" in data:
            raw = data.get("instructor_id")
            ids = [] if raw in (None, "", "null") else [raw]
            payload, message = set_default_instructors(instance, ids)
            if message:
                raise serializers.ValidationError({"instructor_id": message})
            return payload
        return None

    def create(self, validated_data):
        validated_data.pop("instructor_ids", None)
        with transaction.atomic():
            instance = super().create(validated_data)
            self._sync_instructors(instance)
            _sync_reservation_catalog(self, instance, "lesson")
        return instance

    def update(self, instance, validated_data):
        with transaction.atomic():
            clear_allowed_plans = self.initial_data.get(
                "clear_allowed_plans"
            )

            allowed_plans = validated_data.pop(
                "allowed_plans",
                None
            )
            validated_data.pop("instructor_ids", None)

            # Moving an inactive lesson into a schedule makes it active.
            if (
                instance.section_id is None
                and validated_data.get("section_id") is not None
            ):
                validated_data["inactivated_at"] = None

            instance = super().update(
                instance,
                validated_data
            )

            if clear_allowed_plans == "true":
                instance.allowed_plans.clear()
            elif allowed_plans is not None:
                instance.allowed_plans.set(allowed_plans)

            self._sync_instructors(instance)
            _sync_reservation_catalog(self, instance, "lesson")
        return instance




def _event_is_past(event):
    from django.utils import timezone

    starts_on = timezone.localtime(event.starts_at).date()
    return starts_on < timezone.localdate()


def _event_reservation_detail(row, user=None):
    from .cash_reservations import cash_state, owner_cash_flags
    from .reservation_person import reservation_person_fields
    from .service_event_read import reservation_addons_payload

    detail = {
        "id": row.id,
        "member": row.member_id,
        "member_name": row.member.full_name if row.member_id else "",
        "full_name": row.full_name,
        "email": row.email,
        "phone_number": row.phone_number,
        **reservation_person_fields(row),
        "status": row.status,
        "reservation_type": row.reservation_type,
        "amount": row.amount,
        "price_name": row.price_name,
        "addons": reservation_addons_payload(row),
        "canceled": row.canceled,
        "refunded_at": row.refunded_at,
        "created_at": row.created_at,
        "payment_method": row.payment_method,
        "paid_at": row.paid_at,
        "no_show": row.no_show,
        "cash_status": cash_state(row),
    }
    detail.update(owner_cash_flags(row, user))
    return detail


def _event_reservation_urls(row, user, event):
    if user is None or not getattr(user, "is_authenticated", False):
        return None, None

    from .service_event_read import owned_member_ids

    owned = owned_member_ids(event.club, user)
    if owned:
        is_own = row.member_id in owned
    else:
        email = (user.email or "").strip().lower()
        is_own = bool(email) and (row.email or "").strip().lower() == email

    if not is_own:
        return None, None

    from .reservation_cancel import (
        cancel_url,
        participant_may_restore,
        restore_url,
    )

    if row.canceled:
        if not participant_may_restore(row):
            return None, None
        return None, restore_url(row.club, "event", row.id)
    if event.starts_at <= timezone.now():
        return None, None
    return cancel_url(row.club, "event", row.id), None


class EventAddonSerializer(serializers.ModelSerializer):
    class Meta:
        model = EventAddon
        fields = [
            "id",
            "name",
            "amount",
            "position",
        ]


class EventPriceSerializer(serializers.ModelSerializer):
    included_names = serializers.SerializerMethodField()
    addons = EventAddonSerializer(many=True, read_only=True)

    class Meta:
        model = EventPrice
        fields = [
            "id",
            "name",
            "amount",
            "for_members",
            "for_visitors",
            "position",
            "included_names",
            "addons",
        ]

    def get_included_names(self, price):
        divisions = sorted(price.divisions.all(), key=lambda item: (item.position, item.id))
        brackets = sorted(price.brackets.all(), key=lambda item: (item.position, item.id))
        return [item.name for item in divisions] + [item.name for item in brackets]


class MemberRecordSerializer(serializers.ModelSerializer):
    price_name = serializers.SerializerMethodField()
    amount = serializers.SerializerMethodField()

    class Meta:
        model = MemberRecord
        fields = [
            "id",
            "member",
            "user",
            "event",
            "reservation",
            "kind",
            "name",
            "occurred_on",
            "result",
            "description",
            "details",
            "price_name",
            "amount",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "user",
            "event",
            "reservation",
            "price_name",
            "amount",
            "created_at",
            "updated_at",
        ]
        extra_kwargs = {
            "member": {"required": False, "allow_null": True},
        }

    def get_price_name(self, record):
        reservation = record.reservation
        if reservation is None:
            return ""
        return reservation.price_name or ""

    def get_amount(self, record):
        reservation = record.reservation
        if reservation is None:
            return None
        from .service_event_read import reservation_base_amount

        return reservation_base_amount(reservation)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        from .manager_permissions import has_permission

        request = self.context.get("request")
        user = getattr(request, "user", None)
        club = getattr(self.instance, "club", None) if self.instance is not None else None
        can_reassign = (
            self.instance is not None
            and user is not None
            and getattr(user, "is_authenticated", False)
            and club is not None
            and has_permission(user, club, "members")
        )
        if self.instance is not None and not can_reassign:
            self.fields["member"].read_only = True

    def validate_name(self, value):
        text = (value or "").strip()
        if not text:
            raise serializers.ValidationError("名前を入力してください。")
        if len(text) > 200:
            raise serializers.ValidationError("名前は200文字以内にしてください。")
        return text

    def validate_result(self, value):
        text = (value or "").strip()
        if len(text) > 80:
            raise serializers.ValidationError("結果は80文字以内にしてください。")
        return text

    def validate_description(self, value):
        text = (value or "").strip()
        if len(text) > 4000:
            raise serializers.ValidationError("説明は4000文字以内にしてください。")
        return text

    def validate_details(self, value):
        if value in (None, ""):
            return []
        if not isinstance(value, list):
            raise serializers.ValidationError("詳細は項目の一覧で入力してください。")
        cleaned = []
        for item in value:
            if not isinstance(item, dict):
                continue
            label = str(item.get("label") or "").strip()
            detail_value = str(item.get("value") or "").strip()
            if not label and not detail_value:
                continue
            if not label:
                raise serializers.ValidationError("項目名を入力してください。")
            if len(label) > 40:
                raise serializers.ValidationError("項目名は40文字以内にしてください。")
            if len(detail_value) > 200:
                raise serializers.ValidationError("項目の内容は200文字以内にしてください。")
            cleaned.append({"label": label, "value": detail_value})
        if len(cleaned) > 30:
            raise serializers.ValidationError("項目は30件までです。")
        return cleaned


class EventSerializer(serializers.ModelSerializer):
    prices = EventPriceSerializer(many=True, read_only=True)
    addons = EventAddonSerializer(many=True, read_only=True)
    spots_taken = serializers.SerializerMethodField()
    spots_left = serializers.SerializerMethodField()
    my_reservation = serializers.SerializerMethodField()
    my_reservations = serializers.SerializerMethodField()
    guests = serializers.SerializerMethodField()
    test = serializers.SerializerMethodField()
    competition = serializers.SerializerMethodField()
    duel = serializers.SerializerMethodField()
    tournament = serializers.SerializerMethodField()
    team_battle = serializers.SerializerMethodField()
    team_tournament = serializers.SerializerMethodField()
    results = serializers.SerializerMethodField()

    class Meta:
        model = Event
        fields = [
            "id",
            "section_id",
            "title",
            "description",
            "terms",
            "picture",
            "starts_at",
            "reservations_open_until",
            "prices",
            "addons",
            "reservation_limit",
            "audience",
            "visitor_booking_confirm",
            "visitor_booking_auth",
            "reservation_payment_options",
            "test",
            "competition",
            "duel",
            "tournament",
            "team_battle",
            "team_tournament",
            "title_color",
            "description_color",
            "detail_color",
            "button_color",
            "button_text_color",
            "spots_taken",
            "spots_left",
            "my_reservation",
            "my_reservations",
            "guests",
            "results",
            "archive_visibility",
            "reservations_paused",
            "canceled_at",
            "cancel_reason",
            "cancel_visible_until",
        ]

    def to_representation(self, event):
        from .visitor_booking import event_booking_auth, event_booking_confirm

        data = super().to_representation(event)
        data["visitor_booking_confirm"] = event_booking_confirm(event)
        data["visitor_booking_auth"] = event_booking_auth(event)
        return data

    def _held_count(self, event):
        from .service_event_read import held_count

        return held_count(event)

    def get_test(self, event):
        from .service_member_record import event_test, test_payload

        test = event_test(event)
        if test is None:
            return None
        return test_payload(test)

    def _viewer(self):
        request = self.context.get("request")
        return getattr(request, "user", None)

    def _draw_value(self, sheet, payload):
        if sheet is None:
            return None
        if not self.context.get("include_event_boards"):
            from .service_member_record import test_payload

            return test_payload(sheet)
        return payload()

    def get_competition(self, event):
        from .service_competition import competition_payload
        from .service_member_record import event_competition

        competition = event_competition(event)
        return self._draw_value(
            competition,
            lambda: competition_payload(competition, self._viewer()),
        )

    def get_duel(self, event):
        from .service_member_record import duel_payload, event_duel

        duel = event_duel(event)
        return self._draw_value(
            duel,
            lambda: duel_payload(duel, self._viewer()),
        )

    def get_tournament(self, event):
        from .service_tournament import event_tournament, tournament_payload

        tournament = event_tournament(event)
        return self._draw_value(
            tournament,
            lambda: tournament_payload(tournament, self._viewer()),
        )

    def get_team_battle(self, event):
        from .service_team_battle import event_team_battle, team_battle_payload

        battle = event_team_battle(event)
        return self._draw_value(
            battle,
            lambda: team_battle_payload(battle, self._viewer()),
        )

    def get_team_tournament(self, event):
        from .service_team_tournament import event_team_tournament, team_tournament_payload

        tournament = event_team_tournament(event)
        return self._draw_value(
            tournament,
            lambda: team_tournament_payload(tournament, self._viewer()),
        )

    def get_results(self, event):
        if not self.context.get("include_event_boards"):
            return None
        if event.archive_visibility:
            return None
        from .service_member_record import (
            visible_competition_results,
            visible_test_results,
        )

        request = self.context.get("request")
        user = getattr(request, "user", None)
        test_rows = visible_test_results(event, user)
        if test_rows is not None:
            return test_rows
        return visible_competition_results(event, user)

    def get_spots_taken(self, event):
        return self._held_count(event)

    def get_spots_left(self, event):
        if event.reservation_limit is None:
            return None
        return max(event.reservation_limit - self._held_count(event), 0)

    def _my_reservations(self, event):
        cached = getattr(event, "_my_reservations", None)
        if cached is not None:
            return cached

        request = self.context.get("request")
        user = getattr(request, "user", None)
        if user is None or not user.is_authenticated or _event_is_past(event):
            event._my_reservations = []
            return []

        from .service_event_read import event_reservations, owned_member_ids, placed_ids_for_event

        owned = owned_member_ids(event.club, user)
        rows = event_reservations(event)
        if owned:
            ordered = [row for row in rows if row.member_id in owned]
        else:
            email = (user.email or "").strip().lower()
            if not email:
                event._my_reservations = []
                return []
            ordered = [
                row
                for row in rows
                if (row.email or "").strip().lower() == email
            ]

        from .reservation_cancel import PARTICIPANT_PLACEMENT_MESSAGE

        placed_ids = placed_ids_for_event(event)
        cached = []
        for row in ordered:
            if row.status != EventReservation.Status.PAID:
                continue
            detail = _event_reservation_detail(row, user)
            cancel, restore = _event_reservation_urls(row, user, event)
            if row.id in placed_ids and cancel:
                cancel = None
                detail["cancel_block"] = PARTICIPANT_PLACEMENT_MESSAGE
            detail["cancel_url"] = cancel
            detail["restore_url"] = restore
            cached.append(detail)
        event._my_reservations = cached
        return cached

    def get_my_reservations(self, event):
        return self._my_reservations(event)

    def get_my_reservation(self, event):
        rows = self._my_reservations(event)
        return rows[0] if rows else None

    def _viewer_can_manage(self, event):
        if hasattr(self, "_can_manage_events"):
            return self._can_manage_events

        request = self.context.get("request")
        user = getattr(request, "user", None)
        allowed = False
        if user is not None and user.is_authenticated:
            from .manager_permissions import has_permission

            allowed = has_permission(user, event.club, "events")

        self._can_manage_events = allowed
        return allowed

    def get_guests(self, event):
        if not self.context.get("include_event_boards"):
            return None
        if not self._viewer_can_manage(event):
            return None
        if event.archive_visibility or event.canceled_at:
            return []

        request = self.context.get("request")
        user = getattr(request, "user", None)
        from .service_event_read import event_reservations, placed_ids_for_event

        rows = event_reservations(event)
        from .reservation_cancel import (
            OWNER_PLACEMENT_MESSAGE,
            PARTICIPANT_PLACEMENT_MESSAGE,
        )

        placed_ids = placed_ids_for_event(event)
        details = []
        for row in rows:
            if row.status != EventReservation.Status.PAID:
                continue
            detail = _event_reservation_detail(row, user)
            cancel, restore = _event_reservation_urls(row, user, event)
            placed = row.id in placed_ids
            if self._viewer_can_manage(event):
                from .reservation_cancel import (
                    cancel_url,
                    owner_may_cancel_free,
                    owner_may_restore_free,
                    restore_url,
                )
                from .service_reservation_refund import event_reservation_is_refundable

                if placed:
                    cancel = None
                    detail["cancel_block"] = OWNER_PLACEMENT_MESSAGE
                elif owner_may_cancel_free(row, user):
                    cancel = cancel_url(row.club, "event", row.id)
                elif owner_may_restore_free(row, user):
                    restore = restore_url(row.club, "event", row.id)
                detail["can_refund"] = event_reservation_is_refundable(
                    row, user, placed=placed
                )
                detail["can_dismiss"] = (
                    not placed
                    and not row.canceled
                    and not row.refunded_at
                    and row.status in {
                        EventReservation.Status.UNPAID,
                        EventReservation.Status.NOT_STARTED,
                    }
                    and not row.stripe_payment_intent_id
                    and not row.paid_at
                )
            elif placed and cancel:
                cancel = None
                detail["cancel_block"] = PARTICIPANT_PLACEMENT_MESSAGE
            detail["cancel_url"] = cancel
            detail["restore_url"] = restore
            details.append(detail)
        return details


class EventBoardsSerializer(EventSerializer):
    class Meta(EventSerializer.Meta):
        fields = [
            "id",
            "competition",
            "duel",
            "tournament",
            "team_battle",
            "team_tournament",
            "results",
            "guests",
        ]


def visible_club_events(club, request):
    user = getattr(request, "user", None)
    authenticated = user is not None and user.is_authenticated
    is_owner = authenticated and club.owner_id == user.id
    is_member = False
    if authenticated and not is_owner:
        is_member = any(
            row.user_id == user.id or row.owner_id == user.id
            for row in club.members.all()
        )
    now = timezone.now()
    from .service_event import expire_canceled_events

    expire_canceled_events(club)
    visible = []
    for event in club.events.all():
        if (
            event.canceled_at
            and event.cancel_visible_until
            and event.cancel_visible_until <= now
        ):
            continue
        visibility = event.archive_visibility
        if not visibility or is_owner or visibility == "public":
            visible.append(event)
        elif visibility == "members" and is_member:
            visible.append(event)
    for event in visible:
        event.club = club
    return visible


_YOUTUBE_ID = re.compile(
    r"(?:youtu\.be/|youtube\.com/(?:watch\?v=|embed/|shorts/))([A-Za-z0-9_-]{11})"
)


def _news_url(value):
    text = (value or "").strip()
    if text and not text.lower().startswith(("http://", "https://")):
        return "https://" + text
    return text


class ClubNewsSerializer(serializers.ModelSerializer):
    class Meta:
        model = ClubNews
        fields = [
            "id",
            "club",
            "category",
            "title",
            "published_on",
            "summary",
            "body",
            "image",
            "youtube_url",
            "author_name",
            "link_url",
            "link_label",
            "members_only",
            "created_at",
        ]
        read_only_fields = ["id", "created_at"]
        extra_kwargs = {
            "category": {"error_messages": {"does_not_exist": "カテゴリーを選び直してください。"}},
        }

    def to_internal_value(self, data):
        # URLField rejects facebook.com, so add https before that check.
        if hasattr(data, "copy"):
            data = data.copy()
        else:
            data = dict(data)
        for key in ("youtube_url", "link_url"):
            if key in data:
                data[key] = _news_url(data.get(key))
        return super().to_internal_value(data)

    def validate(self, attrs):
        # A post stays with the club it was written for.
        if self.instance is not None:
            attrs.pop("club", None)
        club = self.instance.club if self.instance is not None else attrs["club"]
        category = attrs.get("category")
        if category is not None and category.club_id != club.id:
            raise serializers.ValidationError({"category": "カテゴリーを選び直してください。"})
        keeps_current = "category" not in attrs and getattr(self.instance, "category_id", None)
        if category is None and not keeps_current:
            attrs["category"] = club.news_categories.order_by("-is_default", "order", "id").first()
        return attrs

    def validate_youtube_url(self, value):
        text = (value or "").strip()
        if text and not _YOUTUBE_ID.search(text):
            raise serializers.ValidationError("YouTubeのURLを入力してください。")
        return text

    def validate_link_url(self, value):
        return (value or "").strip()

    def validate_link_label(self, value):
        return (value or "").strip()


class ClubSerializer(serializers.ModelSerializer):
    members = serializers.SerializerMethodField()
    service_staff = serializers.SerializerMethodField()
    lessons = LessonSerializer(many=True, read_only=True)
    events = serializers.SerializerMethodField()
    current_user = serializers.SerializerMethodField()
    today = serializers.SerializerMethodField()
    home_images = SlateImageSerializer(many=True, read_only=True)
    home = serializers.JSONField()
    warning_message = serializers.SerializerMethodField()
    frozen = serializers.SerializerMethodField()
    platform_bill = serializers.SerializerMethodField()
    slate_images = SlateImageSerializer(many=True, read_only=True)
    level_systems = LevelSystemSerializer(many=True, read_only=True)
    join_requests = serializers.SerializerMethodField()
    my_join_requests = serializers.SerializerMethodField()
    membership_plans = serializers.SerializerMethodField()
    ticket_types = serializers.SerializerMethodField()
    ticket_packages = serializers.SerializerMethodField()
    membership_plan_groups = MembershipPlanGroupSerializer(many=True, read_only=True, source="membershipplangroup_set")
    invoices = serializers.SerializerMethodField()
    has_member_subscription = serializers.SerializerMethodField()
    custom_domain = serializers.CharField(read_only=True, allow_null=True)
    custom_domain_status = serializers.CharField(read_only=True)
    custom_domain_target = serializers.SerializerMethodField()

    def get_service_staff(self, club):
        """Public salon staff: name, photo, introduction, and course names."""
        from django.core.exceptions import ObjectDoesNotExist

        request = self.context.get("request")
        rows = [member for member in club.members.all() if member.is_worker]
        rows.sort(key=lambda member: (
            0 if member.user_id == club.owner_id else 1,
            member.full_name or "",
        ))
        payload = []
        for member in rows:
            names = []
            try:
                courses = [
                    course for course in member.worker_profile.courses.all()
                    if course.active
                ]
                courses.sort(key=lambda course: (course.position, course.name))
                names = [course.name for course in courses]
            except ObjectDoesNotExist:
                names = []
            picture = None
            if member.picture:
                picture = member.picture.url
                if request is not None and picture.startswith("/"):
                    picture = request.build_absolute_uri(picture)
            payload.append({
                "id": member.id,
                "full_name": member.full_name,
                "picture": picture,
                "introduction": member.introduction or "",
                "is_owner": member.user_id == club.owner_id,
                "service_courses": names,
            })
        return payload

    def get_members(self, club):
        request = self.context.get("request")
        user = getattr(request, "user", None)
        members = list(club.members.all())

        if not user or not user.is_authenticated:
            visible = [
                member for member in members
                if member.is_instructor or member.is_manager or member.user_id == club.owner_id
            ]
            return self._member_data(club, visible, viewer_is_manager=False)

        from .manager_permissions import has_permission

        viewer_is_manager = (
            has_permission(user, club, "members")
            or has_permission(user, club, "member_payments")
        )
        visible = [
            member for member in members
            if member.is_instructor
            or member.is_manager
            or member.user_id == club.owner_id
            or member.user_id == user.id
            or member.owner_id == user.id
        ]
        return self._member_data(
            club,
            visible,
            viewer_is_manager=viewer_is_manager,
        )

    def _member_data(self, club, members, *, viewer_is_manager):
        context = {**self.context, "viewer_is_manager": viewer_is_manager}
        request = self.context.get("request")
        user = getattr(request, "user", None)
        if (
            user
            and user.is_authenticated
            and (
                club.owner_id == user.id
                or viewer_is_manager
            )
        ):
            context["other_owned_club_subdomains"] = (
                other_owned_club_subdomains_map(club, members)
            )
        else:
            context["other_owned_club_subdomains"] = {}
        return MemberSerializer(members, many=True, context=context).data

    def get_custom_domain_target(self, club):
        from django.conf import settings
        return getattr(settings, "CUSTOM_DOMAIN_TARGET_IP", "13.158.230.76")

    def get_events(self, club):
        request = self.context.get("request")
        visible = visible_club_events(club, request)
        return EventSerializer(visible, many=True, context=self.context).data

    class Meta:
        model = Club
        fields = [
            "id",
            "owner",
            "title",
            "subdomain",
            "custom_domain",
            "custom_domain_status",
            "custom_domain_target",
            "members",
            "service_staff",
            "join_requests",
            "my_join_requests",
            "lessons",
            "events",
            "home",
            "system",
            "trial",
            "contact",
            "picture",
            "favicon",           
            "og_image", 
            "current_user",
            "today",
            "home_images",
            "search_description",
            "has_attendance",
            "show_merch",
            "merch_audience",
            "merch_payment_options",
            "merch_visitor_auth",
            "attendance_qr_enabled",
            "attendance_qr_minutes_before",
            "attendance_qr_minutes_after",
            "attendance_qr_token",
            "level_systems",
            "trial_start_date",
            "expiration_date",

            #gym to me stripe
         
            "subscription_active",
            "subscription_cancel_at_period_end",
            "subscription_current_period_end", 

            "subscription_mode",
            "stripe_anchor_date",
            "has_member_subscription",
            "joining_fee",
            "default_instructor_lesson_fee",
            "default_reservation_only",
            "default_reservation_limit",
            "lesson_reservation_payment_options",
            "default_lesson_instructors",
            "service_slot_step_minutes",
            "service_reservation_payment_options",
            "service_allow_choose_worker",
            "service_worker_assignment",
            "join_picture_mode",
            "join_picture_min_age",
            "join_terms",

            #member to gym stripe
            "stripe_charges_enabled",
            "stripe_payouts_enabled",
            "stripe_onboarding_completed",
            "stripe_details_submitted",
            "stripe_account_id",

            "warning_message",
            "frozen",
            "platform_bill",
            "slate_images",
            "page_content",
            "membership_plans",
            "membership_plan_groups",
            "stripe_subscription_id",
            "invoices",
            "trials_disabled",
            "visitor_reservations_disabled",
            "visitor_booking_confirm",
            "visitor_booking_auth",

            "member_reservations_disabled",
            "member_reservation_max_count",
            "member_reservation_max_days_ahead",
            "visitor_reservation_max_count",
            "visitor_reservation_max_days_ahead",
            "reservation_catalog",

            "ticket_types",
            "ticket_packages",
            "layout",
            "language",
            "default_background_color",
        ]
        read_only_fields = [
            "id",
            "stripe_charges_enabled",
            "stripe_payouts_enabled",
            "stripe_onboarding_completed",
            "stripe_details_submitted",

            "subscription_active",
            "subscription_cancel_at_period_end",
            "subscription_current_period_end",
            "stripe_account_id",
            "stripe_subscription_id",
            "attendance_qr_token",
        ]

    reservation_catalog = serializers.SerializerMethodField()

    def get_reservation_catalog(self, obj):
        from .service_reservation_catalog import club_catalog_payload

        return club_catalog_payload(obj)

    def update(self, instance, validated_data):
        with transaction.atomic():
            instance = super().update(instance, validated_data)
            _sync_reservation_catalog(self, instance, "club")
        return instance

    def validate_default_lesson_instructors(self, members):
        club = self.instance
        if club is None:
            return members
        for member in members:
            if member.club_id != club.id or not member.is_instructor:
                raise serializers.ValidationError(
                    "担当の先生は、このクラブの指導者から選んでください。"
                )
        return members

    def validate_default_background_color(self, value):
        if value in (None, ""):
            return None
        text = str(value).strip()
        if (
            len(text) == 7
            and text.startswith("#")
            and all(char in "0123456789abcdefABCDEF" for char in text[1:])
        ):
            return text.lower()
        raise serializers.ValidationError("背景色は #RRGGBB で指定してください。")

    def validate(self, attrs):
        validate_reservation_cap_attrs(attrs, self.instance)

        from .charge_amounts import invalid_set_price

        for field in (
            "joining_fee",
            "default_instructor_lesson_fee",
        ):
            if field not in attrs or attrs.get(field) is None:
                continue
            message = invalid_set_price(attrs.get(field), allow_free=True)
            if message:
                raise serializers.ValidationError({field: message})

        mode = attrs.get(
            "join_picture_mode",
            getattr(self.instance, "join_picture_mode", "off"),
        ) or "off"
        min_age = attrs.get(
            "join_picture_min_age",
            getattr(self.instance, "join_picture_min_age", None),
        )
        if mode == "age":
            if min_age is None:
                raise serializers.ValidationError({
                    "join_picture_min_age": "年齢を入力してください。"
                })
            if int(min_age) > 120:
                raise serializers.ValidationError({
                    "join_picture_min_age": "年齢は0〜120で入力してください。"
                })

        from .cash_reservations import OPTION_CASH, card_payments_ready

        if self.instance and not card_payments_ready(self.instance):
            for field in (
                "lesson_reservation_payment_options",
                "service_reservation_payment_options",
            ):
                if field in attrs and attrs[field] != OPTION_CASH:
                    attrs[field] = OPTION_CASH

        if "join_terms" in attrs and attrs["join_terms"] is not None:
            terms = str(attrs["join_terms"]).strip()
            if len(terms) > 8000:
                raise serializers.ValidationError({
                    "join_terms": "入会条件は8000文字以内で入力してください。"
                })
            attrs["join_terms"] = terms

        return attrs

    def get_membership_plans(self, club):
        request = self.context.get("request")
    
        visible_plan_ids = get_visible_membership_plan_ids(
            club,
            request,
        )
    
        plans = club.membership_plans.filter(
            id__in=visible_plan_ids,
        )
    
        return MembershipPlanSerializer(
            plans,
            many=True,
            context=self.context,
        ).data    

    def get_ticket_types(self, club):
        return TicketTypeSerializer(
            club.ticket_types.filter(
                active=True,
            ).prefetch_related(
                "eligible_plans",
            ),
            many=True,
            context=self.context,
        ).data
    
    
    def get_ticket_packages(self, club):
        return TicketPackageSerializer(
            club.ticket_packages.filter(
                active=True,
            ).select_related(
                "ticket_type",
            ),
            many=True,
            context=self.context,
        ).data
    

    def get_has_member_subscription(self, club):
        return Subscription.objects.filter(club=club).exists()

    def get_platform_bill(self, club):
        request = self.context.get("request")
        user = getattr(request, "user", None)
        if (
            not user
            or not user.is_authenticated
            or club.owner_id != user.id
        ):
            return None
        from .service_platform_subscription import estimate_platform_bill_for_owner
        return estimate_platform_bill_for_owner(user)

    def get_frozen(self, club):  
        if not club.expiration_date:
            return False
        
        today = timezone.localdate()
        expiration_date = timezone.localtime(club.expiration_date).date()

        days_after_exp = max((today - expiration_date).days, 0)
        
 

        if not club.stripe_subscription_id:
            return days_after_exp >= unsubscribed_open_days(expiration_date)

        return 7 < days_after_exp <= 28

    def get_warning_message(self, club):
        if not club.expiration_date:
            return None

        request = self.context.get("request")
        if not request or not request.user.is_authenticated:
            return None
        today = timezone.localdate()
        expiration_date = timezone.localtime(club.expiration_date).date()

        days_after_exp = max((today - expiration_date).days, 0)

 

        if not club.stripe_subscription_id:
            if request.user != club.owner:
                return None

            open_days = unsubscribed_open_days(expiration_date)
            if days_after_exp >= UNSUBSCRIBED_DELETE_DAYS:
                return None

            if days_after_exp < open_days:
                days_left = open_days - days_after_exp
                return pick(
                    club,
                    (
                        "このクラブはまだサブスクリプションに登録されていません。"
                        f"あと {days_left} 日以内に登録しないとクラブは凍結されます。"
                        "登録がないまま30日が過ぎると、クラブは削除されます。"
                    ),
                    (
                        "This club is not on a subscription yet. "
                        f"Subscribe within {days_left} days or it will be frozen. "
                        "If it is still not subscribed after 30 days, the club is deleted."
                    ),
                )

            days_left = UNSUBSCRIBED_DELETE_DAYS - days_after_exp
            return pick(
                club,
                (
                    "このクラブは現在凍結されています。"
                    "サブスクリプションが未登録のため、編集および表示が制限されています。"
                    f"あと {days_left} 日以内に登録が完了しない場合、"
                    "クラブと所属メンバーのデータは完全に削除されます。"
                ),
                (
                    "This club is frozen. "
                    "It is not subscribed, so editing and public display are limited. "
                    f"If it is still not subscribed within {days_left} days, "
                    "the club and its members are deleted."
                ),
            )

        if days_after_exp > 28:
            return None
     
        if 7 < days_after_exp <= 28:
            if request.user != club.owner:
                return None
            days_left = 28 - days_after_exp
            return pick(
                club,
                (
                    f"このクラブは現在凍結されています。編集はできず、"
                    f"オーナー以外のユーザーには表示されません。"
                    f"あと {days_left} 日以内に支払いが完了しない場合、"
                    f"クラブとその所属メンバーのデータは完全に削除されます。"
                ),
                (
                    "This club is frozen. It can't be edited, and nobody but the owner can see it. "
                    f"If it is not paid within {days_left} days, the club and its members are deleted."
                ),
            )
 
        if 1 <= days_after_exp <= 7:
            if request.user == club.owner:
                days_left = 7 - days_after_exp
                days_left_till_delete = 28 - days_after_exp
                return pick(
                    club,
                    (
                        f"クラブの有効期限が切れています。このまま支払いがない場合、"
                        f"あと {days_left} 日で編集できなくなり、他の人からも見えなくなります。"
                        f"その後 {days_left_till_delete} 日以内に支払いがない場合、クラブと所属メンバーの情報は完全に削除されます。"
                    ),
                    (
                        "This club's subscription has expired. "
                        f"Without a payment, editing stops in {days_left} days and other people will no longer see it. "
                        f"If it is still unpaid {days_left_till_delete} days after that, the club and its members are deleted."
                    ),
                )

        return None

    def get_current_user(self, obj):
        request = self.context.get("request")
        if request and request.user.is_authenticated:
            return {
                "id": request.user.id,
                "username": request.user.username,
                "email": request.user.email,
            }
        return None

    def get_today(self, obj):
        return timezone.localdate().isoformat()

    

    def get_my_join_requests(self, club):
        request = self.context.get("request")

        if not request or not request.user.is_authenticated:
            return []

        qs = club.join_requests.filter(
            Q(user=request.user) | Q(owner=request.user)
        ).order_by("-created_at")

        return MyJoinRequestSerializer(qs, many=True).data

    def get_invoices(self, club):
        request = self.context.get("request")

        if not request or not request.user.is_authenticated:
            return []

        from .manager_permissions import has_permission, manages_own_invoice

        if not has_permission(request.user, club, "member_payments"):
            return []

        qs = Invoice.objects.filter(
            club=club,
            status="open",
            subscription__billing_method__in=[
                "cash",
                "manual",
                "bank_transfer",
            ],
        ).select_related(
            "subscription",
            "payer",
        )
        qs = [
            invoice for invoice in qs
            if not manages_own_invoice(request.user, invoice)
        ]

        return InvoiceSerializer(
            qs,
            many=True,
            context=self.context
        ).data

    def get_join_requests(self, club):
        request = self.context.get("request")

        if not request or not request.user.is_authenticated:
            return []

        if request.user.id != club.owner_id:
            return []

        qs = club.join_requests.order_by("-created_at")

        return JoinRequestSerializer(
            qs,
            many=True,
            context=self.context
        ).data

 

def _sync_reservation_catalog(serializer, instance, kind):
    from .service_reservation_catalog import (
        parse_catalog,
        sync_club_catalog,
        sync_lesson_catalog,
    )

    raw = serializer.initial_data.get("reservation_catalog")
    if raw in (None, ""):
        return
    try:
        payload = parse_catalog(raw)
        if kind == "club":
            sync_club_catalog(instance, payload)
        else:
            sync_lesson_catalog(instance, payload)
    except ValueError as exc:
        raise serializers.ValidationError({"reservation_catalog": str(exc)}) from exc


class TicketTypeSerializer(serializers.ModelSerializer):
    eligible_plans = serializers.PrimaryKeyRelatedField(
        many=True,
        queryset=MembershipPlan.objects.all(),
        required=True,
    )

    class Meta:
        model = TicketType
        fields = [
            "id",
            "club",
            "name",
            "description",
            "eligible_plans",
            "active",
            "created_at",
        ]
        read_only_fields = [
            "id",
            "club",
            "created_at",
        ]

    def validate_name(self, value):
        value = value.strip()

        if not value:
            raise serializers.ValidationError(
                "チケット名を入力してください。"
            )

        return value

    def validate(self, attrs):
        club = (
            self.instance.club
            if self.instance
            else self.context.get("club")
        )

        if not club:
            raise serializers.ValidationError({
                "club_subdomain": "クラブの指定が必要です。"
            })

        eligible_plans = attrs.get(
            "eligible_plans",
            list(self.instance.eligible_plans.all())
            if self.instance
            else []
        )

        if not eligible_plans:
            raise serializers.ValidationError({
                "eligible_plans": (
                    "少なくとも1つの対象プランを選択してください。"
                )
            })

        invalid_plans = [
            plan
            for plan in eligible_plans
            if (
                plan.club_id != club.id
                or plan.is_deleted
                or not plan.active
            )
        ]

        if invalid_plans:
            raise serializers.ValidationError({
                "eligible_plans": (
                    "対象プランには同じクラブの有効なプランのみ "
                    "指定できます。"
                )
            })

        disallowed_plans = [
            plan
            for plan in eligible_plans
            if (
                plan.plan_type in (
                    MembershipPlan.PlanType.TICKET_PLAN,
                    MembershipPlan.PlanType.BUNDLE,
                )
                or plan.bundled_plans.exists()
            )
        ]

        if disallowed_plans:
            raise serializers.ValidationError({
                "eligible_plans": (
                    "対象プランには通常の会員プランのみ指定できます。"
                    "回数券プランとセットプランは選べません。"
                )
            })

        return attrs

class TicketPackageSerializer(serializers.ModelSerializer):
    ticket_type_name = serializers.CharField(
        source="ticket_type.name",
        read_only=True,
    )

    class Meta:
        model = TicketPackage
        fields = [
            "id",
            "club",
            "ticket_type",
            "ticket_type_name",
            "name",
            "description",
            "quantity",
            "price",
            "currency",
            "payment_options",
            "ticket_expiration_mode",
            "ticket_expiration_days",
            "stripe_price_id",
            "active",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "club",
            "stripe_price_id",
            "created_at",
            "updated_at",
        ]

    def validate_name(self, value):
        value = value.strip()

        if not value:
            raise serializers.ValidationError(
                "パッケージ名を入力してください。"
            )

        return value

    def validate_quantity(self, value):
        if value <= 0:
            raise serializers.ValidationError(
                "チケット枚数は1以上にしてください。"
            )

        return value

    def validate_price(self, value):
        from .charge_amounts import invalid_set_price

        message = invalid_set_price(value, allow_free=True)
        if message:
            raise serializers.ValidationError(message)

        return value

    def validate(self, attrs):
        club = (
            self.instance.club
            if self.instance
            else self.context.get("club")
        )

        if not club:
            raise serializers.ValidationError({
                "club_subdomain": "クラブの指定が必要です。"
            })

        ticket_type = attrs.get(
            "ticket_type",
            self.instance.ticket_type
            if self.instance
            else None,
        )

        if not ticket_type:
            raise serializers.ValidationError({
                "ticket_type": "チケットタイプを選択してください。"
            })

        # -----------------------------------------
        # Same club
        # -----------------------------------------

        if ticket_type.club_id != club.id:
            raise serializers.ValidationError({
                "ticket_type": (
                    "チケットタイプは同じクラブに所属している必要があります。"
                )
            })

        # -----------------------------------------
        # Ticket type must be active
        # -----------------------------------------

        if not ticket_type.active:
            raise serializers.ValidationError({
                "ticket_type": (
                    "このチケットタイプは現在無効です。"
                )
            })

        # -----------------------------------------
        # Ticket type cannot be changed on update
        # -----------------------------------------

        if (
            self.instance
            and ticket_type.id != self.instance.ticket_type_id
        ):
            raise serializers.ValidationError({
                "ticket_type": (
                    "チケットパッケージの対象チケットタイプは "
                    "変更できません。"
                )
            })

        # -----------------------------------------
        # Currency
        # -----------------------------------------

        currency = attrs.get(
            "currency",
            self.instance.currency
            if self.instance
            else "jpy",
        )

        price = attrs.get("price", self.instance.price if self.instance else 0)
        payment_options = attrs.get(
            "payment_options",
            self.instance.payment_options if self.instance else "stripe",
        )

        # Checked before saving, so a refused change leaves the pack as it was.
        if price and payment_options == "stripe" and not club.stripe_account_id:
            raise serializers.ValidationError({
                "detail": "このクラブではオンライン決済が設定されていません。"
            })

        if currency.lower() != "jpy":
            raise serializers.ValidationError({
                "currency": "現在はJPYのみ対応しています。"
            })

        expiration_mode = attrs.get(
            "ticket_expiration_mode",
            (
                self.instance.ticket_expiration_mode
                if self.instance
                else MembershipPlan.TicketExpirationMode.ONE_MONTH
            ),
        )

        expiration_days = attrs.get(
            "ticket_expiration_days",
            (
                self.instance.ticket_expiration_days
                if self.instance
                else None
            ),
        )

        if (
            expiration_mode
            == MembershipPlan.TicketExpirationMode.DAYS_AFTER_GRANT
        ):
            if not expiration_days or expiration_days <= 0:
                raise serializers.ValidationError({
                    "ticket_expiration_days": (
                        "チケットの有効期限日数は1以上にしてください。"
                    )
                })
        else:
            attrs["ticket_expiration_days"] = None

        return attrs

class ReservationSerializer(serializers.ModelSerializer):
    lesson_title = serializers.CharField(
        source="lesson.title",
        read_only=True,
    )

    lesson_weekday = serializers.IntegerField(
        source="lesson.weekday",
        read_only=True,
    )

    lesson_start_time = serializers.TimeField(
        source="lesson.start_time",
        read_only=True,
    )

    lesson_end_time = serializers.TimeField(
        source="lesson.end_time",
        read_only=True,
    )

    instructor = serializers.SerializerMethodField()
    age = serializers.SerializerMethodField()
    gender = serializers.SerializerMethodField()
    cancel_url = serializers.SerializerMethodField()
    restore_url = serializers.SerializerMethodField()
    can_refund = serializers.SerializerMethodField()
    cash_status = serializers.SerializerMethodField()
    can_mark_paid = serializers.SerializerMethodField()
    can_unmark_paid = serializers.SerializerMethodField()
    can_mark_no_show = serializers.SerializerMethodField()
    can_clear_no_show = serializers.SerializerMethodField()
    can_cancel_cash = serializers.SerializerMethodField()
    household_paid_blocked = serializers.SerializerMethodField()
    paid_month_early = serializers.SerializerMethodField()

    class Meta:
        model = Reservation
        fields = [
            "id",

            # Lesson information
            "lesson",
            "lesson_title",
            "lesson_weekday",
            "lesson_start_time",
            "lesson_end_time",
            "instructor",

            # Ownership
            "club",
            "member",
            "user",

            # Reservation
            "reservation_type",
            "status",
            "canceled",
            "reservation_date",

            # Customer information
            "full_name",
            "email",
            "phone_number",
            "age",
            "gender",

            # Payment
            "amount",
            "price_name",
            "currency",
            "paid_at",
            "payment_method",
            "refunded_at",
            "no_show",
            "cash_status",
            "can_mark_paid",
            "can_unmark_paid",
            "can_mark_no_show",
            "can_clear_no_show",
            "can_cancel_cash",
            "household_paid_blocked",
            "paid_month_early",

            # Metadata
            "created_at",
            "cancel_url",
            "restore_url",
            "can_refund",
        ]

        read_only_fields = fields

    def _is_own_reservation(self, obj):
        request = self.context.get("request")
        user = getattr(request, "user", None)
        if user is None or not user.is_authenticated:
            return False

        owned_ids = getattr(self, "_owned_member_ids", None)
        if owned_ids is None:
            owned_ids = list(
                obj.club.members
                .filter(owner=user)
                .values_list("id", flat=True)
            )
            self._owned_member_ids = owned_ids

        if owned_ids:
            return obj.member_id in owned_ids

        email = (user.email or "").strip().lower()
        return bool(email) and (obj.email or "").strip().lower() == email

    def get_age(self, obj):
        from .reservation_person import reservation_age_and_gender

        age, _gender = reservation_age_and_gender(obj)
        return age

    def get_gender(self, obj):
        from .reservation_person import reservation_age_and_gender

        _age, gender = reservation_age_and_gender(obj)
        return gender

    def get_cancel_url(self, obj):
        if obj.canceled:
            return None

        from .reservation_cancel import cancel_url, owner_may_cancel_free

        request = self.context.get("request")
        user = getattr(request, "user", None)
        if not self._is_own_reservation(obj) and not owner_may_cancel_free(obj, user):
            return None

        return cancel_url(obj.club, "lesson", obj.id)

    def get_restore_url(self, obj):
        if not obj.canceled:
            return None

        from .reservation_cancel import (
            owner_may_restore_free,
            participant_may_restore,
            restore_url,
        )

        request = self.context.get("request")
        user = getattr(request, "user", None)
        if owner_may_restore_free(obj, user):
            return restore_url(obj.club, "lesson", obj.id)
        if self._is_own_reservation(obj) and participant_may_restore(obj):
            return restore_url(obj.club, "lesson", obj.id)
        return None

    def get_can_refund(self, obj):
        from .service_reservation_refund import reservation_is_refundable

        request = self.context.get("request")
        user = getattr(request, "user", None)
        return reservation_is_refundable(obj, user)

    def _cash_flags(self, obj):
        flags = getattr(self, "_cash_flags_cache", None)
        if flags is None:
            flags = {}
            self._cash_flags_cache = flags
        cached = flags.get(obj.id)
        if cached is not None:
            return cached
        from .cash_reservations import owner_cash_flags

        request = self.context.get("request")
        user = getattr(request, "user", None)
        cached = owner_cash_flags(obj, user)
        flags[obj.id] = cached
        return cached

    def get_cash_status(self, obj):
        from .cash_reservations import cash_state

        return cash_state(obj)

    def get_can_mark_paid(self, obj):
        return self._cash_flags(obj)["can_mark_paid"]

    def get_can_unmark_paid(self, obj):
        return self._cash_flags(obj)["can_unmark_paid"]

    def get_can_mark_no_show(self, obj):
        return self._cash_flags(obj)["can_mark_no_show"]

    def get_can_clear_no_show(self, obj):
        return self._cash_flags(obj)["can_clear_no_show"]

    def get_can_cancel_cash(self, obj):
        return self._cash_flags(obj)["can_cancel"]

    def get_household_paid_blocked(self, obj):
        return bool(self._cash_flags(obj).get("household_paid_blocked"))

    def get_paid_month_early(self, obj):
        return bool(self._cash_flags(obj).get("paid_month_early"))

    def get_instructor(self, obj):
        instructor = obj.lesson.instructor

        if not instructor:
            return None

        return {
            "id": instructor.id,
            "full_name": instructor.full_name,
        }


class ExpenseReceiptSerializer(serializers.ModelSerializer):
    image_url = serializers.SerializerMethodField()

    class Meta:
        from .models import ExpenseReceipt

        model = ExpenseReceipt
        fields = [
            "id",
            "title",
            "amount",
            "entry_kind",
            "description",
            "purchased_on",
            "image_url",
            "created_at",
        ]

    def get_image_url(self, obj):
        if not obj.image:
            return None
        try:
            return obj.image.url
        except Exception:
            return None


