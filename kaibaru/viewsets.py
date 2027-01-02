from django.utils import timezone
from rest_framework import viewsets, serializers, status
from rest_framework.decorators import action
from rest_framework.viewsets import ViewSet
from rest_framework.response import Response
from .service_ticket_purchase import mark_cash_purchase, unpaid_cash_purchase_rows
from .models import TicketGrant, TicketPurchase, TicketType, TicketPackage, Reservation, Event, EventReservation, MemberRecord, Invoice, MemberPricingAdjustment, Discount, DiscountCondition, SubscriptionItem, Member, Club, ClubNews, ClubNewsCategory, ClubVideo, Lesson, LessonDateCancel, LessonDateStaff, LessonDateStaffMember, Participation, SlateImage, JoinRequest, MembershipPlan, Subscription, ExpenseReceipt, LevelSystem
from .manager_permissions import clubs_with_permission, has_permission
from accounts.models import CustomUser
from django.contrib.auth import login
import re
import unicodedata
import json
import logging
from django.db import IntegrityError
from django.db.models import Q, F
from datetime import date
from django.db.models import IntegerField, Sum, Value
from .service_legacy_subscription import (
    STRIPE_PRESELECTED_PLANS_MESSAGE,
    LegacySubscriptionError,
    LegacySubscriptionService,
)
from .club_access import MEMBERS_REQUIRE_SUBSCRIPTION, club_has_platform_subscription
from .club_media import (
    NEWS_CATEGORY_LIMIT,
    NEWS_CATEGORY_NAME_MAX,
    NEWS_KEEP,
    catalog_picture_block_message,
    media_image_limit,
    slate_image_limit_message,
    VIDEO_CACHE_CONTROL,
    VIDEO_MAX_BYTES,
    VIDEO_SECTION_MESSAGE,
    VIDEO_SIZE_MESSAGE,
    VIDEO_TYPE_MESSAGE,
    VIDEO_UPLOAD_FAILED_MESSAGE,
    VIDEO_UPLOAD_MAX_AGE,
    VIDEO_UPLOAD_SALT,
    scrub_stored_file,
    sync_video_url,
    video_content_type,
)
from django.core import signing
from django.core.files.storage import default_storage
from .models import club_video_upload_to
from .service_platform_subscription import (
    member_deletion_block_reason,
    platform_billing_change_block_reason,
)


from collections import defaultdict

import stripe
from django.conf import settings
from django.db.models import Prefetch
from django.db.models.functions import Coalesce
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from .user_errors import format_validation_error
from .layout_templates import (
    HERO_SLIDESHOW,
    apply_hero,
    clean_sticky_nav,
    is_hero_choice,
    english_template_path,
    is_template_key,
    load_page_content,
    carry_schedule_sections,
    is_schedule_shape,
    merge_carried_sections,
    page_content_for_club,
    scrub_sticky_nav,
    section_ids_of_type,
)
stripe.api_key = settings.STRIPE_SECRET_KEY

from .tasks import delete_membership_plan_task

from .discounts import calculate_discounted_amount
import uuid

from .pricing import (
    calculate_joining_fee,
    calculate_subscription_pricing,
    get_effective_subscription_price,
)

from .serializers import TicketTypeSerializer, TicketPackageSerializer, ReservationSerializer, PaymentHistoryInvoiceSerializer, MemberPricingAdjustmentSerializer, DiscountConditionSerializer, DiscountSerializer, MembershipPlanSerializer, MemberSerializer, MemberRecordSerializer, ClubSerializer, ClubNewsSerializer, LessonSerializer, ParticipationSerializer, SlateImageSerializer, JoinRequestSerializer, LevelSystemSerializer
from .level_progress import copy_join_request_levels, member_levels_data, record_level_progress
from .service_event import (
    cancel_section_event,
    dismiss_open_event_reservation,
    finish_section_event,
    save_section_event,
    set_event_archive_visibility,
    set_event_reservations_paused,
    update_event_cancellation,
)
from django.conf import settings
from datetime import timedelta
import hashlib

from django.db import transaction

from .utils import sync_member_quantity
from .rules_plans import (
    release_deleted_plan_name,
    unlink_membership_plan,
    would_break_any_bundle,
)

from .rules_subscriptions import validate_plan_set

from django.core.files.base import ContentFile
import os
from django.utils.timezone import now
class PreviewMember:

    def __init__(
        self,
        gender=None,
        age=None,
        family_count=None,
    ):
        self.id = -1
        self.is_preview = True
        self.gender = gender
        self.owner_id = None
        self.owner = None
        self.has_been_charged_joining_fee = False
        self.has_paid_joining_fee = False

        if age not in [None, ""]:
            today = date.today()
            self.birth_date = date(
                today.year - int(age),
                today.month,
                today.day
            )
        else:
            self.birth_date = None

        if family_count not in [None, ""]:
            self.family_count = int(family_count)
        else:
            self.family_count = 0


def build_member_adjustment_map(members):
    qs = MemberPricingAdjustment.objects.filter(
        member_id__in=[m.id for m in members],
    ).prefetch_related("plans")

    result = defaultdict(list)

    for adj in qs:
        adj.plan_ids = {p.id for p in adj.plans.all()}  # 👈 add this
        result[adj.member_id].append(adj)

    return result

def build_pricing_map(club, request_user=None, preview_member=None):
    from .billing import compute_access_period_preview
    from collections import defaultdict
    from django.db.models import Q

    from .models import Subscription, SubscriptionItem, Member
    from .pricing import (
        calculate_ticket_proration,
        calculate_regular_proration,
        calculate_monthly_proration,
        calculate_ticket_expiration,
    )
    from .discounts import (
        build_discount_context,
        build_member_discount_map,
        build_discount_plan_ids_map,
        apply_discounts,
        get_applicable_discounts,
    )

    today = timezone.localdate()

    # -------------------------
    # ROLE LOGIC
    # -------------------------
    user_member = Member.objects.filter(club=club, user=request_user).first()
    can_view_all = has_permission(request_user, club, "members")
    is_authenticated = (
        request_user.is_authenticated
        if request_user
        else False
    )

    # -------------------------
    # SHARED DATA FETCHING
    # -------------------------
    if preview_member:
        members = [preview_member]
    else:
        members = list(
            club.members.all().select_related("owner", "club")
        )

    member_adjustments = build_member_adjustment_map(members)

    subs_by_owner = {
        sub.owner_id: sub
        for sub in Subscription.objects.filter(
            club=club,
            status__in=["active", "trialing", "pending"],
        )
    }

    all_items = list(
        SubscriptionItem.objects.filter(
            subscription__club=club,
            subscription__status__in=["active", "trialing", "pending"],
        )
        .select_related("member", "plan", "subscription")
        .filter(
            Q(deleted_at__isnull=True) |
            Q(deleted_at__isnull=False, access_until__gt=timezone.now())
        )
    )

    items_by_member = defaultdict(list)
    for item in all_items:
        items_by_member[item.member_id].append(item)

    ticket_grants = list(
        TicketGrant.objects
        .filter(
            member_id__in=[
                m.id
                for m in members
                if not getattr(m, "is_preview", False)
            ],
        )
        .select_related("ticket_type")
        .filter(
            Q(expires_at__isnull=True)
            | Q(expires_at__gte=timezone.now())
        )
        .order_by("expires_at", "id")
    )
    
    ticket_grants_by_member = defaultdict(list)
    
    for grant in ticket_grants:
        ticket_grants_by_member[grant.member_id].append(grant)
    
    
    
    plans = list(
        club.membership_plans
        .filter(active=True)
        .select_related("ticket_type")
    )

    # -------------------------
    # DISCOUNTS (RAW)
    # -------------------------
    subscription_discounts = get_applicable_discounts(
        club, "subscription"
    ).prefetch_related("plans")

    joining_fee_discounts = get_applicable_discounts(
        club, "joining_fee"
    ).prefetch_related("plans")

    # -------------------------
    # CONTEXT PRECOMPUTE
    # -------------------------
    context = build_discount_context(members)

    member_ages = context["member_ages"]
    family_counts = context["family_counts"]

    # -------------------------
    # DISCOUNT MAPS (MEMBER → DISCOUNTS)
    # -------------------------
    member_subscription_discounts = build_member_discount_map(
        members,
        subscription_discounts,
        member_ages=member_ages,
        family_counts=family_counts,
    )

    member_joining_discounts = build_member_discount_map(
        members,
        joining_fee_discounts,
        member_ages=member_ages,
        family_counts=family_counts,
    )

    # -------------------------
    # PLAN FILTER MAPS
    # -------------------------
    subscription_discount_plan_ids = build_discount_plan_ids_map(
        subscription_discounts
    )

    joining_discount_plan_ids = build_discount_plan_ids_map(
        joining_fee_discounts
    )

    # -------------------------
    # PRICING MAP BUILD
    # -------------------------
    pricing_map = {}

    for member in members:
        if not getattr(member, "is_preview", False):
            if is_authenticated and not can_view_all and member.owner_id != request_user.id:
                continue

        member_data = {}

        sub = subs_by_owner.get(member.owner_id)
        if sub:
            anchor_day = sub.billing_anchor_day
            mode = sub.billing_mode
        else:
            anchor_day = club.stripe_anchor_date
            mode = club.subscription_mode

        access_period = None

        if sub:
            access_until = sub.access_until
            current_period_end = sub.current_period_end

            access_period = {
                "access_start": today,
                "access_until": access_until,
                "current_period_end": current_period_end,
                "days": (access_until.date() - today).days + 1 if access_until else 0,
                "source": "live",
            }
        else:
            access_period = compute_access_period_preview(today, mode, anchor_day)
            access_period["source"] = "preview"
        
        member_data["access_preview"] = {
            "start": access_period["access_start"].isoformat(),
            "end": access_period["access_until"].isoformat() if access_period["access_until"] else None,
            "current_period_end": access_period["current_period_end"].isoformat() if access_period["current_period_end"] else None,
            "days": access_period["days"],

            "billing_mode": mode,
            "billing_anchor_day": anchor_day,
            "source": access_period.get("source"),
        }

        # =========================================================
        # SELF VIEW
        # =========================================================
        if preview_member or (is_authenticated and member.owner_id == request_user.id):

            # -------------------------
            # Joining fee
            # -------------------------
            if club.joining_fee > 0 and not member.has_been_charged_joining_fee:
                member_data["joining_fee"] = apply_discounts(
                    member=member,
                    member_adjustments=member_adjustments,
                    member_id=member.id,
                    base_amount=club.joining_fee,
                    discount_type="joining_fee",
                    member_subscription_discounts=member_subscription_discounts,
                    member_joining_discounts=member_joining_discounts,
                    subscription_discount_plan_ids=subscription_discount_plan_ids,
                    joining_discount_plan_ids=joining_discount_plan_ids,
                )

            # -------------------------
            # Existing items
            # -------------------------
            subscription_items = []
            for item in items_by_member.get(member.id, []):
                plan = item.plan
                if not plan:
                    continue

                ticket_data = None

                if plan.plan_type == "ticket_plan":

                    grants = [
                        grant
                        for grant in ticket_grants_by_member.get(member.id, [])
                        if grant.ticket_type_id == plan.ticket_type_id
                    ]
                
                    ticket_data = {
                        "ticket_type_id": plan.ticket_type_id,
                        "ticket_type_name": (
                            plan.ticket_type.name
                            if plan.ticket_type
                            else None
                        ),
                        "monthly_quantity": plan.ticket_quantity,
                        "expiration_mode": plan.ticket_expiration_mode,
                        "expiration_days": plan.ticket_expiration_days,
                        "grants": [
                            {
                                "id": grant.id,
                                "quantity": grant.quantity,
                                "granted_at": grant.granted_at.isoformat(),
                                "expires_at": (
                                    grant.expires_at.isoformat()
                                    if grant.expires_at
                                    else None
                                ),
                            }
                            for grant in grants
                        ],
                    }
                
                base = get_effective_subscription_price(item)

                pricing_result = apply_discounts(
                    member=member,
                    member_adjustments=member_adjustments,
                    member_id=member.id,
                    base_amount=base,
                    discount_type="subscription",
                    plan=plan,
                    member_subscription_discounts=member_subscription_discounts,
                    member_joining_discounts=member_joining_discounts,
                    subscription_discount_plan_ids=subscription_discount_plan_ids,
                    joining_discount_plan_ids=joining_discount_plan_ids,
                )

                subscription_items.append({
                    "item_id": item.id,
                    "plan_id": plan.id,
                    "plan_name": plan.visible_name(),
                    "deleted_at": item.deleted_at.isoformat() if item.deleted_at else None,
                    "access_until": item.access_until.isoformat() if item.access_until else None,
                    **pricing_result,
                    "ticket": ticket_data,
                })

            member_data["subscription_items"] = subscription_items

            # -------------------------
            # PLAN ALTERNATIVES
            # -------------------------
            plan_alternatives = {}

            for plan in plans:
                full_pricing = apply_discounts(
                    member=member,
                    member_adjustments=member_adjustments,
                    member_id=member.id,
                    base_amount=plan.price,
                    discount_type="subscription",
                    plan=plan,
                    member_subscription_discounts=member_subscription_discounts,
                    member_joining_discounts=member_joining_discounts,
                    subscription_discount_plan_ids=subscription_discount_plan_ids,
                    joining_discount_plan_ids=joining_discount_plan_ids,
                )

                # proration

                ticket_proration = None

                if plan.plan_type == "ticket_plan":

                    ticket_proration = calculate_ticket_proration(
                        today=today,
                        anchor_day=anchor_day,
                        plan_price=plan.price,
                        ticket_quantity=plan.ticket_quantity,
                        mode=mode,
                    )
                
                    proration = ticket_proration["calendar_proration"]
                
                    # IMPORTANT:
                    # Discount proration follows the rounded ticket quantity.
                    ratio = ticket_proration["ticket_ratio"]
                
                    prorated_pricing = apply_discounts(
                        member=member,
                        member_adjustments=member_adjustments,
                        member_id=member.id,
                        base_amount=ticket_proration["base_amount"],
                        discount_type="subscription",
                        plan=plan,
                        proration_ratio=ratio,
                        member_subscription_discounts=member_subscription_discounts,
                        member_joining_discounts=member_joining_discounts,
                        subscription_discount_plan_ids=subscription_discount_plan_ids,
                        joining_discount_plan_ids=joining_discount_plan_ids,
                    )
                
                else:

                    if mode == "regular":
                        proration = calculate_regular_proration(
                            today, anchor_day, plan.price
                        )
                        ratio = (
                            proration["remaining_days"]
                            / proration["billing_period_days"]
                        )
                    else:
                        proration = calculate_monthly_proration(
                            today, plan.price
                        )
                        ratio = (
                            proration["remaining_days"]
                            / proration["days_in_month"]
                        )
    
                    prorated_pricing = apply_discounts(
                        member=member,
                        member_adjustments=member_adjustments,
                        member_id=member.id,
                        base_amount=proration["prorated_amount"],
                        discount_type="subscription",
                        plan=plan,
                        proration_ratio=ratio,
                        member_subscription_discounts=member_subscription_discounts,
                        member_joining_discounts=member_joining_discounts,
                        subscription_discount_plan_ids=subscription_discount_plan_ids,
                        joining_discount_plan_ids=joining_discount_plan_ids,
                    )

                is_monthly_past_anchor = (
                    plan.plan_type != "ticket_plan"
                    and mode == "monthly"
                    and anchor_day
                    and today.day > anchor_day
                )

                if is_monthly_past_anchor:
                    today_charge = {
                        "base": prorated_pricing["base"] + full_pricing["base"],
                        "final": prorated_pricing["final"] + full_pricing["final"],
                        "savings": prorated_pricing["savings"] + full_pricing["savings"],
                    }
                    rounding_message = (
                        prorated_pricing.get("1-49_message")
                        or full_pricing.get("1-49_message")
                    )
                    if rounding_message:
                        today_charge["1-49_message"] = rounding_message
                else:
                    today_charge = prorated_pricing

                ticket_preview = None

                if plan.plan_type == "ticket_plan":

                    initial_expires_at = calculate_ticket_expiration(
                        plan=plan,
                        granted_at=timezone.now(),
                    )

                    ticket_preview = {
                        "ticket_type_id": plan.ticket_type_id,
                        "ticket_type_name": (
                            plan.ticket_type.name
                            if plan.ticket_type
                            else None
                        ),
                
                        # Normal recurring entitlement.
                        "monthly_quantity": plan.ticket_quantity,
                
                        # Initial signup entitlement after calendar
                        # proration + rounding.
                        "initial_quantity": ticket_proration[
                            "ticket_quantity"
                        ],
                
                        "raw_initial_quantity": ticket_proration[
                            "raw_ticket_quantity"
                        ],
                
                        "calendar_ratio": ticket_proration[
                            "calendar_ratio"
                        ],
                
                        # This is the ratio used for money/discounts.
                        "ticket_ratio": ticket_proration[
                            "ticket_ratio"
                        ],
                
                        "expiration_mode": (
                            plan.ticket_expiration_mode
                        ),
                
                        "expiration_days": (
                            plan.ticket_expiration_days
                        ),
                
                        # For the first grant, which happens today.
                        "initial_grant_date": today.isoformat(),
                
                        "initial_grant_expires_at": (
                            initial_expires_at.isoformat()
                            if initial_expires_at
                            else None
                        ),
                    }

                plan_alternatives[plan.id] = {
                    "plan_name": plan.visible_name(),
                    "monthly": full_pricing,
                    "prorated": {
                        **prorated_pricing,
                        "proration": proration,
                        "ratio": ratio,
                    },
                    "today_charge": today_charge,
                    "plan_type": plan.plan_type,
                    "ticket": ticket_preview,
                }

            member_data["plan_alternatives"] = plan_alternatives

        # =========================================================
        # STAFF VIEW
        # =========================================================
        elif can_view_all:
            staff_items = []

            for item in items_by_member.get(member.id, []):
                plan = item.plan
                if not plan:
                    continue

                ticket_data = None

                if plan.plan_type == "ticket_plan":

                    grants = [
                        grant
                        for grant in ticket_grants_by_member.get(member.id, [])
                        if grant.ticket_type_id == plan.ticket_type_id
                    ]
                
                    ticket_data = {
                        "ticket_type_id": plan.ticket_type_id,
                        "ticket_type_name": (
                            plan.ticket_type.name
                            if plan.ticket_type
                            else None
                        ),
                        "monthly_quantity": plan.ticket_quantity,
                        "expiration_mode": plan.ticket_expiration_mode,
                        "expiration_days": plan.ticket_expiration_days,
                        "grants": [
                            {
                                "id": grant.id,
                                "quantity": grant.quantity,
                                "granted_at": grant.granted_at.isoformat(),
                                "expires_at": (
                                    grant.expires_at.isoformat()
                                    if grant.expires_at
                                    else None
                                ),
                            }
                            for grant in grants
                        ],
                    }

                base = get_effective_subscription_price(item)

                pricing_result = apply_discounts(
                    member=member,
                    member_adjustments=member_adjustments,
                    member_id=member.id,
                    base_amount=base,
                    discount_type="subscription",
                    plan=plan,
                    member_subscription_discounts=member_subscription_discounts,
                    member_joining_discounts=member_joining_discounts,
                    subscription_discount_plan_ids=subscription_discount_plan_ids,
                    joining_discount_plan_ids=joining_discount_plan_ids,
                )

                staff_items.append({
                    "item_id": item.id,
                    "plan_id": plan.id,
                    "plan_name": plan.visible_name(),
                    "deleted_at": item.deleted_at.isoformat() if item.deleted_at else None,
                    "access_until": item.access_until.isoformat() if item.access_until else None,
                    **pricing_result,
                    "ticket": ticket_data,
                })

            member_data["subscription_items"] = staff_items

        # =========================================================
        # PUBLIC VIEW
        # =========================================================
        else:
            member_data = {
                "has_subscription": member.id in items_by_member
            }

        pricing_map[member.id] = member_data

    return pricing_map


VALID_SUBDOMAIN_RE = re.compile(r'^[a-z0-9-]+$', re.IGNORECASE)



def hash_uploaded_file(uploaded_file, chunk_size=8192):
    hasher = hashlib.sha256()
    for chunk in uploaded_file.chunks(chunk_size):
        hasher.update(chunk)

    uploaded_file.seek(0)  

    return hasher.hexdigest()

def slugify(value):
    if not value:
        return ""

    value = str(value).strip()

    value = unicodedata.normalize("NFKC", value)

    value = re.sub(r"[^\w\s\-ぁ-んァ-ン一-龯]", "", value)

    value = re.sub(r"[\s\-]+", "-", value)

    return value.strip("-").lower()


def _inquiry_text(value, limit):
    text = unicodedata.normalize("NFKC", str(value or "")).strip()
    if not text or len(text) > limit:
        return ""
    return text


def _inquiry_allowed(request, club_id):
    forwarded = request.META.get("HTTP_X_FORWARDED_FOR") or ""
    ip = forwarded.split(",")[0].strip() or request.META.get("REMOTE_ADDR") or "unknown"
    key = f"inquiry:{club_id}:{ip}"
    try:
        if cache.add(key, 1, timeout=3600):
            return True
        return cache.incr(key) <= 8
    except Exception:
        logging.getLogger(__name__).warning(
            "Inquiry rate limit unavailable for club %s", club_id
        )
        return True


class InvoiceViewSet(viewsets.ReadOnlyModelViewSet):
    serializer_class = PaymentHistoryInvoiceSerializer

    def get_queryset(self):
        user = self.request.user

        if not user.is_authenticated:
            return Invoice.objects.none()

        club_id = self.request.query_params.get("club")
        member_id = self.request.query_params.get("member")

        if not club_id or not member_id:
            return Invoice.objects.none()

        # Only the club owner can view payment history.
        club = Club.objects.filter(
            id=club_id,
            owner=user,
            is_deleted=False,
        ).first()

        if not club:
            return Invoice.objects.none()

        # Make sure the requested member belongs to this club.
        member = Member.objects.filter(
            id=member_id,
            club=club,
        ).first()

        if not member:
            return Invoice.objects.none()

        # The member's subscription is the billing/family account.
        subscription = Subscription.objects.filter(
            owner=member.owner,
            club=club,
        ).order_by("-id").first()

        if not subscription:
            return Invoice.objects.none()

        return (
            Invoice.objects
            .filter(
                club=club,
                subscription=subscription,
                status="paid",
            )
            .select_related(
                "subscription",
                "payer",
            )
            .prefetch_related(
                "items",
            )
            .order_by("-issued_at", "-id")
        )

class MemberPricingAdjustmentViewSet(viewsets.ModelViewSet):
    queryset = MemberPricingAdjustment.objects.all()
    serializer_class = MemberPricingAdjustmentSerializer

    def get_queryset(self):
        qs = (
            MemberPricingAdjustment.objects.all()
            .select_related("member", "club")
            .order_by("-created_at")
        )

        club_id = self.request.query_params.get("club")
        member_id = self.request.query_params.get("member")

        if club_id:
            qs = qs.filter(club_id=club_id)

        if member_id:
            qs = qs.filter(member_id=member_id)

        return qs

    # -------------------------
    # CREATE
    # -------------------------
    def perform_create(self, serializer):
        club_id = self.request.data.get("club")
        member_id = self.request.data.get("member")

        if not club_id:
            raise serializers.ValidationError({"club": "club is required"})
        if not member_id:
            raise serializers.ValidationError({"member": "member is required"})

        club = Club.objects.filter(id=club_id, is_deleted=False).first()
        if not club:
            raise serializers.ValidationError({"club": "クラブが見つかりません。"})

        # permission check (same pattern as your other viewsets)
        if not has_permission(self.request.user, club, "plans"):
            raise serializers.ValidationError({"detail": "この操作を行う権限がありません。"})

        member = Member.objects.filter(id=member_id, club=club).first()
        if not member:
            raise serializers.ValidationError({"member": "Member not found"})

        serializer.save(club=club, member=member)

    # -------------------------
    # UPDATE
    # -------------------------
    def perform_update(self, serializer):
        obj = self.get_object()

        if not has_permission(self.request.user, obj.club, "plans"):
            raise serializers.ValidationError({"detail": "この操作を行う権限がありません。"})

        # optional safety: prevent cross-club reassignment
        serializer.save(club=obj.club)

    # -------------------------
    # DELETE
    # -------------------------
    def perform_destroy(self, instance):
        if not has_permission(self.request.user, instance.club, "plans"):
            raise serializers.ValidationError({"detail": "この操作を行う権限がありません。"})

        instance.delete()


class DiscountViewSet(viewsets.ModelViewSet):
    serializer_class = DiscountSerializer
    queryset = Discount.objects.all()

    def get_queryset(self):
        queryset = Discount.objects.all().prefetch_related("conditions", "plans")

        club_id = self.request.query_params.get("club")
        if club_id:
            queryset = queryset.filter(club_id=club_id)
    
        return queryset

    def perform_create(self, serializer):
        club_id = self.request.data.get("club")

        club = Club.objects.filter(id=club_id).first()

        if not club:
            raise serializers.ValidationError({"club": "クラブが見つかりません。"})

        if not has_permission(self.request.user, club, "plans"):
            raise serializers.ValidationError({"detail": "この操作を行う権限がありません。"})

        serializer.save(club=club)

    def perform_update(self, serializer):
        discount = self.get_object()

        if not has_permission(self.request.user, discount.club, "plans"):
            raise serializers.ValidationError({"detail": "この操作を行う権限がありません。"})

        serializer.save()

    def perform_destroy(self, instance):
        if not has_permission(self.request.user, instance.club, "plans"):
            raise serializers.ValidationError({"detail": "この操作を行う権限がありません。"})

        instance.delete()




class MembershipPlanViewSet(viewsets.ModelViewSet):
    queryset = MembershipPlan.objects.all()
    serializer_class = MembershipPlanSerializer

    def get_serializer_context(self):
        context = super().get_serializer_context()

        subdomain = self.request.data.get("club_subdomain")
        club = Club.objects.filter(
            subdomain=subdomain,
            is_deleted=False
        ).first()

        context["club"] = club
        return context

    def destroy(self, request, *args, **kwargs):
        instance = self.get_object()
        result = self.perform_destroy(instance)

        if result and result.get("scheduled"):
            return Response(
                {
                    "detail": (
                        "プランの削除を予約しました。既存の契約者の"
                        "解約処理が完了すると自動的に削除されます。"
                    ),
                    "scheduled_for_deletion": True,
                },
                status=status.HTTP_202_ACCEPTED,
            )

        return Response(status=status.HTTP_204_NO_CONTENT)

    def perform_destroy(self, instance):
        if not has_permission(self.request.user, instance.club, "plans"):
            raise serializers.ValidationError(
                {"detail": "許可なし"}
            )

        if would_break_any_bundle(instance):
            raise serializers.ValidationError(
                "このプランを削除するとセットプランの内訳が2つ未満になるため、削除できません。先にセットプランを変更してください。"
            )

        # ---------------------------------------------------------
        # Already deleted / already scheduled → nothing to do.
        # ---------------------------------------------------------
        if instance.is_deleted or instance.scheduled_for_deletion:
            raise serializers.ValidationError(
                {
                    "detail": (
                        "このプランはすでに削除済み、または削除予約済みです。"
                    )
                }
            )

        # ---------------------------------------------------------
        # STEP 1: Check ANY subscription history
        # ---------------------------------------------------------
        has_history = SubscriptionItem.objects.filter(
            plan=instance
        ).exists()

        has_active_items = SubscriptionItem.objects.filter(
            plan=instance,
            deleted_at__isnull=True
        ).exists()

        # ---------------------------------------------------------
        # CASE 1: ACTIVE ITEMS EXIST → schedule background cancellation.
        #
        # We do NOT cancel potentially hundreds of Stripe subscription
        # items synchronously inside the HTTP request. Instead we mark
        # the plan as scheduled for deletion (blocking any new
        # activation immediately) and hand the actual cancellation
        # work off to delete_membership_plan_task, which is safe to
        # retry and is also backed by reconcile_scheduled_plan_deletions.
        # ---------------------------------------------------------
        if has_active_items:

            instance.scheduled_for_deletion = True
            instance.save(
                update_fields=[
                    "scheduled_for_deletion",
                ]
            )

            transaction.on_commit(
                lambda: delete_membership_plan_task.delay(instance.id)
            )

            return {"scheduled": True}

        # ---------------------------------------------------------
        # STEP 3: HAS HISTORY, NO ACTIVE ITEMS → SOFT DELETE ONLY
        # ---------------------------------------------------------
        if has_history:

            with transaction.atomic():
                unlink_membership_plan(instance)
                release_deleted_plan_name(instance)
                instance.is_deleted = True
                instance.deleted_at = timezone.now()
                instance.save(
                    update_fields=[
                        "name",
                        "name_before_deleted",
                        "is_deleted",
                        "deleted_at",
                    ]
                )

            return None

        # ---------------------------------------------------------
        # STEP 4: NEVER USED → SAFE HARD DELETE
        # ---------------------------------------------------------
        with transaction.atomic():
            unlink_membership_plan(instance)
            instance.bundled_plans.clear()
            instance.delete()

        return None

    def perform_create(self, serializer):
        subdomain = self.request.data.get(
            "club_subdomain"
        )

        if not subdomain:
            raise serializers.ValidationError({
                "club_subdomain": (
                    "この項目は必須です。"
                )
            })

        club = Club.objects.filter(
            subdomain=subdomain,
            is_deleted=False
        ).first()

        if not club:
            raise serializers.ValidationError({
                "club_subdomain": "クラブが見つかりません。"
            })

        if not has_permission(self.request.user, club, "plans"):
            raise serializers.ValidationError({
                "detail": "許可なし"
            })

        name = serializer.validated_data.get(
            "name"
        )

        price = serializer.validated_data.get(
            "price"
        )

        if not name:
            raise serializers.ValidationError({
                "name": "プラン名を入力してください。"
            })

        from .charge_amounts import invalid_set_price

        price_message = invalid_set_price(price, allow_free=False)
        if price is None or price_message:
            raise serializers.ValidationError({
                "price": price_message or "料金は50円以上にしてください。"
            })

        # ---------------------------------------------------------
        # Determine final plan type.
        #
        # 2+ bundled plans always means BUNDLE.
        # ---------------------------------------------------------

        bundled_plans = serializer.validated_data.get(
            "bundled_plans",
            []
        )

        plan_type = serializer.validated_data.get(
            "plan_type",
            MembershipPlan.PlanType.NORMAL
        )

        if len(bundled_plans) >= 2:
            plan_type = MembershipPlan.PlanType.BUNDLE

        # ---------------------------------------------------------
        # Ticket-plan validation
        # ---------------------------------------------------------

        if (
            plan_type
            == MembershipPlan.PlanType.TICKET_PLAN
        ):

            ticket_type = serializer.validated_data.get(
                "ticket_type"
            )

            ticket_quantity = serializer.validated_data.get(
                "ticket_quantity"
            )

            expiration_mode = serializer.validated_data.get(
                "ticket_expiration_mode",
                MembershipPlan.TicketExpirationMode.ONE_MONTH
            )

            expiration_days = serializer.validated_data.get(
                "ticket_expiration_days"
            )

            if not ticket_type:
                raise serializers.ValidationError({
                    "ticket_type": (
                        "チケットプランでは、発行するチケット種類を選択してください。"
                    )
                })

            if (
                ticket_quantity is None
                or ticket_quantity <= 0
            ):
                raise serializers.ValidationError({
                    "ticket_quantity": (
                        "毎月付与するチケット枚数は1以上にしてください。"
                    )
                })

            if (
                expiration_mode
                == MembershipPlan.TicketExpirationMode.DAYS_AFTER_GRANT
            ):

                if (
                    expiration_days is None
                    or expiration_days <= 0
                ):
                    raise serializers.ValidationError({
                        "ticket_expiration_days": (
                            "チケットの有効期限日数は1以上にしてください。"
                        )
                    })

        # ---------------------------------------------------------
        # Save plan first.
        # ---------------------------------------------------------

        plan = serializer.save(
            club=club,
            plan_type=plan_type,
        )

        if club.stripe_account_id:
            from .service_connected_account import ensure_plan_price
            ensure_plan_price(plan, club.stripe_account_id)

    def perform_update(self, serializer):
        plan = self.get_object()
        club = plan.club

        if not has_permission(self.request.user, club, "plans"):
            raise serializers.ValidationError({
                "detail": "許可なし"
            })

        # ---------------------------------------------------------
        # Plan type is immutable.
        # ---------------------------------------------------------

        submitted_plan_type = (
            serializer.validated_data.get(
                "plan_type"
            )
        )

        if (
            submitted_plan_type is not None
            and submitted_plan_type != plan.plan_type
        ):
            raise serializers.ValidationError({
                "plan_type": (
                    "プランの種類は作成後に変更できません。"
                )
            })

        # Make absolutely sure it cannot be changed.
        serializer.validated_data.pop(
            "plan_type",
            None
        )

        old_price = plan.price
        old_name = plan.name
        old_description = plan.description

        updated_plan = serializer.save()

        if club.stripe_account_id and (
            old_price != updated_plan.price
            or old_name != updated_plan.name
            or old_description != updated_plan.description
            or not updated_plan.stripe_price_id
        ):
            from .service_connected_account import ensure_plan_price
            ensure_plan_price(updated_plan, club.stripe_account_id)


def _page_dict(club):
    raw = club.page_content
    if isinstance(raw, dict):
        return raw
    if not raw:
        return None
    try:
        page = json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        return None
    return page if isinstance(page, dict) else None


def _save_page(club, page):
    club.page_content = json.dumps(page, ensure_ascii=False)
    club.save(update_fields=["page_content"])


def _drop_club_file(club, field_file):
    """Remove a stored file from the page and from cloud storage."""
    url = ""
    name = ""
    try:
        url = field_file.url
    except Exception:
        url = ""
    name = getattr(field_file, "name", "") or ""
    if name:
        field_file.delete(save=False)
    page = _page_dict(club)
    if page is not None and scrub_stored_file(page, url, name):
        _save_page(club, page)


def _delete_club_video(club):
    video = ClubVideo.objects.filter(club=club).first()
    if video is None:
        page = _page_dict(club)
        if page is not None and sync_video_url(page, None):
            _save_page(club, page)
        return
    _drop_club_file(club, video.file)
    video.delete()
    page = _page_dict(club)
    if page is not None and sync_video_url(page, None):
        _save_page(club, page)


def _delete_news_post(news):
    if news.image:
        try:
            news.image.delete(save=False)
        except Exception:
            logging.getLogger(__name__).exception("news image was not removed")
    news.delete()


def _trim_news(news):
    """Each category keeps its newest NEWS_KEEP posts, counting this one."""
    others = (
        ClubNews.objects.filter(club=news.club, category=news.category)
        .exclude(pk=news.pk)
        .order_by("published_on", "id")
    )
    overflow = others.count() - (NEWS_KEEP - 1)
    if overflow > 0:
        for old in others[:overflow]:
            _delete_news_post(old)


def _save_news_categories(club, payload):
    """Make the club's news categories match the list from the section form.

    Everything is checked before anything is written. A category missing from
    the list is removed together with its posts.
    """
    if not isinstance(payload, list) or not payload:
        raise ValueError("お知らせのカテゴリーを1つ以上作ってください。")
    if len(payload) > NEWS_CATEGORY_LIMIT:
        raise ValueError("カテゴリーは10個までです。")

    existing = {row.id: row for row in ClubNewsCategory.objects.filter(club=club)}
    rows = []
    names = set()
    claimed = set()
    for item in payload:
        item = item if isinstance(item, dict) else {}
        name = str(item.get("name") or "").strip()
        if not name:
            raise ValueError("カテゴリー名を入力してください。")
        if len(name) > NEWS_CATEGORY_NAME_MAX:
            raise ValueError("カテゴリー名は30文字までです。")
        if name.casefold() in names:
            raise ValueError("同じ名前のカテゴリーがあります。")
        names.add(name.casefold())

        row_id = item.get("id")
        row = existing.get(row_id) if isinstance(row_id, int) and row_id not in claimed else None
        if row is not None:
            claimed.add(row.id)
        rows.append((row, name, bool(item.get("is_default"))))

    default_index = next((index for index, row in enumerate(rows) if row[2]), 0)
    saved = []
    for index, (row, name, _) in enumerate(rows):
        row = row or ClubNewsCategory(club=club)
        row.name = name
        row.order = index
        row.is_default = index == default_index
        row.save()
        saved.append(row)

    removed = ClubNewsCategory.objects.filter(club=club).exclude(pk__in=[row.pk for row in saved])
    for news in ClubNews.objects.filter(category__in=removed):
        _delete_news_post(news)
    removed.delete()
    # Posts written before categories existed join the first one.
    ClubNews.objects.filter(club=club, category__isnull=True).update(category=saved[0])


def sees_member_news(user, club):
    """Members-only posts go to this club's members, its owner, and its site managers."""
    if not user or not getattr(user, "is_authenticated", False) or club is None:
        return False
    if has_permission(user, club, "site"):
        return True
    return Member.objects.filter(club=club).filter(Q(user=user) | Q(owner=user)).exists()


def club_news_payload(club, request):
    posts = ClubNews.objects.filter(club=club).order_by("-published_on", "-id")
    if not sees_member_news(getattr(request, "user", None), club):
        posts = posts.filter(members_only=False)
    return {
        "categories": [
            {"id": row.id, "name": row.name, "is_default": row.is_default}
            for row in ClubNewsCategory.objects.filter(club=club).order_by("order", "id")
        ],
        "posts": ClubNewsSerializer(posts, many=True, context={"request": request}).data,
    }


class ClubNewsViewSet(viewsets.ModelViewSet):
    queryset = ClubNews.objects.select_related("club")
    serializer_class = ClubNewsSerializer

    def get_queryset(self):
        queryset = ClubNews.objects.select_related("club").order_by("-published_on", "-id")
        club_id = self.request.query_params.get("club")
        if club_id:
            queryset = queryset.filter(club_id=club_id)
        elif self.action == "list":
            return queryset.none()
        if self.action in {"list", "retrieve"}:
            # A members-only post is left out unless this viewer may read it.
            visible = Q(members_only=False)
            user = self.request.user
            if user and user.is_authenticated:
                visible |= Q(club__owner=user)
                visible |= Q(club__members__user=user, club__members__manager_role__site=True)
                visible |= Q(club__members__user=user) | Q(club__members__owner=user)
            queryset = queryset.filter(visible).distinct()
        return queryset

    def create(self, request, *args, **kwargs):
        club = Club.objects.filter(id=request.data.get("club"), is_deleted=False).first()
        if club is None or not has_permission(request.user, club, "site"):
            return Response({"detail": "許可なし"}, status=status.HTTP_403_FORBIDDEN)
        return super().create(request, *args, **kwargs)

    def perform_create(self, serializer):
        club = serializer.validated_data["club"]
        with transaction.atomic():
            Club.objects.select_for_update().get(pk=club.pk)
            _trim_news(serializer.save())

    def update(self, request, *args, **kwargs):
        news = self.get_object()
        if not has_permission(request.user, news.club, "site"):
            return Response({"detail": "許可なし"}, status=status.HTTP_403_FORBIDDEN)
        return super().update(request, *args, **kwargs)

    def partial_update(self, request, *args, **kwargs):
        news = self.get_object()
        if not has_permission(request.user, news.club, "site"):
            return Response({"detail": "許可なし"}, status=status.HTTP_403_FORBIDDEN)
        return super().partial_update(request, *args, **kwargs)

    def destroy(self, request, *args, **kwargs):
        news = self.get_object()
        if not has_permission(request.user, news.club, "site"):
            return Response({"detail": "許可なし"}, status=status.HTTP_403_FORBIDDEN)
        _delete_news_post(news)
        return Response(status=status.HTTP_204_NO_CONTENT)

    def perform_update(self, serializer):
        current = serializer.instance
        old_name = current.image.name if current.image else ""
        old_category = current.category_id
        clear = self.request.data.get("clear_image") in {"1", "true", "True"}
        with transaction.atomic():
            Club.objects.select_for_update().get(pk=current.club_id)
            updated = serializer.save()
            if updated.category_id != old_category:
                _trim_news(updated)
        if clear and not self.request.FILES.get("image") and updated.image:
            updated.image.delete(save=True)
            return
        if old_name and (not updated.image or updated.image.name != old_name):
            try:
                current.image.storage.delete(old_name)
            except Exception:
                logging.getLogger(__name__).exception("replaced news image was not removed")


class SlateImageViewSet(viewsets.ModelViewSet):
    queryset = SlateImage.objects.all()
    serializer_class = SlateImageSerializer


    def perform_create(self, serializer):
        serializer.save(
            club_id=self.request.data.get("club")
        )

    def create(self, request, *args, **kwargs):
        club_id = request.data.get("club")
        image_file = request.FILES.get("image")
        club = Club.objects.filter(id=club_id, is_deleted=False).first()
        if club is None or not has_permission(request.user, club, "site"):
            return Response({"detail": "許可なし"}, status=status.HTTP_403_FORBIDDEN)

        if not club_id or not image_file:
            return Response(
                {"detail": "club and image are required"},
                status=status.HTTP_400_BAD_REQUEST,
            )
 
        image_hash = hash_uploaded_file(image_file)
 
        existing = SlateImage.objects.filter(
            club_id=club_id,
            hash=image_hash,
        ).first()

        if existing:
            existing.created_at = timezone.now()
            existing.save(update_fields=["created_at"])
            
            serializer = self.get_serializer(existing)
            return Response(serializer.data, status=status.HTTP_200_OK)

        image_limit = media_image_limit(club)
        if image_limit is not None and SlateImage.objects.filter(club_id=club_id).count() >= image_limit:
            return Response(
                {"detail": slate_image_limit_message(image_limit), "code": "image_limit"},
                status=status.HTTP_400_BAD_REQUEST,
            )
 
        serializer = self.get_serializer(
            data={
                "image": image_file,
                "hash": image_hash,
            }
        )
        serializer.is_valid(raise_exception=True)
        self.perform_create(serializer)

        return Response(
            serializer.data,
            status=status.HTTP_201_CREATED,
        )

    def destroy(self, request, *args, **kwargs):
        image = SlateImage.objects.filter(pk=kwargs.get("pk")).select_related("club").first()
        if image is None:
            return Response(status=status.HTTP_404_NOT_FOUND)
        if not has_permission(request.user, image.club, "site"):
            return Response({"detail": "許可なし"}, status=status.HTTP_403_FORBIDDEN)
        _drop_club_file(image.club, image.image)
        image.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)





class JoinRequestViewSet(viewsets.ModelViewSet):
    queryset = JoinRequest.objects.all()
    serializer_class = JoinRequestSerializer

    def perform_create(self, serializer):
        subdomain = self.request.data.get("club_subdomain")
        is_family = self.request.data.get("is_family") == "true"
    
        club = Club.objects.filter(
            subdomain=subdomain,
            is_deleted=False
        ).first()
    
        if not club:
            raise serializers.ValidationError(
                {"club_subdomain": "クラブが見つかりません。"}
            )

        if not club_has_platform_subscription(club):
            raise serializers.ValidationError(
                {"detail": MEMBERS_REQUIRE_SUBSCRIPTION}
            )
    
        if not is_family:
            # Only restrict normal users
            existing = JoinRequest.objects.filter(
                user=self.request.user,
                owner=self.request.user,
                club=club,
            ).first()
    
            if existing:
                raise serializers.ValidationError(
                    {"detail": "すでに入会申請を送信しています。承認をお待ちください。"}
                )

        selected_plans = serializer.validated_data.get(
            "already_subscribed_plans",
            []
        )
        
        selected_plan_ids = {
            plan.id
            for plan in selected_plans
        }
        
        # ---------------------------------------------------------
        # Validate selected legacy plans
        # ---------------------------------------------------------
        
        invalid_plans = [
            plan
            for plan in selected_plans
            if (
                plan.club_id != club.id
                or plan.is_deleted
                or plan.scheduled_for_deletion
                or not plan.active
            )
        ]
        
        if invalid_plans:
            raise serializers.ValidationError(
                {
                    "already_subscribed_plans": (
                        "選択したプランの一部が無効です。削除済みまたは利用できないプランが含まれています。"
                    )
                }
            )

        # ---------------------------------------------------------
        # Validate group/bundle rules across ALL selected plans
        # ---------------------------------------------------------
        
        try:
            validate_plan_set(
                plan_ids=selected_plan_ids,
                club=club,
            )
        except ValidationError as e:
            raise serializers.ValidationError(
                {
                    "already_subscribed_plans": format_validation_error(e)
                }
            )

        if is_family and selected_plans:
            existing_subscription = Subscription.objects.filter(
                owner=self.request.user,
                club=club,
            ).first()
            if (
                existing_subscription is not None
                and existing_subscription.billing_method == "stripe"
            ):
                raise serializers.ValidationError(
                    {"detail": STRIPE_PRESELECTED_PLANS_MESSAGE}
                )

            
        serializer.save(
            user=None if is_family else self.request.user,
            owner=self.request.user,
            club=club,
            accepted_join_terms=getattr(serializer, "_accepted_join_terms", ""),
        )

    def update(self, request, *args, **kwargs):
        join_request = self.get_object()
        if not has_permission(request.user, join_request.club, "members"):
            return Response(
                {"detail": "許可されていません"},
                status=status.HTTP_403_FORBIDDEN,
            )
        return super().update(request, *args, **kwargs)

    def partial_update(self, request, *args, **kwargs):
        kwargs["partial"] = True
        return self.update(request, *args, **kwargs)


    @action(detail=False, methods=["post"])
    def bulk_accept(self, request):
        ids = request.data.get("ids", [])
    
        if not isinstance(ids, list) or not ids:
            return Response(
                {"detail": "ids must be a non-empty list"},
                status=status.HTTP_400_BAD_REQUEST
            )
    
        join_requests = (
            JoinRequest.objects.filter(id__in=ids)
            .select_related("club")
            .prefetch_related("levels__level_system")
        )

        if any(join_request.club.owner_id != request.user.id for join_request in join_requests):
            return Response({"detail": "この操作を行う権限がありません。"}, status=403)
    
        if not join_requests.exists():
            return Response(
                {"detail": "No join requests found"},
                status=status.HTTP_404_NOT_FOUND
            )

        if join_requests.values("club_id").distinct().count() > 1:
            return Response(
                {"detail": "Please accept join requests from one club at a time."},
                status=status.HTTP_400_BAD_REQUEST
            )
    
        club = join_requests.first().club

        if not club_has_platform_subscription(club):
            return Response(
                {"detail": MEMBERS_REQUIRE_SUBSCRIPTION},
                status=status.HTTP_400_BAD_REQUEST,
            )

        billing_block = platform_billing_change_block_reason(club)
        if billing_block:
            return Response(
                {"detail": billing_block},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if (
            timezone.localdate().day == club.stripe_anchor_date
            and join_requests.filter(already_subscribed_plans__isnull=False).exists()
        ):
            return Response(
                {
                    "detail": (
                        "今日は請求日のため、加入済みプランがある入会申請は承認できません。"
                        "その申請の選択を外すか、明日以降に承認してください。"
                    )
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
    
        try:
            created_member_ids = self._accept_join_requests(join_requests)
        except LegacySubscriptionError as exc:
            return Response(
                {"detail": str(exc)},
                status=status.HTTP_400_BAD_REQUEST,
            )

        from .utils import sync_worker_quantity

        worker_accepted = Member.objects.filter(
            id__in=created_member_ids,
            is_worker=True,
        ).exists()
        member_accepted = Member.objects.filter(
            id__in=created_member_ids,
            is_worker=False,
        ).exists()
        if member_accepted:
            sync_member_quantity(club)
        if worker_accepted:
            sync_worker_quantity(club)

        return Response(
            {
                "created_member_ids": created_member_ids
            },
            status=status.HTTP_201_CREATED
        )

    def _accept_join_requests(self, join_requests):
        created_member_ids = []

        with transaction.atomic():
            for jr in join_requests:
    
                new_picture = None
    
                if jr.picture:
                    jr.picture.open()
                    file_content = jr.picture.read()
                    jr.picture.close()
    
                    base_name = os.path.basename(jr.picture.name)
                    new_filename = f"{jr.club.subdomain}/members/{base_name}"
    
                    new_picture = ContentFile(file_content)
                    new_picture.name = new_filename
    
                member = Member.objects.create(
                    club=jr.club,
                    user=jr.user,
                    owner=jr.owner,
                    full_name=jr.full_name,
                    furigana=jr.furigana,
                    birth_date=jr.birth_date,
                    gender=jr.gender,
                    phone_number=jr.phone_number,
                    emergency_number=jr.emergency_number,
                    other_information=jr.other_information,
                    picture=new_picture,
                    accepted_join_terms=jr.accepted_join_terms or "",
                    is_worker=bool(jr.is_worker),
                )
                if member.is_worker:
                    from .service_worker_schedule import ensure_worker_profile
                    ensure_worker_profile(member)
                else:
                    copy_join_request_levels(jr, member)

                    legacy_plans = list(
                        jr.already_subscribed_plans.all()
                    )

                    if legacy_plans:
                        LegacySubscriptionService.create_legacy_subscription(
                            club=jr.club,
                            member=member,
                            plans=legacy_plans,
                        )
    
                created_member_ids.append(member.id)

            join_requests.delete()

        return created_member_ids
            
            
    @action(detail=False, methods=["post"])
    def bulk_reject(self, request):
        ids = request.data.get("ids", [])

        if not isinstance(ids, list) or not ids:
            return Response(
                {"detail": "ids must be a non-empty list"},
                status=status.HTTP_400_BAD_REQUEST
            )
    
        join_requests = JoinRequest.objects.filter(id__in=ids).select_related("club")
    
        if not join_requests.exists():
            return Response(
                {"detail": "No join requests found"},
                status=status.HTTP_404_NOT_FOUND
            )
    
        # ❗ validate ownership BEFORE delete
        if any(join_request.club.owner_id != request.user.id for join_request in join_requests):
            return Response(
                {"detail": "一部の申請に対してこの操作を行う権限がありません。"},
                status=status.HTTP_403_FORBIDDEN
            )
    
        join_requests.delete()

        return Response(
            {"deleted_ids": list(join_requests.values_list("id", flat=True))},
            status=status.HTTP_200_OK
        )




class MemberViewSet(viewsets.ModelViewSet):
    queryset = Member.objects.all()
    serializer_class = MemberSerializer

    def create(self, request, *args, **kwargs):
        subdomain = request.data.get("club_subdomain")
        club = None
        if subdomain:
            club = Club.objects.filter(
                subdomain=subdomain,
                is_deleted=False,
            ).first()
        if club and not club_has_platform_subscription(club):
            return Response(
                {"detail": MEMBERS_REQUIRE_SUBSCRIPTION},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if club:
            billing_block = platform_billing_change_block_reason(club)
            if billing_block:
                return Response(
                    {"detail": billing_block},
                    status=status.HTTP_400_BAD_REQUEST,
                )
        response = super().create(request, *args, **kwargs)
        if response.status_code == 201 and club is not None:
            member_id = response.data.get("id")
            created = Member.objects.filter(id=member_id).first() if member_id else None
            if created and created.is_worker:
                from .utils import sync_worker_quantity
                sync_worker_quantity(club)
            else:
                sync_member_quantity(club)
        return response

    def perform_create(self, serializer):
        subdomain = self.request.data.get("club_subdomain")
        if not subdomain:
            raise serializers.ValidationError({
                "club_subdomain": "この項目は必須です。",
            })
        club = Club.objects.filter(
            subdomain=subdomain,
            is_deleted=False,
        ).first()
        if not club:
            raise serializers.ValidationError({
                "club_subdomain": "クラブが見つかりません。",
            })
        if club.owner_id != self.request.user.id:
            raise serializers.ValidationError({"detail": "許可なし"})
        is_family = self.request.data.get("is_family") == "true"
        terms = (club.join_terms or "").strip()
        accepted_terms = ""
        if is_family and terms:
            from .serializers import _terms_accepted
            if not _terms_accepted(self.request):
                raise serializers.ValidationError({
                    "terms_accepted": "入会条件を開いて同意してください。"
                })
            accepted_terms = terms
        serializer.save(
            club=club,
            user=self.request.user,
            owner=self.request.user,
            accepted_join_terms=accepted_terms,
        )

    def _subscription_delete_block_detail(self, member):
        """Refuse deletion while a plan is still active or inside its grace window."""

        def plan_name(item):
            return item.plan.visible_name() if item.plan_id else "プラン"

        def local_date(value):
            local = timezone.localtime(value)
            return f"{local.year}年{local.month}月{local.day}日"

        active_items = list(
            member.subscription_items
            .filter(deleted_at__isnull=True)
            .select_related("plan")
            .order_by("id")
        )
        if active_items:
            lines = [f"・{plan_name(item)}" for item in active_items]
            return (
                "この会員には、まだ解約されていないプランがあります。\n"
                "メンバーを削除するには、先にサブスクを解約してください。\n"
                + "\n".join(lines)
            )

        grace_items = list(
            member.subscription_items
            .filter(deleted_at__isnull=False, access_until__gt=timezone.now())
            .select_related("plan")
            .order_by("access_until", "id")
        )
        if grace_items:
            lines = [
                f"・{plan_name(item)}（{local_date(item.access_until)}まで）"
                for item in grace_items
            ]
            latest = max(item.access_until for item in grace_items)
            return (
                "この会員には、まだ利用できるプランが残っています。\n"
                + "\n".join(lines)
                + f"\n{local_date(latest)}を過ぎてから削除してください。"
            )

        return None

    def perform_destroy(self, instance):
        detail = self._subscription_delete_block_detail(instance)
        if detail:
            raise serializers.ValidationError(detail)
        instance.delete()

    @action(detail=True, methods=["delete"])
    def remove(self, request, pk=None):
        """Delete a member"""
        member = self.get_object()

        if member.club.owner_id != request.user.id:
            return Response(
                {"detail": "許可なし"},
                status=403
            )

        is_representative = (
            member.user_id is not None and member.user_id == member.owner_id
        )
        if is_representative:
            active_subscription = Subscription.objects.filter(
                owner=member.owner,
                club=member.club,
                status__in=[
                    "active",
                    "trialing",
                    "past_due",
                    "pending",
                ],
            ).exists()

            if active_subscription:
                return Response(
                    {
                        "detail": "有効なサブスクリプションが存在するため、この会員を削除できません。"
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )

        subscription_block = self._subscription_delete_block_detail(member)
        if subscription_block:
            return Response(
                {"detail": subscription_block},
                status=status.HTTP_400_BAD_REQUEST,
            )

        deletion_block = member_deletion_block_reason(member.club)
        if deletion_block:
            return Response(
                {"detail": deletion_block},
                status=status.HTTP_400_BAD_REQUEST,
            )

        club = member.club
        full_name = member.full_name
        member.ticket_purchases.update(member_name=full_name)
        member.ticket_grants.update(member_name=full_name)
        member.teacher_invoices.update(instructor_name=full_name)

        from .service_member_record import keep_record_users_for_member

        keep_record_users_for_member(member)
        was_worker = bool(member.is_worker)
        member.delete()
        if was_worker:
            from .utils import sync_worker_quantity
            sync_worker_quantity(club)
        else:
            sync_member_quantity(club)

        return Response({"status": "deleted"}, status=status.HTTP_200_OK)

    @action(detail=True, methods=["post"], url_path="transfer")
    def transfer(self, request, pk=None):
        from .service_member_transfer import request_member_transfer

        member = self.get_object()
        if not request.user.is_authenticated:
            return Response({"detail": "許可なし"}, status=status.HTTP_403_FORBIDDEN)
        result = request_member_transfer(
            member=member,
            requester=request.user,
            email=request.data.get("email"),
        )
        return Response({"detail": result["detail"]}, status=result["status"])

    @action(detail=False, methods=["get"], url_path="orphaned-ticket-grants")
    def orphaned_ticket_grants(self, request):
        subdomain = request.query_params.get("club_subdomain")
        club = Club.objects.filter(subdomain=subdomain, is_deleted=False).first()
        if club is None or not has_permission(request.user, club, "plans"):
            return Response({"detail": "許可なし"}, status=status.HTTP_403_FORBIDDEN)
        grants = (
            TicketGrant.objects
            .filter(
                member__isnull=True,
                dealt_with=False,
                ticket_type__club=club,
            )
            .select_related("ticket_type")
            .prefetch_related("usages")
            .order_by("member_name", "id")
        )
        payload = []
        for grant in grants:
            used = sum(
                usage.quantity
                for usage in grant.usages.all()
                if usage.refunded_at is None
            )
            remaining = grant.quantity - used
            if remaining <= 0:
                continue
            payload.append({
                "id": grant.id,
                "member_name": grant.member_name,
                "ticket_type_name": grant.ticket_type.name if grant.ticket_type_id else "",
                "remaining_quantity": remaining,
                "expires_at": grant.expires_at.isoformat() if grant.expires_at else None,
            })
        return Response(payload)

    @action(
        detail=False,
        methods=["post"],
        url_path=r"orphaned-ticket-grants/(?P<grant_id>\d+)/resolve",
    )
    def resolve_orphaned_ticket_grant(self, request, grant_id=None):
        grant = (
            TicketGrant.objects
            .select_related("ticket_type__club")
            .filter(id=grant_id, member__isnull=True)
            .first()
        )
        club = grant.ticket_type.club if grant and grant.ticket_type_id else None
        if grant is None or club is None or not has_permission(request.user, club, "plans"):
            return Response({"detail": "許可なし"}, status=status.HTTP_403_FORBIDDEN)
        grant.dealt_with = True
        grant.save(update_fields=["dealt_with"])
        return Response({"id": grant.id, "dealt_with": True})


def _leftover_expired_before_deletion(grant):
    """True when the tickets expired a day or more before the type was deleted.

    Types deleted before deleted_at existed have no date, so their leftovers stay listed.
    """
    deleted_at = grant.ticket_type.deleted_at
    if deleted_at is None or grant.expires_at is None:
        return False
    deleted_day = timezone.localtime(deleted_at).date()
    expired_day = timezone.localtime(grant.expires_at).date()
    return expired_day <= deleted_day - timedelta(days=1)


def _leftover_grant_row(grant):
    """A grant on a stopped ticket type that still has tickets, or None."""
    if _leftover_expired_before_deletion(grant):
        return None
    used = sum(
        usage.quantity
        for usage in grant.usages.all()
        if usage.refunded_at is None
    )
    remaining = grant.quantity - used
    if remaining <= 0:
        return None
    return {
        "id": grant.id,
        "member_name": grant.member.full_name if grant.member_id else grant.member_name,
        "member_deleted": grant.member_id is None,
        "ticket_type_name": grant.ticket_type.name,
        "package_name": grant.package.name if grant.package_id else "",
        "source": grant.source,
        "quantity": grant.quantity,
        "remaining_quantity": remaining,
        "granted_at": grant.granted_at.isoformat(),
        "expires_at": grant.expires_at.isoformat() if grant.expires_at else None,
        "handling": grant.refund_handling,
    }


class TicketTypeViewSet(viewsets.ModelViewSet):
    serializer_class = TicketTypeSerializer
    queryset = TicketType.objects.all()

    @action(detail=False, methods=["get"], url_path="leftover-grants")
    def leftover_grants(self, request):
        subdomain = request.query_params.get("club_subdomain")
        club = Club.objects.filter(subdomain=subdomain, is_deleted=False).first()
        if club is None or not has_permission(request.user, club, "plans"):
            return Response({"detail": "許可なし"}, status=status.HTTP_403_FORBIDDEN)
        grants = (
            TicketGrant.objects
            .filter(ticket_type__club=club, ticket_type__active=False)
            .select_related("ticket_type", "member", "package")
            .prefetch_related("usages")
            .order_by("ticket_type__name", "member__full_name", "member_name", "id")
        )
        rows = (_leftover_grant_row(grant) for grant in grants)
        return Response([row for row in rows if row])

    @action(detail=False, methods=["get"], url_path="unpaid-purchases")
    def unpaid_purchases(self, request):
        subdomain = request.query_params.get("club_subdomain")
        club = Club.objects.filter(subdomain=subdomain, is_deleted=False).first()
        if club is None or not has_permission(request.user, club, "plans"):
            return Response({"detail": "許可なし"}, status=status.HTTP_403_FORBIDDEN)
        return Response(unpaid_cash_purchase_rows(club, request.user))

    @action(
        detail=False,
        methods=["post"],
        url_path=r"unpaid-purchases/(?P<purchase_id>\d+)/mark",
    )
    def mark_unpaid_purchase(self, request, purchase_id=None):
        purchase = (
            TicketPurchase.objects
            .select_related("package__club")
            .filter(id=purchase_id, payment_method="cash")
            .first()
        )
        club = purchase.package.club if purchase else None
        if club is None or club.is_deleted or not has_permission(request.user, club, "plans"):
            return Response({"detail": "許可なし"}, status=status.HTTP_403_FORBIDDEN)
        try:
            purchase = mark_cash_purchase(
                purchase_id=purchase.id,
                action=request.data.get("action"),
                user=request.user,
            )
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response({"id": purchase.id, "status": purchase.status})

    @action(
        detail=False,
        methods=["post"],
        url_path=r"leftover-grants/(?P<grant_id>\d+)/handling",
    )
    def set_leftover_handling(self, request, grant_id=None):
        grant = (
            TicketGrant.objects
            .select_related("ticket_type__club", "member", "package")
            .filter(id=grant_id, ticket_type__active=False)
            .first()
        )
        club = grant.ticket_type.club if grant else None
        if club is None or club.is_deleted or not has_permission(request.user, club, "plans"):
            return Response({"detail": "許可なし"}, status=status.HTTP_403_FORBIDDEN)

        handling = request.data.get("handling")
        if handling not in TicketGrant.RefundHandling.values:
            return Response(
                {"detail": "対応の種類が正しくありません。"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        grant.refund_handling = handling
        update_fields = ["refund_handling"]
        # A deleted member's tickets are also listed in member management.
        if grant.member_id is None:
            grant.dealt_with = bool(handling)
            update_fields.append("dealt_with")
        grant.save(update_fields=update_fields)
        return Response(_leftover_grant_row(grant))

    def get_serializer_context(self):
        context = super().get_serializer_context()

        if self.request.method in ["POST", "PUT", "PATCH"]:
            subdomain = self.request.data.get("club_subdomain")
        else:
            subdomain = self.request.query_params.get("club_subdomain")

        club = Club.objects.filter(
            subdomain=subdomain,
            is_deleted=False,
        ).first()

        context["club"] = club

        return context

    def get_queryset(self):
        qs = (
            TicketType.objects
            .select_related("club")
            .prefetch_related("eligible_plans")
            .order_by("name")
        )

        subdomain = (
            self.request.query_params.get("club_subdomain")
        )

        if subdomain:
            qs = qs.filter(
                club__subdomain=subdomain,
                club__is_deleted=False,
            )

        # Owners, and managers with plan permission, manage tickets.
        if self.request.user.is_authenticated:
            qs = qs.filter(
                club_id__in=clubs_with_permission(self.request.user, "plans")
            )
        else:
            qs = qs.none()

        return qs

    def perform_create(self, serializer):
        subdomain = self.request.data.get("club_subdomain")

        if not subdomain:
            raise serializers.ValidationError({
                "club_subdomain": "この項目は必須です。"
            })

        club = Club.objects.filter(
            subdomain=subdomain,
            is_deleted=False,
        ).first()

        if not club:
            raise serializers.ValidationError({
                "club_subdomain": "クラブが見つかりません。"
            })

        if not has_permission(self.request.user, club, "plans"):
            raise serializers.ValidationError({
                "detail": "許可なし"
            })

        serializer.save(club=club)

    def perform_update(self, serializer):
        ticket_type = self.get_object()

        if not has_permission(self.request.user, ticket_type.club, "plans"):
            raise serializers.ValidationError({
                "detail": "許可なし"
            })

        serializer.save(club=ticket_type.club)

    def perform_destroy(self, instance):
        if not has_permission(self.request.user, instance.club, "plans"):
            raise serializers.ValidationError({
                "detail": "許可なし"
            })

        # A ticket plan would keep adding tickets nobody can use.
        if instance.ticket_plans.filter(is_deleted=False).exists():
            raise serializers.ValidationError({
                "detail": "このチケット種類を使っているチケットプランがあります。先にそのプランを削除してください。"
            })

        # Don't actually delete it if packages/grants may reference it.
        instance.active = False
        instance.deleted_at = timezone.now()
        instance.save(update_fields=["active", "deleted_at"])

class TicketPackageViewSet(viewsets.ModelViewSet):
    serializer_class = TicketPackageSerializer
    queryset = TicketPackage.objects.all()

    def get_serializer_context(self):
        context = super().get_serializer_context()

        if self.request.method in ["POST", "PUT", "PATCH"]:
            subdomain = self.request.data.get("club_subdomain")
        else:
            subdomain = self.request.query_params.get("club_subdomain")

        club = Club.objects.filter(
            subdomain=subdomain,
            is_deleted=False,
        ).first()

        context["club"] = club

        return context

    def get_queryset(self):
        qs = (
            TicketPackage.objects
            .select_related(
                "club",
                "ticket_type",
            )
            .order_by("price", "name")
        )

        subdomain = self.request.query_params.get(
            "club_subdomain"
        )

        if subdomain:
            qs = qs.filter(
                club__subdomain=subdomain,
                club__is_deleted=False,
            )

        if self.request.user.is_authenticated:
            qs = qs.filter(
                club_id__in=clubs_with_permission(self.request.user, "plans")
            )
        else:
            qs = qs.none()

        return qs

    def perform_create(self, serializer):
        subdomain = self.request.data.get("club_subdomain")

        if not subdomain:
            raise serializers.ValidationError({
                "club_subdomain": "この項目は必須です。"
            })

        club = Club.objects.filter(
            subdomain=subdomain,
            is_deleted=False,
        ).first()

        if not club:
            raise serializers.ValidationError({
                "club_subdomain": "クラブが見つかりません。"
            })

        if not has_permission(self.request.user, club, "plans"):
            raise serializers.ValidationError({
                "detail": "許可なし"
            })

        package = serializer.save(
            club=club,
            currency="jpy",
        )

        # Free and pay-in-person-only packs need nothing in Stripe.
        if (
            int(package.price or 0) <= 0
            or package.payment_options == "cash"
            or not club.stripe_account_id
        ):
            return

        try:
            product_data = {
                "name": package.name,
                "metadata": {
                    "club_id": str(club.id),
                    "ticket_package_id": str(package.id),
                    "ticket_type_id": str(package.ticket_type_id),
                },
            }

            if package.description:
                product_data["description"] = package.description

            product = stripe.Product.create(
                **product_data,
                stripe_account=club.stripe_account_id,
            )

            stripe_price = stripe.Price.create(
                product=product.id,
                unit_amount=int(package.price),
                currency=package.currency,
                stripe_account=club.stripe_account_id,
            )

            package.stripe_price_id = stripe_price.id
            package.stripe_product_id = product.id

            package.save(
                update_fields=[
                    "stripe_price_id",
                    "stripe_product_id"
                ]
            )

        except Exception:
            package.delete()
            raise

    def perform_update(self, serializer):
        package = self.get_object()

        if not has_permission(self.request.user, package.club, "plans"):
            raise serializers.ValidationError({
                "detail": "許可なし"
            })

        old_name = package.name
        old_description = package.description
        old_price = package.price
        old_currency = package.currency
        old_stripe_price_id = package.stripe_price_id

        updated_package = serializer.save(
            club=package.club,
        )

        club = package.club

        if int(updated_package.price or 0) <= 0:
            if old_stripe_price_id and club.stripe_account_id:
                stripe.Price.modify(
                    old_stripe_price_id,
                    active=False,
                    stripe_account=club.stripe_account_id,
                )
                updated_package.stripe_price_id = ""
                updated_package.save(update_fields=["stripe_price_id"])
            return

        # Pay-in-person-only packs can exist without a connected account.
        if not club.stripe_account_id:
            return

        stripe_account = club.stripe_account_id

        # -----------------------------------------
        # Update Stripe Product
        # -----------------------------------------

        # We need the product ID. Since your current
        # TicketPackage only stores stripe_price_id,
        # we should retrieve the Price to find the product.
        # -----------------------------------------

        if old_stripe_price_id:
            stripe_price = stripe.Price.retrieve(
                old_stripe_price_id,
                stripe_account=stripe_account,
            )

            product_id = stripe_price.product

            if (
                old_name != updated_package.name
                or old_description != updated_package.description
            ):
                stripe.Product.modify(
                    product_id,
                    name=updated_package.name,
                    description=updated_package.description or "",
                    stripe_account=stripe_account,
                )

            # -----------------------------------------
            # Price changed → create a NEW Stripe Price
            # -----------------------------------------

            if (
                old_price != updated_package.price
                or old_currency != updated_package.currency
            ):
                new_price = stripe.Price.create(
                    product=product_id,
                    unit_amount=int(updated_package.price),
                    currency=updated_package.currency,
                    stripe_account=stripe_account,
                )

                # Disable the old price.
                stripe.Price.modify(
                    old_stripe_price_id,
                    active=False,
                    stripe_account=stripe_account,
                )

                updated_package.stripe_price_id = new_price.id

                updated_package.save(
                    update_fields=[
                        "stripe_price_id",
                    ]
                )

    def perform_destroy(self, instance):
        if not has_permission(self.request.user, instance.club, "plans"):
            raise serializers.ValidationError({
                "detail": "許可なし"
            })
    
        instance.active = False
        instance.save(update_fields=["active"])
    
        if instance.stripe_price_id and instance.club.stripe_account_id:
            try:
                stripe.Price.modify(
                    instance.stripe_price_id,
                    active=False,
                    stripe_account=instance.club.stripe_account_id,
                )
            except stripe.error.StripeError:
                # Don't destroy the local package just because
                # Stripe archival failed.
                raise serializers.ValidationError({
                    "detail": (
                        "Stripe上の価格を無効化できなかったため、"
                        "パッケージを無効化できませんでした。"
                    )
                })
    
class ReservationViewSet(viewsets.ReadOnlyModelViewSet):
    serializer_class = ReservationSerializer

    # ---------------------------------------------------------
    # Shared queryset optimization
    # ---------------------------------------------------------

    def get_base_queryset(self):
        return (
            Reservation.objects
            .select_related(
                "club",
                "lesson",
                "lesson__instructor",
                "lesson__instructor__user",
                "member",
                "user",
                "ticket_usage",
                "ticket_usage__grant",
                "ticket_usage__grant__ticket_type",
            )
            .filter(
                status=Reservation.Status.PAID,
                is_deleted=False,
            )
            .order_by(
                "reservation_date",
                "lesson__start_time",
                "id",
            )
        )

    # ---------------------------------------------------------
    # Default queryset
    #
    # We don't expose a generic unfiltered reservation list.
    # ---------------------------------------------------------

    def get_queryset(self):
        return Reservation.objects.none()

    # =========================================================
    # MY RESERVATIONS
    #
    # Works for:
    # - regular members
    # - logged-in non-members
    #
    # Both are identified by Reservation.user.
    #
    # GET:
    # /api/reservations/my/<club_id>/
    # =========================================================

    @action(
        detail=False,
        methods=["get"],
        url_path=r"my/(?P<club_id>\d+)",
    )
    def my_reservations(
        self,
        request,
        club_id=None,
    ):
        if not request.user.is_authenticated:
            return Response(
                {
                    "detail":
                        "ログインが必要です。"
                },
                status=status.HTTP_401_UNAUTHORIZED,
            )

        club = (
            Club.objects
            .filter(
                id=club_id,
                is_deleted=False,
            )
            .first()
        )

        if not club:
            return Response(
                {
                    "detail":
                        "クラブが見つかりません。"
                },
                status=status.HTTP_404_NOT_FOUND,
            )

        owned_member_ids = list(
            Member.objects
            .filter(club=club, owner=request.user)
            .values_list("id", flat=True)
        )
        qs = (
            self.get_base_queryset()
            .filter(
                club=club,
                reservation_date__gte=timezone.localdate(),
            )
        )
        if owned_member_ids:
            qs = qs.filter(member_id__in=owned_member_ids)
        else:
            email = (request.user.email or "").strip()
            if not email:
                qs = qs.none()
            else:
                qs = qs.filter(email__iexact=email)

        serializer = self.get_serializer(
            qs,
            many=True,
        )

        return Response(
            serializer.data,
            status=status.HTTP_200_OK,
        )

    # =========================================================
    # CLUB RESERVATIONS
    #
    # Owner, instructor, or manager.
    #
    # Today and later, plus unpaid cash from earlier days of this month.
    #
    # GET:
    # /api/reservations/club/<club_id>/
    # =========================================================

    @action(
        detail=False,
        methods=["get"],
        url_path=r"club/(?P<club_id>\d+)",
    )
    def club_reservations(
        self,
        request,
        club_id=None,
    ):
        if not request.user.is_authenticated:
            return Response(
                {
                    "detail":
                        "ログインが必要です。"
                },
                status=status.HTTP_401_UNAUTHORIZED,
            )

        club = (
            Club.objects
            .filter(
                id=club_id,
                is_deleted=False,
            )
            .first()
        )

        if not club:
            return Response(
                {
                    "detail":
                        "クラブが見つかりません。"
                },
                status=status.HTTP_404_NOT_FOUND,
            )

        staff_member = (
            Member.objects.filter(club=club)
            .filter(Q(is_instructor=True) | Q(is_manager=True))
            .filter(Q(user=request.user) | Q(owner=request.user))
            .first()
        )
        if club.owner_id != request.user.id and not staff_member:
            return Response(
                {
                    "detail":
                        "このクラブの予約情報を"
                        "閲覧する権限がありません。"
                },
                status=status.HTTP_403_FORBIDDEN,
            )

        from .cash_reservations import lesson_staff_reservation_q

        qs = (
            self.get_base_queryset()
            .filter(club=club)
            .filter(lesson_staff_reservation_q())
        )

        serializer = self.get_serializer(
            qs,
            many=True,
        )

        return Response(
            serializer.data,
            status=status.HTTP_200_OK,
        )

    # =========================================================
    # STAFF RESERVATIONS (legacy instructor path)
    #
    # All upcoming club lesson reservations for any instructor
    # or manager. Teachers are not limited to lessons they are
    # assigned to — many clubs do not assign teachers.
    #
    # GET:
    # /api/reservations/instructor/<club_id>/
    # =========================================================

    @action(
        detail=False,
        methods=["get"],
        url_path=r"instructor/(?P<club_id>\d+)",
    )
    def instructor_reservations(
        self,
        request,
        club_id=None,
    ):
        if not request.user.is_authenticated:
            return Response(
                {
                    "detail":
                        "ログインが必要です。"
                },
                status=status.HTTP_401_UNAUTHORIZED,
            )

        club = (
            Club.objects
            .filter(
                id=club_id,
                is_deleted=False,
            )
            .first()
        )

        if not club:
            return Response(
                {
                    "detail":
                        "クラブが見つかりません。"
                },
                status=status.HTTP_404_NOT_FOUND,
            )

        staff_member = (
            Member.objects.filter(club=club)
            .filter(Q(is_instructor=True) | Q(is_manager=True))
            .filter(Q(user=request.user) | Q(owner=request.user))
            .first()
        )
        if club.owner_id != request.user.id and not staff_member:
            return Response(
                {
                    "detail":
                        "この予約情報を閲覧する権限がありません。"
                },
                status=status.HTTP_403_FORBIDDEN,
            )

        from .cash_reservations import lesson_staff_reservation_q

        qs = (
            self.get_base_queryset()
            .filter(club=club)
            .filter(lesson_staff_reservation_q())
        )

        serializer = self.get_serializer(
            qs,
            many=True,
        )

        return Response(
            serializer.data,
            status=status.HTTP_200_OK,
        )

    @action(
        detail=False,
        methods=["get", "post"],
        url_path=r"refund/(?P<reservation_id>\d+)",
    )
    def refund(self, request, reservation_id=None):
        from .service_reservation_refund import (
            RefundError,
            refund_preview,
            refund_reservation,
        )

        try:
            reservation_id = int(reservation_id)
        except (TypeError, ValueError):
            return Response(
                {"detail": "予約が見つかりません。"},
                status=status.HTTP_404_NOT_FOUND,
            )

        try:
            if request.method == "GET":
                payload = refund_preview(
                    reservation_id=reservation_id,
                    user=request.user,
                )
            else:
                payload = refund_reservation(
                    reservation_id=reservation_id,
                    user=request.user,
                )
        except RefundError as exc:
            return Response(
                {"detail": exc.message},
                status=exc.status_code,
            )

        return Response(payload, status=status.HTTP_200_OK)


class EventReservationViewSet(viewsets.ViewSet):
    @action(
        detail=False,
        methods=["get", "post"],
        url_path=r"refund/(?P<reservation_id>\d+)",
    )
    def refund(self, request, reservation_id=None):
        from .service_reservation_refund import (
            RefundError,
            refund_event_preview,
            refund_event_reservation,
        )

        try:
            reservation_id = int(reservation_id)
        except (TypeError, ValueError):
            return Response(
                {"detail": "予約が見つかりません。"},
                status=status.HTTP_404_NOT_FOUND,
            )

        try:
            if request.method == "GET":
                payload = refund_event_preview(
                    reservation_id=reservation_id,
                    user=request.user,
                )
            else:
                payload = refund_event_reservation(
                    reservation_id=reservation_id,
                    user=request.user,
                )
        except RefundError as exc:
            return Response(
                {"detail": exc.message},
                status=exc.status_code,
            )

        return Response(payload, status=status.HTTP_200_OK)

    @action(
        detail=False,
        methods=["post"],
        url_path=r"dismiss/(?P<reservation_id>\d+)",
    )
    def dismiss(self, request, reservation_id=None):
        try:
            reservation_id = int(reservation_id)
        except (TypeError, ValueError):
            return Response(
                {"detail": "予約が見つかりません。"},
                status=status.HTTP_404_NOT_FOUND,
            )
        try:
            dismiss_open_event_reservation(
                reservation_id=reservation_id,
                user=request.user,
            )
        except PermissionError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_403_FORBIDDEN)
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response({"ok": True})

    @action(
        detail=False,
        methods=["get"],
        url_path=r"event/(?P<event_id>\d+)",
    )
    def for_event(self, request, event_id=None):
        from .serializers import EventSerializer

        event = (
            Event.objects
            .select_related("club")
            .filter(id=event_id)
            .first()
        )
        if event is None:
            return Response(
                {"detail": "イベントが見つかりません。"},
                status=status.HTTP_404_NOT_FOUND,
            )

        serializer = EventSerializer(
            event,
            context={"request": request, "include_event_boards": True},
        )
        return Response({
            "guests": serializer.get_guests(event),
            "my_reservations": serializer.get_my_reservations(event),
            "my_reservation": serializer.get_my_reservation(event),
            "spots_taken": serializer.get_spots_taken(event),
            "spots_left": serializer.get_spots_left(event),
        })

    @action(
        detail=False,
        methods=["post", "delete"],
        url_path=r"result/(?P<reservation_id>\d+)",
    )
    def result(self, request, reservation_id=None):
        from .service_member_record import clear_test_result, set_test_result

        if not request.user.is_authenticated:
            return Response(
                {"detail": "ログインしてください。"},
                status=status.HTTP_403_FORBIDDEN,
            )

        try:
            reservation_id = int(reservation_id)
        except (TypeError, ValueError):
            return Response(
                {"detail": "予約が見つかりません。"},
                status=status.HTTP_404_NOT_FOUND,
            )

        reservation = (
            EventReservation.objects
            .select_related("event__test", "club", "member")
            .filter(id=reservation_id, is_deleted=False)
            .first()
        )
        if reservation is None or not has_permission(request.user, reservation.club, "events"):
            return Response(
                {"detail": "予約が見つかりません。"},
                status=status.HTTP_404_NOT_FOUND,
            )
        from .service_member_record import event_test
        if event_test(reservation.event) is None:
            return Response(
                {"detail": "テストの結果だけ入力できます。"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if reservation.canceled or reservation.status != EventReservation.Status.PAID:
            return Response(
                {"detail": "支払い済みの予約だけ結果を入力できます。"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            if request.method == "DELETE":
                saved = clear_test_result(reservation)
            else:
                saved = set_test_result(
                    reservation,
                    request.data.get("result"),
                    request.data.get("description"),
                    request.data.get("details"),
                )
        except ValueError as exc:
            return Response(
                {"detail": str(exc)},
                status=status.HTTP_400_BAD_REQUEST,
            )

        return Response(
            {
                "id": reservation.id,
                "result": saved["result"],
                "description": saved["description"],
                "details": saved["details"],
                "place": None,
            },
            status=status.HTTP_200_OK,
        )

    @action(
        detail=False,
        methods=["post"],
        url_path=r"place/(?P<reservation_id>\d+)",
    )
    def place(self, request, reservation_id=None):
        from .service_member_record import event_competition, set_competition_place

        if not request.user.is_authenticated:
            return Response(
                {"detail": "ログインしてください。"},
                status=status.HTTP_403_FORBIDDEN,
            )

        try:
            reservation_id = int(reservation_id)
        except (TypeError, ValueError):
            return Response(
                {"detail": "予約が見つかりません。"},
                status=status.HTTP_404_NOT_FOUND,
            )

        reservation = (
            EventReservation.objects
            .select_related("event__competition", "club", "member")
            .filter(id=reservation_id, is_deleted=False)
            .first()
        )
        if reservation is None or not has_permission(request.user, reservation.club, "events"):
            return Response(
                {"detail": "予約が見つかりません。"},
                status=status.HTTP_404_NOT_FOUND,
            )
        if event_competition(reservation.event) is None:
            return Response(
                {"detail": "競技の順位だけ入力できます。"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if reservation.canceled or reservation.status != EventReservation.Status.PAID:
            return Response(
                {"detail": "支払い済みの予約だけ順位を入力できます。"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            place, label = set_competition_place(reservation, request.data.get("place"))
        except ValueError as exc:
            return Response(
                {"detail": str(exc)},
                status=status.HTTP_400_BAD_REQUEST,
            )

        return Response(
            {"id": reservation.id, "result": label, "place": place},
            status=status.HTTP_200_OK,
        )


class DuelViewSet(viewsets.ViewSet):
    def _duel(self, request, pk):
        from .models import Duel

        if not request.user.is_authenticated:
            return None, Response(
                {"detail": "ログインしてください。"},
                status=status.HTTP_403_FORBIDDEN,
            )
        duel = (
            Duel.objects
            .select_related("event", "event__club")
            .filter(id=pk)
            .first()
        )
        if duel is None or not has_permission(request.user, duel.event.club, "events"):
            return None, Response(
                {"detail": "対戦が見つかりません。"},
                status=status.HTTP_404_NOT_FOUND,
            )
        return duel, None

    def _saved(self, duel, user):
        from .service_member_record import duel_payload

        return Response(duel_payload(duel, user))

    @action(detail=True, methods=["post"])
    def pair(self, request, pk=None):
        from .service_member_record import pair_duel

        duel, denied = self._duel(request, pk)
        if denied is not None:
            return denied
        try:
            pair_duel(duel, request.data.get("first_id"), request.data.get("second_id"))
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return self._saved(duel, request.user)

    @action(detail=True, methods=["post"], url_path="pair-rest")
    def pair_rest(self, request, pk=None):
        from .service_member_record import pair_duel_rest

        duel, denied = self._duel(request, pk)
        if denied is not None:
            return denied
        try:
            pair_duel_rest(duel)
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return self._saved(duel, request.user)

    @action(detail=True, methods=["post"])
    def unpair(self, request, pk=None):
        from .service_member_record import unpair_duel

        duel, denied = self._duel(request, pk)
        if denied is not None:
            return denied
        try:
            unpair_duel(duel, request.data.get("pairing_id"))
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return self._saved(duel, request.user)

    @action(detail=True, methods=["post"])
    def winner(self, request, pk=None):
        from .service_member_record import set_duel_winner

        duel, denied = self._duel(request, pk)
        if denied is not None:
            return denied
        try:
            set_duel_winner(
                duel,
                request.data.get("pairing_id"),
                request.data.get("winner_id"),
            )
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return self._saved(duel, request.user)

    @action(detail=True, methods=["post"])
    def note(self, request, pk=None):
        from .service_member_record import set_duel_note

        duel, denied = self._duel(request, pk)
        if denied is not None:
            return denied
        try:
            set_duel_note(
                duel,
                request.data.get("pairing_id"),
                request.data.get("note"),
            )
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return self._saved(duel, request.user)


class TournamentViewSet(viewsets.ViewSet):
    def _tournament(self, request, pk):
        from .models import Tournament

        if not request.user.is_authenticated:
            return None, Response(
                {"detail": "ログインしてください。"},
                status=status.HTTP_403_FORBIDDEN,
            )
        tournament = (
            Tournament.objects
            .select_related("event", "event__club")
            .filter(id=pk)
            .first()
        )
        if tournament is None or not has_permission(request.user, tournament.event.club, "events"):
            return None, Response(
                {"detail": "トーナメントが見つかりません。"},
                status=status.HTTP_404_NOT_FOUND,
            )
        return tournament, None

    def _run(self, request, pk, fn):
        from .service_tournament import tournament_payload

        tournament, denied = self._tournament(request, pk)
        if denied is not None:
            return denied
        try:
            fn(tournament)
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(tournament_payload(tournament, request.user))

    @action(detail=True, methods=["post"])
    def brackets(self, request, pk=None):
        from .service_tournament import create_bracket

        return self._run(
            request,
            pk,
            lambda tournament: create_bracket(tournament, request.data.get("name")),
        )

    @action(detail=True, methods=["post"])
    def rename(self, request, pk=None):
        from .service_tournament import rename_bracket

        return self._run(
            request,
            pk,
            lambda tournament: rename_bracket(
                tournament,
                request.data.get("bracket_id"),
                request.data.get("name"),
            ),
        )

    @action(detail=True, methods=["post"], url_path="remove-bracket")
    def remove_bracket(self, request, pk=None):
        from .service_tournament import remove_bracket

        return self._run(
            request,
            pk,
            lambda tournament: remove_bracket(tournament, request.data.get("bracket_id")),
        )

    @action(detail=True, methods=["post"])
    def enter(self, request, pk=None):
        from .service_tournament import enter_bracket

        return self._run(
            request,
            pk,
            lambda tournament: enter_bracket(
                tournament,
                request.data.get("bracket_id"),
                request.data.get("reservation_id"),
            ),
        )

    @action(detail=True, methods=["post"], url_path="enter-many")
    def enter_many(self, request, pk=None):
        from .service_tournament import enter_many

        return self._run(
            request,
            pk,
            lambda tournament: enter_many(
                tournament,
                request.data.get("bracket_id"),
                request.data.get("reservation_ids"),
            ),
        )

    @action(detail=True, methods=["post"])
    def leave(self, request, pk=None):
        from .service_tournament import leave_bracket

        return self._run(
            request,
            pk,
            lambda tournament: leave_bracket(
                tournament,
                request.data.get("bracket_id"),
                request.data.get("reservation_id"),
            ),
        )

    @action(detail=True, methods=["post"])
    def include(self, request, pk=None):
        from .service_tournament import set_bracket_price

        return self._run(
            request,
            pk,
            lambda tournament: set_bracket_price(
                tournament,
                request.data.get("price_id"),
                request.data.get("bracket_id"),
                request.data.get("included"),
            ),
        )

    @action(detail=True, methods=["post"])
    def pair(self, request, pk=None):
        from .service_tournament import pair_bracket

        return self._run(
            request,
            pk,
            lambda tournament: pair_bracket(
                tournament,
                request.data.get("bracket_id"),
                request.data.get("first_id"),
                request.data.get("second_id"),
            ),
        )

    @action(detail=True, methods=["post"], url_path="pair-rest")
    def pair_rest(self, request, pk=None):
        from .service_tournament import pair_bracket_rest

        return self._run(
            request,
            pk,
            lambda tournament: pair_bracket_rest(tournament, request.data.get("bracket_id")),
        )

    @action(detail=True, methods=["post"])
    def bye(self, request, pk=None):
        from .service_tournament import bye_bracket

        return self._run(
            request,
            pk,
            lambda tournament: bye_bracket(
                tournament,
                request.data.get("bracket_id"),
                request.data.get("reservation_id"),
            ),
        )

    @action(detail=True, methods=["post"])
    def unpair(self, request, pk=None):
        from .service_tournament import unpair_tournament

        return self._run(
            request,
            pk,
            lambda tournament: unpair_tournament(tournament, request.data.get("match_id")),
        )

    @action(detail=True, methods=["post"])
    def move(self, request, pk=None):
        from .service_tournament import move_entry

        return self._run(
            request,
            pk,
            lambda tournament: move_entry(
                tournament,
                request.data.get("bracket_id"),
                request.data.get("reservation_id"),
                request.data.get("direction"),
            ),
        )

    @action(detail=True, methods=["post"])
    def shuffle(self, request, pk=None):
        from .service_tournament import shuffle_bracket

        return self._run(
            request,
            pk,
            lambda tournament: shuffle_bracket(
                tournament,
                request.data.get("bracket_id"),
            ),
        )

    @action(detail=True, methods=["post"])
    def winner(self, request, pk=None):
        from .service_tournament import set_tournament_winner

        return self._run(
            request,
            pk,
            lambda tournament: set_tournament_winner(
                tournament,
                request.data.get("match_id"),
                request.data.get("winner_id"),
                request.data.get("note"),
                request.data.get("bracket_id"),
                request.data.get("round"),
                request.data.get("position"),
            ),
        )

    @action(detail=True, methods=["post"])
    def note(self, request, pk=None):
        from .service_tournament import set_tournament_note

        return self._run(
            request,
            pk,
            lambda tournament: set_tournament_note(
                tournament,
                request.data.get("match_id"),
                request.data.get("note"),
            ),
        )


class CompetitionViewSet(viewsets.ViewSet):
    def _competition(self, request, pk):
        from .models import Competition

        if not request.user.is_authenticated:
            return None, Response(
                {"detail": "ログインしてください。"},
                status=status.HTTP_403_FORBIDDEN,
            )
        competition = (
            Competition.objects
            .select_related("event", "event__club")
            .filter(id=pk)
            .first()
        )
        if competition is None or not has_permission(request.user, competition.event.club, "events"):
            return None, Response(
                {"detail": "競技が見つかりません。"},
                status=status.HTTP_404_NOT_FOUND,
            )
        return competition, None

    def _run(self, request, pk, fn):
        from .service_competition import competition_payload

        competition, denied = self._competition(request, pk)
        if denied is not None:
            return denied
        try:
            fn(competition)
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(competition_payload(competition, request.user))

    @action(detail=True, methods=["post"])
    def divisions(self, request, pk=None):
        from .service_competition import create_division

        return self._run(
            request,
            pk,
            lambda competition: create_division(competition, request.data.get("name")),
        )

    @action(detail=True, methods=["post"])
    def rename(self, request, pk=None):
        from .service_competition import rename_division

        return self._run(
            request,
            pk,
            lambda competition: rename_division(
                competition,
                request.data.get("division_id"),
                request.data.get("name"),
            ),
        )

    @action(detail=True, methods=["post"], url_path="remove-division")
    def remove_division(self, request, pk=None):
        from .service_competition import remove_division

        return self._run(
            request,
            pk,
            lambda competition: remove_division(competition, request.data.get("division_id")),
        )

    @action(detail=True, methods=["post"])
    def include(self, request, pk=None):
        from .service_competition import set_division_price

        return self._run(
            request,
            pk,
            lambda competition: set_division_price(
                competition,
                request.data.get("price_id"),
                request.data.get("division_id"),
                request.data.get("included"),
            ),
        )

    @action(detail=True, methods=["post"])
    def enter(self, request, pk=None):
        from .service_competition import enter_division

        return self._run(
            request,
            pk,
            lambda competition: enter_division(
                competition,
                request.data.get("division_id"),
                request.data.get("reservation_id"),
            ),
        )

    @action(detail=True, methods=["post"], url_path="enter-many")
    def enter_many(self, request, pk=None):
        from .service_competition import enter_many

        return self._run(
            request,
            pk,
            lambda competition: enter_many(
                competition,
                request.data.get("division_id"),
                request.data.get("reservation_ids"),
            ),
        )

    @action(detail=True, methods=["post"])
    def leave(self, request, pk=None):
        from .service_competition import leave_division

        return self._run(
            request,
            pk,
            lambda competition: leave_division(
                competition,
                request.data.get("division_id"),
                request.data.get("reservation_id"),
            ),
        )

    @action(detail=True, methods=["post"])
    def place(self, request, pk=None):
        from .service_competition import set_division_place

        return self._run(
            request,
            pk,
            lambda competition: set_division_place(
                competition,
                request.data.get("division_id"),
                request.data.get("reservation_id"),
                request.data.get("place"),
            ),
        )


class TeamBattleViewSet(viewsets.ViewSet):
    def _battle(self, request, pk):
        from .models import TeamBattle

        if not request.user.is_authenticated:
            return None, Response(
                {"detail": "ログインしてください。"},
                status=status.HTTP_403_FORBIDDEN,
            )
        battle = (
            TeamBattle.objects
            .select_related("event", "event__club")
            .filter(id=pk)
            .first()
        )
        if battle is None or not has_permission(request.user, battle.event.club, "events"):
            return None, Response(
                {"detail": "団体戦が見つかりません。"},
                status=status.HTTP_404_NOT_FOUND,
            )
        return battle, None

    def _run(self, request, pk, fn):
        from .service_team_battle import team_battle_payload

        battle, denied = self._battle(request, pk)
        if denied is not None:
            return denied
        try:
            fn(battle)
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(team_battle_payload(battle, request.user))

    @action(detail=True, methods=["post"])
    def teams(self, request, pk=None):
        from .service_team_battle import create_team

        return self._run(request, pk, lambda battle: create_team(battle, request.data.get("name")))

    @action(detail=True, methods=["post"])
    def rename(self, request, pk=None):
        from .service_team_battle import rename_team

        return self._run(
            request,
            pk,
            lambda battle: rename_team(battle, request.data.get("team_id"), request.data.get("name")),
        )

    @action(detail=True, methods=["post"], url_path="remove-team")
    def remove_team(self, request, pk=None):
        from .service_team_battle import remove_team

        return self._run(
            request,
            pk,
            lambda battle: remove_team(battle, request.data.get("team_id")),
        )

    @action(detail=True, methods=["post"], url_path="add-member")
    def add_member(self, request, pk=None):
        from .service_team_battle import add_member

        return self._run(
            request,
            pk,
            lambda battle: add_member(
                battle,
                request.data.get("team_id"),
                request.data.get("reservation_id"),
            ),
        )

    @action(detail=True, methods=["post"], url_path="add-members")
    def add_members(self, request, pk=None):
        from .service_team_battle import add_members

        return self._run(
            request,
            pk,
            lambda battle: add_members(
                battle,
                request.data.get("team_id"),
                request.data.get("reservation_ids"),
            ),
        )

    @action(detail=True, methods=["post"], url_path="remove-member")
    def remove_member(self, request, pk=None):
        from .service_team_battle import remove_member

        return self._run(
            request,
            pk,
            lambda battle: remove_member(
                battle,
                request.data.get("team_id"),
                request.data.get("reservation_id"),
            ),
        )

    @action(detail=True, methods=["post"])
    def pair(self, request, pk=None):
        from .service_team_battle import pair_teams

        return self._run(
            request,
            pk,
            lambda battle: pair_teams(
                battle,
                request.data.get("first_id"),
                request.data.get("second_id"),
            ),
        )

    @action(detail=True, methods=["post"], url_path="pair-rest")
    def pair_rest(self, request, pk=None):
        from .service_team_battle import pair_rest

        return self._run(request, pk, lambda battle: pair_rest(battle))

    @action(detail=True, methods=["post"])
    def unpair(self, request, pk=None):
        from .service_team_battle import unpair

        return self._run(request, pk, lambda battle: unpair(battle, request.data.get("match_id")))

    @action(detail=True, methods=["post"])
    def winner(self, request, pk=None):
        from .service_team_battle import set_winner

        return self._run(
            request,
            pk,
            lambda battle: set_winner(
                battle,
                request.data.get("match_id"),
                request.data.get("winner_id"),
            ),
        )

    @action(detail=True, methods=["post"])
    def note(self, request, pk=None):
        from .service_team_battle import set_note

        return self._run(
            request,
            pk,
            lambda battle: set_note(
                battle,
                request.data.get("match_id"),
                request.data.get("note"),
            ),
        )


class TeamTournamentViewSet(viewsets.ViewSet):
    def _tournament(self, request, pk):
        from .models import TeamTournament

        if not request.user.is_authenticated:
            return None, Response(
                {"detail": "ログインしてください。"},
                status=status.HTTP_403_FORBIDDEN,
            )
        tournament = (
            TeamTournament.objects
            .select_related("event", "event__club")
            .filter(id=pk)
            .first()
        )
        if tournament is None or not has_permission(request.user, tournament.event.club, "events"):
            return None, Response(
                {"detail": "団体トーナメントが見つかりません。"},
                status=status.HTTP_404_NOT_FOUND,
            )
        return tournament, None

    def _run(self, request, pk, fn):
        from .service_team_tournament import team_tournament_payload

        tournament, denied = self._tournament(request, pk)
        if denied is not None:
            return denied
        try:
            fn(tournament)
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(team_tournament_payload(tournament, request.user))

    @action(detail=True, methods=["post"])
    def teams(self, request, pk=None):
        from .service_team_tournament import create_team

        return self._run(
            request,
            pk,
            lambda tournament: create_team(tournament, request.data.get("name")),
        )

    @action(detail=True, methods=["post"])
    def rename(self, request, pk=None):
        from .service_team_tournament import rename_team

        return self._run(
            request,
            pk,
            lambda tournament: rename_team(
                tournament,
                request.data.get("team_id"),
                request.data.get("name"),
            ),
        )

    @action(detail=True, methods=["post"], url_path="remove-team")
    def remove_team(self, request, pk=None):
        from .service_team_tournament import remove_team

        return self._run(
            request,
            pk,
            lambda tournament: remove_team(tournament, request.data.get("team_id")),
        )

    @action(detail=True, methods=["post"], url_path="add-member")
    def add_member(self, request, pk=None):
        from .service_team_tournament import add_member

        return self._run(
            request,
            pk,
            lambda tournament: add_member(
                tournament,
                request.data.get("team_id"),
                request.data.get("reservation_id"),
            ),
        )

    @action(detail=True, methods=["post"], url_path="add-members")
    def add_members(self, request, pk=None):
        from .service_team_tournament import add_members

        return self._run(
            request,
            pk,
            lambda tournament: add_members(
                tournament,
                request.data.get("team_id"),
                request.data.get("reservation_ids"),
            ),
        )

    @action(detail=True, methods=["post"], url_path="remove-member")
    def remove_member(self, request, pk=None):
        from .service_team_tournament import remove_member

        return self._run(
            request,
            pk,
            lambda tournament: remove_member(
                tournament,
                request.data.get("team_id"),
                request.data.get("reservation_id"),
            ),
        )

    @action(detail=True, methods=["post"])
    def brackets(self, request, pk=None):
        from .service_team_tournament import create_bracket

        return self._run(
            request,
            pk,
            lambda tournament: create_bracket(tournament, request.data.get("name")),
        )

    @action(detail=True, methods=["post"], url_path="rename-bracket")
    def rename_bracket(self, request, pk=None):
        from .service_team_tournament import rename_bracket

        return self._run(
            request,
            pk,
            lambda tournament: rename_bracket(
                tournament,
                request.data.get("bracket_id"),
                request.data.get("name"),
            ),
        )

    @action(detail=True, methods=["post"], url_path="remove-bracket")
    def remove_bracket(self, request, pk=None):
        from .service_team_tournament import remove_bracket

        return self._run(
            request,
            pk,
            lambda tournament: remove_bracket(tournament, request.data.get("bracket_id")),
        )

    @action(detail=True, methods=["post"])
    def enter(self, request, pk=None):
        from .service_team_tournament import enter_bracket

        return self._run(
            request,
            pk,
            lambda tournament: enter_bracket(
                tournament,
                request.data.get("bracket_id"),
                request.data.get("team_id"),
            ),
        )

    @action(detail=True, methods=["post"], url_path="enter-many")
    def enter_many(self, request, pk=None):
        from .service_team_tournament import enter_many

        return self._run(
            request,
            pk,
            lambda tournament: enter_many(
                tournament,
                request.data.get("bracket_id"),
                request.data.get("team_ids"),
            ),
        )

    @action(detail=True, methods=["post"])
    def leave(self, request, pk=None):
        from .service_team_tournament import leave_bracket

        return self._run(
            request,
            pk,
            lambda tournament: leave_bracket(
                tournament,
                request.data.get("bracket_id"),
                request.data.get("team_id"),
            ),
        )

    @action(detail=True, methods=["post"])
    def move(self, request, pk=None):
        from .service_team_tournament import move_team

        return self._run(
            request,
            pk,
            lambda tournament: move_team(
                tournament,
                request.data.get("bracket_id"),
                request.data.get("team_id"),
                request.data.get("direction"),
            ),
        )

    @action(detail=True, methods=["post"])
    def shuffle(self, request, pk=None):
        from .service_team_tournament import shuffle_bracket

        return self._run(
            request,
            pk,
            lambda tournament: shuffle_bracket(
                tournament,
                request.data.get("bracket_id"),
            ),
        )

    @action(detail=True, methods=["post"])
    def winner(self, request, pk=None):
        from .service_team_tournament import set_winner

        return self._run(
            request,
            pk,
            lambda tournament: set_winner(
                tournament,
                request.data.get("match_id"),
                request.data.get("winner_id"),
                request.data.get("note"),
                request.data.get("bracket_id"),
                request.data.get("round"),
                request.data.get("position"),
            ),
        )

    @action(detail=True, methods=["post"])
    def note(self, request, pk=None):
        from .service_team_tournament import set_note

        return self._run(
            request,
            pk,
            lambda tournament: set_note(
                tournament,
                request.data.get("match_id"),
                request.data.get("note"),
            ),
        )


class MemberRecordViewSet(viewsets.ModelViewSet):
    serializer_class = MemberRecordSerializer
    http_method_names = ["get", "post", "patch", "delete", "head", "options"]

    def _readable(self):
        user = self.request.user
        if not user.is_authenticated:
            return MemberRecord.objects.none()
        return MemberRecord.objects.filter(
            Q(club__owner=user)
            | Q(user=user)
            | Q(member__owner=user)
            | Q(member__user=user)
        )

    def get_queryset(self):
        records = self._readable().select_related("reservation", "member", "club")
        if self.action != "list":
            return records
        if self.request.query_params.get("unattached") == "1":
            club_id = self.request.query_params.get("club")
            if not club_id:
                return MemberRecord.objects.none()
            records = records.filter(club_id=club_id, member__isnull=True)
            account_id = self.request.query_params.get("account")
            if account_id and has_permission(self.request.user, self._club_or_none(club_id), "members"):
                return records.filter(user_id=account_id)
            return records.filter(user=self.request.user)
        member_id = self.request.query_params.get("member")
        if not member_id:
            return MemberRecord.objects.none()
        try:
            member_id = int(member_id)
        except (TypeError, ValueError):
            return MemberRecord.objects.none()
        from .service_member_record import repair_member_booking_records

        repair_member_booking_records()
        records = self._readable().select_related("reservation", "member", "club")
        return records.filter(
            Q(reservation__member_id=member_id)
            | Q(member_id=member_id, reservation__isnull=True)
            | Q(member_id=member_id, reservation__member__isnull=True)
        )

    def _club_or_none(self, club_id):
        try:
            return Club.objects.filter(id=int(club_id)).first()
        except (TypeError, ValueError):
            return None

    def list(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return Response(
                {"detail": "ログインしてください。"},
                status=status.HTTP_403_FORBIDDEN,
            )
        if request.query_params.get("unattached") == "1":
            club = self._club_or_none(request.query_params.get("club"))
            if club is None:
                return Response(
                    {"detail": "クラブを指定してください。"},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            return super().list(request, *args, **kwargs)
        member_id = request.query_params.get("member")
        if not member_id:
            return Response(
                {"detail": "会員を指定してください。"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        member = Member.objects.filter(id=member_id).select_related("club").first()
        if member is None or not self._can_read_member(member):
            return Response(
                {"detail": "会員が見つかりません。"},
                status=status.HTTP_404_NOT_FOUND,
            )
        return super().list(request, *args, **kwargs)

    def _can_read_member(self, member):
        user = self.request.user
        if not user.is_authenticated:
            return False
        if member.club_id and has_permission(user, member.club, "members"):
            return True
        return member.owner_id == user.id or member.user_id == user.id

    def _require_owner(self, club):
        if not has_permission(self.request.user, club, "members"):
            return Response(
                {"detail": "許可なし"},
                status=status.HTTP_403_FORBIDDEN,
            )
        return None

    def create(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return Response(
                {"detail": "ログインしてください。"},
                status=status.HTTP_403_FORBIDDEN,
            )
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        member = serializer.validated_data.get("member")
        if member is None or member.club_id is None:
            return Response(
                {"detail": "会員が見つかりません。"},
                status=status.HTTP_404_NOT_FOUND,
            )
        denied = self._require_owner(member.club)
        if denied is not None:
            return denied
        serializer.save(
            club=member.club,
            user=member.owner or member.user,
            event=None,
            reservation=None,
        )
        return Response(serializer.data, status=status.HTTP_201_CREATED)

    def partial_update(self, request, *args, **kwargs):
        record = self.get_object()
        denied = self._require_owner(record.club)
        if denied is not None:
            return denied
        serializer = self.get_serializer(record, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        next_member = serializer.validated_data.get("member", record.member)
        if next_member is not None and next_member.club_id != record.club_id:
            return Response(
                {"detail": "会員が見つかりません。"},
                status=status.HTTP_404_NOT_FOUND,
            )
        from django.db import transaction
        from .service_member_record import (
            sync_competition_place_from_record,
            sync_duel_winner_from_record,
            sync_test_result_from_record,
        )
        from .service_team_battle import sync_team_battle_from_record
        from .service_team_tournament import sync_team_tournament_from_record
        from .service_tournament import sync_tournament_from_record
        with transaction.atomic():
            serializer.save()
            record.refresh_from_db()
            if record.user_id is None and record.member_id:
                record.user = record.member.owner or record.member.user
                if record.user_id:
                    record.save(update_fields=["user", "updated_at"])
            try:
                sync_test_result_from_record(record)
                sync_competition_place_from_record(record)
                sync_duel_winner_from_record(record)
                sync_tournament_from_record(record)
                sync_team_battle_from_record(record)
                sync_team_tournament_from_record(record)
            except ValueError as exc:
                transaction.set_rollback(True)
                return Response(
                    {"detail": str(exc)},
                    status=status.HTTP_400_BAD_REQUEST,
                )
        return Response(self.get_serializer(record).data)

    def destroy(self, request, *args, **kwargs):
        record = self.get_object()
        denied = self._require_owner(record.club)
        if denied is not None:
            return denied
        record.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(detail=False, methods=["post"])
    def attach(self, request):
        if not request.user.is_authenticated:
            return Response(
                {"detail": "ログインしてください。"},
                status=status.HTTP_403_FORBIDDEN,
            )
        try:
            member_id = int(request.data.get("member"))
        except (TypeError, ValueError):
            return Response(
                {"detail": "会員を指定してください。"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        raw_ids = request.data.get("ids") or []
        if not isinstance(raw_ids, list) or not raw_ids:
            return Response(
                {"detail": "記録を選んでください。"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            record_ids = [int(item) for item in raw_ids]
        except (TypeError, ValueError):
            return Response(
                {"detail": "記録を選んでください。"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        member = Member.objects.filter(id=member_id).select_related("club").first()
        if member is None or member.club_id is None:
            return Response(
                {"detail": "会員が見つかりません。"},
                status=status.HTTP_404_NOT_FOUND,
            )
        owns_member = member.owner_id == request.user.id or member.user_id == request.user.id
        can_manage = has_permission(request.user, member.club, "members")
        if not owns_member and not can_manage:
            return Response(
                {"detail": "許可なし"},
                status=status.HTTP_403_FORBIDDEN,
            )

        records = list(
            MemberRecord.objects.filter(
                id__in=record_ids,
                club=member.club,
                member__isnull=True,
            )
        )
        if len(records) != len(set(record_ids)):
            return Response(
                {"detail": "付けられる記録が見つかりません。"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        for record in records:
            if can_manage:
                continue
            if record.user_id != request.user.id:
                return Response(
                    {"detail": "許可なし"},
                    status=status.HTTP_403_FORBIDDEN,
                )

        MemberRecord.objects.filter(id__in=record_ids).update(member=member)
        account = member.owner or member.user
        if account is not None:
            MemberRecord.objects.filter(id__in=record_ids, user__isnull=True).update(user=account)
        attached = MemberRecord.objects.filter(id__in=record_ids).select_related("reservation")
        return Response(MemberRecordSerializer(attached, many=True, context={"request": request}).data)


LESSON_PERMISSION_MESSAGE = (
    "このクラブのレッスンを変更する権限がありません。"
    "オーナー、またはレッスンの権限を持つ管理者のアカウントでログインしているか確認してください。"
)


class LessonViewSet(viewsets.ModelViewSet):
    queryset = Lesson.objects.all()
    serializer_class = LessonSerializer

    def get_serializer_context(self):
        context = super().get_serializer_context()

        subdomain = self.request.data.get("club_subdomain")

        # NEW: Find the club from the submitted subdomain.
        club = Club.objects.filter(
            subdomain=subdomain,
            is_deleted=False
        ).first()

        # NEW: Pass the club into LessonSerializer.
        context["club"] = club

        return context

    def create(self, request, *args, **kwargs):
        # Check what the lesson belongs to before the fields are validated.
        # Otherwise the serializer only reports a bare "club" error and the
        # owner cannot tell which piece is missing.
        subdomain = request.data.get("club_subdomain")
        if not subdomain:
            return Response(
                {
                    "club_subdomain": (
                        "このレッスンを追加するクラブが送信されていません。"
                        "ページを再読み込みしてから、もう一度お試しください。"
                    )
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not Club.objects.filter(subdomain=subdomain, is_deleted=False).exists():
            return Response(
                {
                    "club_subdomain": (
                        f"サブドメイン「{subdomain}」のクラブが見つかりません。"
                        "削除されたか、アドレスが違う可能性があります。"
                    )
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        if request.data.get("section_id") in (None, ""):
            return Response(
                {
                    "section_id": (
                        "レッスンを追加するスケジュールのセクションが送信されていません。"
                        "ページを再読み込みしてから、もう一度お試しください。"
                    )
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        return super().create(request, *args, **kwargs)

    def perform_create(self, serializer):
        subdomain = self.request.data.get("club_subdomain")
        if not subdomain:
            raise serializers.ValidationError(
                {"club_subdomain": "このレッスンを追加するクラブが送信されていません。"}
            )

        club = Club.objects.filter(subdomain=subdomain, is_deleted=False).first()
        if not club:
            raise serializers.ValidationError(
                {"club_subdomain": f"サブドメイン「{subdomain}」のクラブが見つかりません。"}
            )
        if not has_permission(self.request.user, club, "lessons"):
            raise serializers.ValidationError({"detail": LESSON_PERMISSION_MESSAGE})
        
        section_id = self.request.data.get("section_id")

        if section_id is None:
            raise serializers.ValidationError(
                {
                    "section_id": (
                        "レッスンを追加するスケジュールのセクションが送信されていません。"
                    )
                }
            )
        instructor = None
        instructor_ids = self.request.data.get("instructor_ids")
        instructor_id = self.request.data.get("instructor_id")
        if instructor_ids not in (None, ""):
            if isinstance(instructor_ids, str):
                raw_ids = [part for part in instructor_ids.split(",") if part.strip()]
            elif isinstance(instructor_ids, list):
                raw_ids = instructor_ids
            else:
                raw_ids = [instructor_ids]
            try:
                parsed = [int(value) for value in raw_ids]
            except (TypeError, ValueError):
                raise serializers.ValidationError({"instructor_ids": "Invalid ID."})
            members = list(
                Member.objects.filter(id__in=parsed, is_instructor=True, club=club)
            )
            if len(members) != len(set(parsed)):
                raise serializers.ValidationError(
                    {"instructor_ids": "Instructor not found or not valid."}
                )
            instructor = members[0] if members else None
        elif instructor_id:
            try:
                instructor_id = int(instructor_id)
                instructor = Member.objects.filter(id=instructor_id, is_instructor=True, club=club).first()
            except ValueError:
                raise serializers.ValidationError({"instructor_id": "Invalid ID."})

            if not instructor:
                raise serializers.ValidationError({"instructor_id": "Instructor not found or not valid."})

        picture_message = _new_catalog_picture_message(
            self.request,
            club.id,
            already_has_picture=False,
        )
        if picture_message:
            raise serializers.ValidationError({"picture": picture_message})
        lesson = serializer.save(club=club, instructor=instructor, section_id=section_id)
        self._sync_expected_members(lesson)

    def perform_update(self, serializer):
        lesson = serializer.instance
        if not has_permission(self.request.user, lesson.club, "lessons"):
            raise serializers.ValidationError({"detail": LESSON_PERMISSION_MESSAGE})
        picture_message = _new_catalog_picture_message(
            self.request,
            lesson.club_id,
            already_has_picture=bool(lesson.picture),
        )
        if picture_message:
            raise serializers.ValidationError({"picture": picture_message})
        lesson = serializer.save()
        self._sync_expected_members(lesson)

    def _sync_expected_members(self, lesson):
        data = self.request.data
        if hasattr(data, "getlist"):
            if "expected_member_ids" not in data:
                return
            raw = data.getlist("expected_member_ids")
        elif "expected_member_ids" not in data:
            return
        else:
            raw = data.get("expected_member_ids")
        from .service_lesson_attendance import sync_expected_members

        try:
            sync_expected_members(lesson, raw)
        except ValueError as exc:
            raise serializers.ValidationError({"expected_member_ids": str(exc)})

    def destroy(self, request, *args, **kwargs):
        """Deleting a lesson takes it out of its schedule instead.

        The lesson keeps its reservations, attendance and pay history; it is
        shown in no schedule and takes no new reservations until it is put
        into a schedule again.
        """
        lesson = self.get_object()
        self.perform_destroy(lesson)
        lesson.refresh_from_db()
        return Response(self.get_serializer(lesson).data)

    def perform_destroy(self, instance):
        from .service_lesson_inactive import inactivate_lesson

        if not has_permission(self.request.user, instance.club, "lessons"):
            raise serializers.ValidationError({"detail": LESSON_PERMISSION_MESSAGE})
        inactivate_lesson(instance)

    @action(detail=True, methods=["get"], url_path="inactivation_check")
    def inactivation_check(self, request, pk=None):
        """Open and paid reservations from today on, before the owner
        takes the lesson out of its schedule."""
        from .service_lesson_inactive import future_reservation_counts

        lesson = self.get_object()
        if not has_permission(request.user, lesson.club, "lessons"):
            return Response({"detail": LESSON_PERMISSION_MESSAGE}, status=403)
        return Response(future_reservation_counts(lesson))

    @action(detail=True, methods=["post"], url_path="reactivate")
    def reactivate(self, request, pk=None):
        """Put an inactive lesson into a schedule it does not overlap in."""
        from .service_lesson_inactive import reactivate_lesson

        lesson = self.get_object()
        if not has_permission(request.user, lesson.club, "lessons"):
            return Response({"detail": LESSON_PERMISSION_MESSAGE}, status=403)
        if lesson.section_id is not None:
            return Response(
                {"detail": "このレッスンはすでにスケジュールに入っています。"},
                status=400,
            )
        try:
            reactivate_lesson(lesson, request.data.get("section_id"))
        except ValueError as exc:
            return Response({"section_id": str(exc)}, status=400)
        lesson.refresh_from_db()
        return Response(self.get_serializer(lesson).data)

    @action(
        detail=True,
        methods=["get", "post", "delete"],
        url_path=r"date/(?P<day>\d{4}-\d{2}-\d{2})",
    )
    def date_override(self, request, pk=None, day=None):
        from datetime import date as date_cls
        from .service_instructor_sessions import (
            cancel_lesson_date,
            clear_lesson_date_staff,
            lesson_date_status,
            set_lesson_date_staff,
            uncancel_lesson_date,
        )

        lesson = self.get_object()
        if not has_permission(request.user, lesson.club, "lessons"):
            return Response({"detail": LESSON_PERMISSION_MESSAGE}, status=403)
        try:
            day_value = date_cls.fromisoformat(day)
        except ValueError:
            return Response({"detail": "日付が正しくありません。"}, status=400)

        if request.method == "GET":
            return Response(lesson_date_status(lesson, day_value))

        action_name = (request.data.get("action") or "").strip()
        if request.method == "DELETE" or action_name == "clear_staff":
            clear_lesson_date_staff(lesson, day_value)
            return Response(lesson_date_status(lesson, day_value))
        if action_name == "cancel":
            try:
                payload = cancel_lesson_date(
                    lesson, day_value, request.data.get("note") or ""
                )
            except ValueError as exc:
                return Response({"detail": str(exc)}, status=400)
            makeup = request.data.get("makeup")
            if isinstance(makeup, str) and makeup.strip():
                import json
                makeup = json.loads(makeup)
            if isinstance(makeup, dict) and makeup.get("date"):
                from .service_lesson_attendance import _clock_time, create_makeup_lesson

                try:
                    makeup_day = date_cls.fromisoformat(makeup["date"])
                    start = _clock_time(makeup.get("start_time"))
                    end = _clock_time(makeup.get("end_time"))
                    created = create_makeup_lesson(
                        lesson,
                        makeup_day,
                        start,
                        end,
                        replaces_on=day_value,
                    )
                except (KeyError, TypeError, ValueError) as exc:
                    return Response({"detail": str(exc) or "振替を作れませんでした。"}, status=400)
                payload["makeup_lesson_id"] = created.id
            return Response(payload)
        if action_name == "reschedule":
            from .service_lesson_attendance import (
                _clock_time,
                move_makeup_lesson,
                reschedule_canceled_lesson,
            )

            makeup = request.data.get("makeup") or {}
            if isinstance(makeup, str) and makeup.strip():
                import json
                makeup = json.loads(makeup)
            try:
                makeup_day = date_cls.fromisoformat(makeup.get("date") or "")
                start = _clock_time(makeup.get("start_time"))
                end = _clock_time(makeup.get("end_time"))
                already = Lesson.objects.filter(
                    makeup_source=lesson,
                    replaces_on=day_value,
                ).exists()
                created = (
                    move_makeup_lesson(lesson, day_value, makeup_day, start, end)
                    if already
                    else reschedule_canceled_lesson(
                        lesson, day_value, makeup_day, start, end
                    )
                )
            except (KeyError, TypeError, ValueError) as exc:
                return Response({"detail": str(exc) or "振替を作れませんでした。"}, status=400)
            return Response({
                "makeup_lesson_id": created.id,
                "makeup_date": created.occurs_on.isoformat(),
                "canceled_date": day_value.isoformat(),
            })
        if action_name == "uncancel":
            uncancel_lesson_date(lesson, day_value)
            return Response(lesson_date_status(lesson, day_value))
        if action_name == "set_staff":
            payload, message = set_lesson_date_staff(
                lesson,
                day_value,
                request.data.get("instructor_ids") or [],
                request.data.get("note") or "",
            )
            if message:
                return Response({"detail": message}, status=400)
            return Response(payload)
        return Response({"detail": "操作を指定してください。"}, status=400)

    @action(detail=True, methods=["get"], url_path="date-overrides")
    def date_overrides(self, request, pk=None):
        from datetime import date as date_cls
        from .service_instructor_sessions import list_lesson_date_overrides

        lesson = self.get_object()
        if not has_permission(request.user, lesson.club, "lessons"):
            return Response({"detail": LESSON_PERMISSION_MESSAGE}, status=403)
        from_raw = (request.query_params.get("from") or "").strip()
        from_day = None
        if from_raw:
            try:
                from_day = date_cls.fromisoformat(from_raw)
            except ValueError:
                return Response({"detail": "日付が正しくありません。"}, status=400)
        return Response(list_lesson_date_overrides(lesson, from_day=from_day))

    @action(detail=True, methods=["get"], url_path="day-meetings")
    def day_meetings(self, request, pk=None):
        from datetime import date as date_cls
        from .service_lesson_attendance import meetings_on_day

        lesson = self.get_object()
        if not has_permission(request.user, lesson.club, "lessons"):
            return Response({"detail": LESSON_PERMISSION_MESSAGE}, status=403)
        raw = (request.query_params.get("date") or "").strip()
        try:
            day = date_cls.fromisoformat(raw)
        except ValueError:
            return Response({"detail": "日付が正しくありません。"}, status=400)
        return Response({"date": day.isoformat(), "meetings": meetings_on_day(lesson.club, day)})


class ParticipationViewSet(viewsets.ModelViewSet):
    queryset = Participation.objects.all()
    serializer_class = ParticipationSerializer

    @action(
        detail=False,
        methods=["get"],
        url_path=r"lesson/(?P<lesson_id>\d+)",
    )
    def by_lesson(self, request, lesson_id=None):
        if not request.user.is_authenticated:
            return Response(
                {"detail": "許可されていません"},
                status=status.HTTP_403_FORBIDDEN,
            )

        lesson = (
            Lesson.objects
            .select_related("club")
            .filter(id=lesson_id)
            .first()
        )
        if lesson is None:
            return Response(
                {"detail": "レッスンが存在しません"},
                status=status.HTTP_404_NOT_FOUND,
            )

        club = lesson.club
        allowed = has_permission(request.user, club, "lessons") or Member.objects.filter(
            club=club,
            is_instructor=True,
        ).filter(
            Q(user=request.user) | Q(owner=request.user),
        ).exists()
        if not allowed:
            return Response(
                {"detail": "許可されていません"},
                status=status.HTTP_403_FORBIDDEN,
            )

        from .level_progress import participation_rows_for_lesson

        return Response(participation_rows_for_lesson(lesson))

    def get_member_stats(self, member):
        participations = member.participations.all()

        total = (
            member.manual_total_participation
            + sum(p.total_count for p in participations)
        )

        monthly = sum(
            p.monthly_count for p in participations
        )

        return {
            "total_participation": total,
            "this_month_participation": monthly,
            "levels": member_levels_data(member),
        }

    @action(detail=False, methods=["post"], url_path="bulk-create")
    def bulk_create(self, request):
        with transaction.atomic():

            lesson_id = request.data.get("lesson")
            member_ids = request.data.get("members", [])

            if not lesson_id or not member_ids:
                return Response(
                    {"detail": "lessonとmembersは必須です"},
                    status=status.HTTP_400_BAD_REQUEST
                )

            lesson = (
                Lesson.objects.filter(id=lesson_id)
                .prefetch_related("level_systems")
                .first()
            )

            if not lesson:
                return Response(
                    {"detail": "レッスンが存在しません"},
                    status=status.HTTP_404_NOT_FOUND
                )

            # permission
            instructor_here = Member.objects.filter(
                club=lesson.club,
                is_instructor=True,
            ).filter(
                Q(user=request.user) | Q(owner=request.user),
            ).exists()
            if not has_permission(request.user, lesson.club, "lessons") and not instructor_here:
                return Response(
                    {"detail": "許可されていません"},
                    status=status.HTTP_403_FORBIDDEN
                )

            members = Member.objects.filter(
                id__in=member_ids,
                club=lesson.club,
            )
            expected_ids = set(lesson.expected_members.values_list("id", flat=True))
            if expected_ids:
                try:
                    requested = {int(value) for value in member_ids}
                except (TypeError, ValueError):
                    requested = set()
                if not requested.issubset(expected_ids):
                    return Response(
                        {"detail": "このレッスンの出席は、毎週来る会員だけです。"},
                        status=status.HTTP_400_BAD_REQUEST,
                    )

            if not members.exists():
                return Response(
                    {"detail": "メンバーが存在しません"},
                    status=status.HTTP_404_NOT_FOUND
                )

            today = timezone.localtime(timezone.now()).date()
            from .models import LessonAbsence
            from .service_lesson_attendance import attendance_day_block, models_lesson_or_day

            block = attendance_day_block(lesson, today)
            if block:
                return Response({"detail": block}, status=status.HTTP_400_BAD_REQUEST)
            if (
                LessonAbsence.objects.filter(date=today, member__in=members)
                .filter(models_lesson_or_day(lesson))
                .exists()
            ):
                return Response(
                    {"detail": "欠席の会員は出席にできません。"},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            leveled_up_members = []
            created_members = []

            updated_members = []

            for member in members:

                participation, created = Participation.objects.get_or_create(
                    member=member,
                    lesson=lesson,
                    defaults={
                        "total_count": 0,
                        "monthly_count": 0,
                    }
                )


                # already marked today
                if participation.last_participation_date == today:
                    stats = self.get_member_stats(member)

                    updated_members.append({
                        "id": member.id,
                        **stats,
                    })

                    continue

                participation.total_count += 1
                participation.monthly_count += 1
                participation.last_participation_date = today
                participation.save()

                created_members.append(member.id)
                leveled_up_members.extend(record_level_progress(member, lesson))

                stats = self.get_member_stats(member)

                updated_members.append({
                    "id": member.id,
                    **stats,
                })


            return Response(
                {
                    "created": created_members,
                    "level_ups": leveled_up_members,
                    "updated_members": updated_members,
                },
                status=status.HTTP_201_CREATED
            )


def _owner_club(request, subdomain):
    club = Club.objects.filter(is_deleted=False, subdomain=subdomain).first()
    if not club:
        return None, Response({"detail": "Not found"}, status=status.HTTP_404_NOT_FOUND)
    if not request.user.is_authenticated or club.owner_id != request.user.id:
        return None, Response({"detail": "許可なし"}, status=status.HTTP_403_FORBIDDEN)
    return club, None


def _course_position(raw):
    if raw in (None, ""):
        return 0
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise ValueError("表示順は0以上の数字にしてください。")
    if value < 0:
        raise ValueError("表示順は0以上の数字にしてください。")
    return value


def _new_catalog_picture_message(request, club_id, *, already_has_picture):
    if not request.FILES.get("picture"):
        return None
    return catalog_picture_block_message(club_id, already_has_picture=already_has_picture)


def _staff_club(request, subdomain, permission):
    from .manager_permissions import has_permission

    club = Club.objects.filter(is_deleted=False, subdomain=subdomain).first()
    if not club:
        return None, Response({"detail": "Not found"}, status=status.HTTP_404_NOT_FOUND)
    if not has_permission(request.user, club, permission):
        return None, Response({"detail": "許可なし"}, status=status.HTTP_403_FORBIDDEN)
    return club, None


def _form_flag(value):
    if isinstance(value, bool):
        return value
    return str(value or "").lower() in ("1", "true", "on", "yes")


def _save_stock_item(club, request, item):
    from .models import StockItem
    from .service_merch import MerchError, clean_item_fields

    name = request.data.get("name") or ""
    if not isinstance(name, str):
        name = str(name)
    name = name.strip()
    if not name:
        raise MerchError("商品名を入力してください。")
    if len(name) > 120:
        raise MerchError("商品名は120文字以内にしてください。")
    description = str(request.data.get("description") or "").strip()
    category = str(request.data.get("category") or "").strip()[:40]
    detail = str(request.data.get("detail") or "").strip()[:80]
    try:
        quantity = int(request.data.get("quantity") or 0)
        quantity_for_sale = int(request.data.get("quantity_for_sale") or 0)
    except (TypeError, ValueError):
        raise MerchError("数量は整数で入力してください。")
    raw_price = request.data.get("price")
    price = None if raw_price in (None, "") else raw_price
    audience = str(request.data.get("audience") or "").strip()
    payment = str(request.data.get("payment_options") or "").strip()
    visitor_auth = str(request.data.get("visitor_auth") or "").strip()
    price = clean_item_fields(
        quantity=quantity,
        quantity_for_sale=quantity_for_sale,
        price=price,
        audience=audience,
        payment_options=payment,
        visitor_auth=visitor_auth,
    )
    if item is None:
        item = StockItem(club=club)
    item.name = name
    item.description = description
    item.category = category
    item.detail = detail
    item.quantity = quantity
    item.quantity_for_sale = quantity_for_sale
    item.price = price
    item.audience = audience
    item.payment_options = payment
    item.visitor_auth = visitor_auth
    picture = request.FILES.get("picture")
    if picture:
        item.picture = picture
    elif _form_flag(request.data.get("clear_picture")):
        item.picture = None
    item.save()
    return item


def _parse_expense_fields(request, *, image_required):
    from datetime import date as date_cls

    if "entry_kind" in request.data:
        entry_kind = request.data.get("entry_kind") or "expense"
        if entry_kind not in ("expense", "income"):
            entry_kind = "expense"
    else:
        entry_kind = None
    image = request.FILES.get("image")
    if entry_kind == "income":
        image_required = False
    if image_required and not image:
        return None, Response(
            {"detail": "領収書の画像を選択してください。"},
            status=status.HTTP_400_BAD_REQUEST,
        )
    if image:
        content_type = (getattr(image, "content_type", "") or "").lower()
        if content_type and not content_type.startswith("image/"):
            return None, Response(
                {"detail": "画像ファイルを選択してください。"},
                status=status.HTTP_400_BAD_REQUEST,
            )

    raw_date = request.data.get("purchased_on") or ""
    if not isinstance(raw_date, str):
        raw_date = str(raw_date)
    try:
        purchased_on = date_cls.fromisoformat(raw_date.strip())
    except (TypeError, ValueError):
        return None, Response(
            {"detail": "購入日を入力してください。"},
            status=status.HTTP_400_BAD_REQUEST,
        )

    title = request.data.get("title") or ""
    if not isinstance(title, str):
        title = str(title)
    title = title.strip()
    if len(title) > 200:
        return None, Response(
            {"detail": "タイトルは200文字以内にしてください。"},
            status=status.HTTP_400_BAD_REQUEST,
        )

    description = request.data.get("description") or ""
    if not isinstance(description, str):
        description = str(description)
    description = description.strip()

    raw_amount = request.data.get("amount")
    if raw_amount in (None, ""):
        return None, Response(
            {"detail": "金額を入力してください。"},
            status=status.HTTP_400_BAD_REQUEST,
        )
    try:
        amount = int(str(raw_amount).strip())
    except (TypeError, ValueError):
        amount = -1
    if amount < 0:
        return None, Response(
            {"detail": "金額は0以上の整数で入力してください。"},
            status=status.HTTP_400_BAD_REQUEST,
        )

    return {
        "image": image,
        "purchased_on": purchased_on,
        "title": title,
        "description": description,
        "amount": amount,
        "entry_kind": entry_kind,
    }, None


def _apply_expense_fields(receipt, fields):
    from django.core.exceptions import ValidationError as DjangoValidationError

    image = fields["image"]
    old_name = ""
    if receipt.pk and receipt.image:
        old_name = receipt.image.name or ""
    if image and hasattr(image, "seek"):
        image.seek(0)
    receipt.purchased_on = fields["purchased_on"]
    receipt.title = fields["title"]
    receipt.description = fields["description"]
    receipt.amount = fields["amount"]
    if fields.get("entry_kind"):
        receipt.entry_kind = fields["entry_kind"]
    if image:
        receipt.image = image
        try:
            receipt.full_clean()
        except DjangoValidationError:
            return Response(
                {"detail": "この画像は保存できません。JPEGまたはPNGを選んでください。"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if hasattr(image, "seek"):
            image.seek(0)
    receipt.save()
    if image and old_name and old_name != receipt.image.name:
        try:
            receipt.image.storage.delete(old_name)
        except Exception:
            logging.getLogger(__name__).exception(
                "Failed to delete replaced expense image %s",
                old_name,
            )
    return None


def _expense_months(club):
    from .serializers import ExpenseReceiptSerializer

    months = []
    current = None
    for receipt in club.expense_receipts.all():
        year = receipt.purchased_on.year
        month = receipt.purchased_on.month
        if current is None or current["year"] != year or current["month"] != month:
            current = {
                "year": year,
                "month": month,
                "total_yen": 0,
                "receipt_count": 0,
                "receipts": [],
            }
            months.append(current)
        current["receipt_count"] += 1
        if receipt.amount is not None and receipt.entry_kind != "income":
            current["total_yen"] += receipt.amount
        current["receipts"].append(
            ExpenseReceiptSerializer(receipt).data
        )
    return months


class LevelSystemViewSet(viewsets.ModelViewSet):
    serializer_class = LevelSystemSerializer

    def get_queryset(self):
        user = self.request.user
        if not user.is_authenticated:
            return LevelSystem.objects.none()
        return (
            LevelSystem.objects.filter(club__is_deleted=False)
            .filter(
                Q(club__owner=user)
                | Q(club__members__user=user, club__members__is_manager=True)
            )
            .distinct()
            .prefetch_related("lessons")
        )

    def _club_for_write(self, request, instance=None):
        if instance is not None:
            club = instance.club
        else:
            club = Club.objects.filter(
                id=request.data.get("club"),
                is_deleted=False,
            ).first()
        if club is None or not has_permission(request.user, club, "site"):
            return None
        return club

    def create(self, request, *args, **kwargs):
        club = self._club_for_write(request)
        if club is None:
            return Response(
                {"detail": "許可されていません"},
                status=status.HTTP_403_FORBIDDEN,
            )
        serializer = self.get_serializer(
            data=request.data,
            context={**self.get_serializer_context(), "club": club},
        )
        serializer.is_valid(raise_exception=True)
        serializer.save(club=club)
        return Response(serializer.data, status=status.HTTP_201_CREATED)

    def update(self, request, *args, **kwargs):
        instance = self.get_object()
        if self._club_for_write(request, instance) is None:
            return Response(
                {"detail": "許可されていません"},
                status=status.HTTP_403_FORBIDDEN,
            )
        return super().update(request, *args, **kwargs)

    def partial_update(self, request, *args, **kwargs):
        kwargs["partial"] = True
        return self.update(request, *args, **kwargs)

    def destroy(self, request, *args, **kwargs):
        instance = self.get_object()
        if self._club_for_write(request, instance) is None:
            return Response(
                {"detail": "許可されていません"},
                status=status.HTTP_403_FORBIDDEN,
            )
        return super().destroy(request, *args, **kwargs)

    @action(detail=True, methods=["post"], url_path="level-up")
    def level_up(self, request, pk=None):
        from .level_progress import promote_member_levels

        system = self.get_object()
        if not has_permission(request.user, system.club, "members"):
            return Response(
                {"detail": "許可されていません"},
                status=status.HTTP_403_FORBIDDEN,
            )
        member_ids = request.data.get("member_ids")
        if not isinstance(member_ids, list) or not member_ids:
            return Response(
                {"detail": "会員を選んでください。"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        updated = promote_member_levels(system, member_ids)
        return Response({"levels": updated})

    @action(detail=True, methods=["post"], url_path="add-level")
    def add_level(self, request, pk=None):
        from .level_progress import grant_member_levels

        system = self.get_object()
        if not has_permission(request.user, system.club, "members"):
            return Response(
                {"detail": "許可されていません"},
                status=status.HTTP_403_FORBIDDEN,
            )
        member_ids = request.data.get("member_ids")
        if not isinstance(member_ids, list) or not member_ids:
            return Response(
                {"detail": "会員を選んでください。"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        created = grant_member_levels(system, member_ids)
        return Response({"levels": created})


class ClubViewSet(viewsets.ModelViewSet):
    serializer_class = ClubSerializer
    queryset = Club.objects.all()

    def perform_update(self, serializer):
        club = serializer.instance
        user = self.request.user
        if club.owner_id != getattr(user, "id", None):
            if not has_permission(user, club, "site") and not has_permission(user, club, "plans"):
                raise serializers.ValidationError({"detail": "許可なし"})
            owner_only = {
                "subscription_active",
                "subscription_cancel_at_period_end",
                "subscription_current_period_end",
                "stripe_charges_enabled",
                "stripe_payouts_enabled",
                "stripe_onboarding_completed",
                "stripe_details_submitted",
                "stripe_account_id",
                "stripe_subscription_id",
                "expiration_date",
                "joining_fee",
                "owner",
                "join_picture_mode",
                "join_picture_min_age",
                "join_terms",
            }
            plan_fields = {
                "subscription_mode",
                "stripe_anchor_date",
                "trials_disabled",
                "visitor_reservations_disabled",
                "visitor_booking_confirm",
                "visitor_booking_auth",
                "member_reservations_disabled",
            }
            for field in owner_only:
                serializer.validated_data.pop(field, None)
            if not has_permission(user, club, "plans"):
                for field in plan_fields:
                    serializer.validated_data.pop(field, None)
            if not has_permission(user, club, "site"):
                kept = owner_only | plan_fields
                for field in list(serializer.validated_data):
                    if field not in kept:
                        serializer.validated_data.pop(field, None)
        serializer.save()

    def get_queryset(self):
        return self._club_queryset(boards=False)

    def _near_lesson_staff_prefetches(self):
        from .service_instructor_sessions import NEAR_SUBSTITUTION_DAYS

        start = timezone.localdate()
        end = start + timedelta(days=NEAR_SUBSTITUTION_DAYS)
        return [
            Prefetch(
                "date_staffs",
                queryset=LessonDateStaff.objects.filter(
                    date__gte=start,
                    date__lte=end,
                )
                .prefetch_related(
                    Prefetch(
                        "members",
                        queryset=LessonDateStaffMember.objects.select_related(
                            "instructor"
                        ).order_by("position", "id"),
                    )
                )
                .order_by("date", "id"),
                to_attr="near_date_staffs",
            ),
            Prefetch(
                "date_cancels",
                queryset=LessonDateCancel.objects.filter(
                    date__gte=start,
                    date__lte=end,
                ),
                to_attr="near_date_cancels",
            ),
            Prefetch(
                "makeup_lessons",
                queryset=Lesson.objects.filter(replaces_on__isnull=False),
                to_attr="linked_makeups",
            ),
            Prefetch(
                "date_cancels",
                queryset=LessonDateCancel.objects.filter(
                    date__gte=start,
                    date__lte=start + timedelta(days=400),
                ).order_by("date"),
                to_attr="bookable_date_cancels",
            ),
        ]

    def _club_queryset(self, *, boards):
        from .service_event_read import event_draw_prefetches, event_reservation_prefetch

        event_lookups = (
            [
                "events__test",
                event_reservation_prefetch(),
                *event_draw_prefetches(),
            ]
            if boards
            else [
                "events__test",
                "events__competition",
                "events__duel",
                "events__tournament",
                "events__team_battle",
                "events__team_tournament",
                event_reservation_prefetch(),
            ]
        )
        return (
            Club.objects.filter(is_deleted=False)
            .prefetch_related(
                self._members_prefetch(),

                Prefetch(
                    "lessons",
                    queryset=Lesson.objects.annotate(
                        annotated_total_participation=Coalesce(
                            Sum("participations__total_count"),
                            Value(0),
                            output_field=IntegerField(),
                        ),
                        annotated_monthly_participation=Coalesce(
                            Sum("participations__monthly_count"),
                            Value(0),
                            output_field=IntegerField(),
                        ),
                    ).prefetch_related(
                        *self._near_lesson_staff_prefetches(),
                    ),
                ),
                "events__prices",
                "events__prices__divisions",
                "events__prices__brackets",
                "events__prices__addons",
                "events__addons",
                *event_lookups,
                "slate_images",
                "level_systems__lessons",
                Prefetch(
                    "join_requests",
                    queryset=JoinRequest.objects.prefetch_related(
                        "levels__level_system",
                    ).order_by("-created_at"),
                ),
                "membership_plans",
            )
        )

    def _members_prefetch(self):
        return Prefetch(
            "members",
            queryset=Member.objects.prefetch_related(
                Prefetch(
                    "subscription_items",
                    queryset=SubscriptionItem.objects
                    .select_related("subscription", "plan", "source_item")
                    .prefetch_related("replacement_for").filter(
                        Q(deleted_at__isnull=True) |
                        Q(deleted_at__isnull=False, access_until__gt=now()),
                        subscription__status__in=["active", "trialing", "pending"],
                    ),
                ),
                "levels__level_system",
                "worker_profile__courses",
                Prefetch(
                    "ticket_grants",
                    queryset=(
                        TicketGrant.objects
                        .select_related("ticket_type")
                        .prefetch_related(
                            "ticket_type__eligible_plans",
                            "usages",
                        )
                    ),
                ),
                Prefetch(
                    "ticket_purchases",
                    queryset=(
                        TicketPurchase.objects
                        .filter(payment_method="cash", status="pending")
                        .select_related("package__ticket_type")
                    ),
                ),
            ),
        )

    @action(detail=False, methods=["get"], url_path="by-subdomain/(?P<subdomain>[^/.]+)")
    def by_subdomain(self, request, subdomain=None):
        club = self.get_queryset().filter(subdomain=subdomain).first()
        if not club:
            return Response({"detail": "Not found"}, status=status.HTTP_404_NOT_FOUND)

        serializer = self.get_serializer(club, context={"request": request})
        return Response(serializer.data)

    @action(detail=False, methods=["get"], url_path="by-host")
    def by_host(self, request):
        host = (request.query_params.get("host") or "").strip().lower().rstrip(".")
        club = self.get_queryset().filter(
            custom_domain=host,
            custom_domain_status="active",
        ).first()
        if not club:
            return Response({"detail": "Not found"}, status=status.HTTP_404_NOT_FOUND)
        serializer = self.get_serializer(club, context={"request": request})
        return Response(serializer.data)

    @action(detail=True, methods=["get"], url_path="news")
    def news(self, request, pk=None):
        return Response(club_news_payload(self.get_object(), request))

    @action(detail=False, methods=["get"], url_path="sites")
    def sites(self, request):
        if not request.user.is_authenticated:
            return Response([])
        rows = (
            Club.objects.filter(owner=request.user)
            .exclude(subdomain__isnull=True)
            .exclude(subdomain="")
            .order_by("subdomain")
            .values("subdomain", "custom_domain", "stripe_subscription_id", "subscription_active")
        )
        return Response([
            {
                "subdomain": row["subdomain"],
                "custom_domain": (row["custom_domain"] or "").strip(),
                "subscribed": bool((row["stripe_subscription_id"] or "").strip()) and bool(row["subscription_active"]),
            }
            for row in rows
        ])

    def _owned_club(self, request, subdomain):
        if not request.user.is_authenticated:
            return None, Response(
                {"error": "この操作はオーナーだけが行えます。"},
                status=status.HTTP_403_FORBIDDEN,
            )
        club = self.get_queryset().filter(subdomain=subdomain).first()
        if not club:
            return None, Response({"detail": "Not found"}, status=status.HTTP_404_NOT_FOUND)
        if club.owner_id != request.user.id:
            return None, Response(
                {"error": "この操作はオーナーだけが行えます。"},
                status=status.HTTP_403_FORBIDDEN,
            )
        return club, None

    def _domain_payload(self, club, message):
        from django.conf import settings
        return {
            "custom_domain": club.custom_domain,
            "custom_domain_status": club.custom_domain_status,
            "custom_domain_target": getattr(settings, "CUSTOM_DOMAIN_TARGET_IP", "13.158.230.76"),
            "message": message,
        }

    @action(
        detail=False,
        methods=["post", "delete"],
        url_path=r"by-subdomain/(?P<subdomain>[^/.]+)/custom-domain",
    )
    def custom_domain(self, request, subdomain=None):
        from .service_custom_domain import CustomDomainError, assign_domain, clear_domain

        club, error = self._owned_club(request, subdomain)
        if error:
            return error
        if request.method == "DELETE":
            try:
                clear_domain(club)
            except CustomDomainError as exc:
                return Response({"error": exc.message}, status=status.HTTP_400_BAD_REQUEST)
            return Response(self._domain_payload(club, "独自ドメインを解除しました。"))
        try:
            domain = assign_domain(club, request.data.get("domain"))
        except CustomDomainError as exc:
            return Response({"error": exc.message}, status=status.HTTP_400_BAD_REQUEST)
        ip = self._domain_payload(club, "")["custom_domain_target"]
        return Response(self._domain_payload(
            club,
            f"{domain} を保存しました。Aレコードを {ip} に向けてください。DNSの反映には時間がかかることがあります。",
        ))

    @action(
        detail=False,
        methods=["post"],
        url_path=r"by-subdomain/(?P<subdomain>[^/.]+)/custom-domain/check",
    )
    def custom_domain_check(self, request, subdomain=None):
        from .service_custom_domain import CustomDomainError, check_domain

        club, error = self._owned_club(request, subdomain)
        if error:
            return error
        try:
            domain = check_domain(club)
        except CustomDomainError as exc:
            return Response({"error": exc.message}, status=status.HTTP_400_BAD_REQUEST)
        return Response(self._domain_payload(
            club,
            f"{domain} のDNSは確認できました。1時間以内に公開し、準備ができたらメールでお知らせします。",
        ))

    @action(
        detail=False,
        methods=["get"],
        url_path=r"by-subdomain/(?P<subdomain>[^/.]+)/events",
    )
    def event_boards(self, request, subdomain=None):
        from .serializers import EventBoardsSerializer, visible_club_events

        club = self._club_queryset(boards=True).filter(subdomain=subdomain).first()
        if not club:
            return Response({"detail": "Not found"}, status=status.HTTP_404_NOT_FOUND)

        visible = visible_club_events(club, request)
        for event in visible:
            event._draw_prefetched = True
        return Response({
            "events": EventBoardsSerializer(
                visible,
                many=True,
                context={"request": request, "include_event_boards": True},
            ).data,
        })

    @action(
        detail=False,
        methods=["get"],
        url_path=r"by-subdomain/(?P<subdomain>[^/.]+)/members",
    )
    def club_members(self, request, subdomain=None):
        from .serializers import MemberSerializer, other_owned_club_subdomains_map
        from .service_platform_subscription import estimate_platform_bill_for_owner

        club = (
            Club.objects.filter(is_deleted=False, subdomain=subdomain)
            .prefetch_related(self._members_prefetch())
            .first()
        )
        if not club:
            return Response({"detail": "Not found"}, status=status.HTTP_404_NOT_FOUND)
        if not request.user.is_authenticated:
            return Response({"detail": "許可なし"}, status=status.HTTP_403_FORBIDDEN)
        is_owner = club.owner_id == request.user.id
        can_take_attendance = is_owner or has_permission(request.user, club, "lessons") or has_permission(request.user, club, "members") or Member.objects.filter(
            club=club,
            is_instructor=True,
        ).filter(
            Q(user=request.user) | Q(owner=request.user),
        ).exists()
        if not can_take_attendance:
            return Response({"detail": "許可なし"}, status=status.HTTP_403_FORBIDDEN)

        members = list(club.members.all())
        payload = {
            "members": MemberSerializer(
                members,
                many=True,
                context={
                    "request": request,
                    "viewer_is_manager": False,
                    "other_owned_club_subdomains": other_owned_club_subdomains_map(
                        club,
                        members,
                    ),
                },
            ).data,
        }
        if is_owner:
            payload["platform_bill"] = estimate_platform_bill_for_owner(request.user)
        return Response(payload)

    @action(
        detail=False,
        methods=["get"],
        url_path=r"by-subdomain/(?P<subdomain>[^/.]+)/platform-billing",
    )
    def platform_billing(self, request, subdomain=None):
        from .serializers import PlatformBillingCashInvoiceSerializer
        from .service_platform_subscription import platform_billing_detail_for_owner

        club = Club.objects.filter(is_deleted=False, subdomain=subdomain).first()
        if not club:
            return Response({"detail": "Not found"}, status=status.HTTP_404_NOT_FOUND)
        if not request.user.is_authenticated or club.owner_id != request.user.id:
            return Response({"detail": "許可なし"}, status=status.HTTP_403_FORBIDDEN)

        detail = platform_billing_detail_for_owner(request.user)
        return Response({
            "platform_bill": detail["platform_bill"],
            "members": detail["members"],
            "clubs": detail["clubs"],
            "cash_source_year": detail.get("cash_source_year"),
            "cash_source_month": detail.get("cash_source_month"),
            "uses_current_month_cash": detail.get("uses_current_month_cash", False),
            "cash_invoices": PlatformBillingCashInvoiceSerializer(
                detail["cash_invoices"],
                many=True,
            ).data,
            "cash_expected": detail["cash_expected"],
            "cash_reservations": detail.get("cash_reservations") or [],
        })

    @action(
        detail=False,
        methods=["get"],
        url_path=r"by-subdomain/(?P<subdomain>[^/.]+)/platform-billing-history",
    )
    def platform_billing_history(self, request, subdomain=None):
        from .service_platform_billing_history import (
            platform_billing_history_entry_for_owner,
            platform_billing_history_for_owner,
        )

        club = Club.objects.filter(is_deleted=False, subdomain=subdomain).first()
        if not club:
            return Response({"detail": "Not found"}, status=status.HTTP_404_NOT_FOUND)
        if not request.user.is_authenticated or club.owner_id != request.user.id:
            return Response({"detail": "許可なし"}, status=status.HTTP_403_FORBIDDEN)

        invoice_id = request.query_params.get("invoice_id")
        if invoice_id:
            want_stripe_fees = request.query_params.get("stripe_fees") in (
                "1",
                "true",
                "True",
            )
            entry = platform_billing_history_entry_for_owner(
                request.user,
                invoice_id,
                include_stripe_processing=want_stripe_fees,
            )
            if not entry:
                return Response(
                    {"detail": "Not found"},
                    status=status.HTTP_404_NOT_FOUND,
                )
            return Response({"entry": entry})

        return Response(platform_billing_history_for_owner(request.user))

    @action(
        detail=False,
        methods=["get"],
        url_path=r"by-subdomain/(?P<subdomain>[^/.]+)/member-income",
    )
    def member_income(self, request, subdomain=None):
        from .serializers import MemberIncomeInvoiceSerializer
        from .service_member_income import member_income_index, member_income_month

        club, error = _staff_club(request, subdomain, "income")
        if error:
            return error

        year = request.query_params.get("year")
        month = request.query_params.get("month")
        if year or month:
            try:
                year_n = int(year)
                month_n = int(month)
            except (TypeError, ValueError):
                return Response(
                    {"detail": "year と month が必要です。"},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if month_n < 1 or month_n > 12:
                return Response(
                    {"detail": "month が不正です。"},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            detail = member_income_month(club, request.user, year_n, month_n)
            return Response({
                "year": detail["year"],
                "month": detail["month"],
                "invoice_count": detail["invoice_count"],
                "reservation_count": detail["reservation_count"],
                "invoice_total_yen": detail["invoice_total_yen"],
                "reservation_total_yen": detail["reservation_total_yen"],
                "total_yen": detail["total_yen"],
                "is_current": detail["is_current"],
                "platform_fee_yen": detail["platform_fee_yen"],
                "expense_total_yen": detail["expense_total_yen"],
                "teacher_pay_yen": detail["teacher_pay_yen"],
                "remainder_yen": detail["remainder_yen"],
                "account": detail["account"],
                "invoices": MemberIncomeInvoiceSerializer(
                    detail["invoices"],
                    many=True,
                ).data,
                "reservations": detail["reservations"],
            })

        return Response({"entries": member_income_index(club)})

    @action(
        detail=False,
        methods=["get", "post"],
        url_path=r"by-subdomain/(?P<subdomain>[^/.]+)/expenses",
    )
    def expenses(self, request, subdomain=None):
        from .serializers import ExpenseReceiptSerializer

        club, error = _staff_club(request, subdomain, "expenses")
        if error:
            return error

        if request.method == "GET":
            return Response({"months": _expense_months(club)})

        fields, error = _parse_expense_fields(request, image_required=False)
        if error:
            return error
        receipt = ExpenseReceipt(club=club)
        error = _apply_expense_fields(receipt, fields)
        if error:
            return error
        return Response(
            ExpenseReceiptSerializer(receipt, context={"request": request}).data,
            status=status.HTTP_201_CREATED,
        )

    @action(
        detail=False,
        methods=["patch", "delete"],
        url_path=r"by-subdomain/(?P<subdomain>[^/.]+)/expenses/(?P<receipt_id>\d+)",
    )
    def expense_record(self, request, subdomain=None, receipt_id=None):
        from .serializers import ExpenseReceiptSerializer

        club, error = _staff_club(request, subdomain, "expenses")
        if error:
            return error
        receipt = ExpenseReceipt.objects.filter(club=club, id=receipt_id).first()
        if not receipt:
            return Response({"detail": "Not found"}, status=status.HTTP_404_NOT_FOUND)

        if request.method == "DELETE":
            image = receipt.image
            stored_name = image.name if image else ""
            storage = image.storage if image else None
            receipt.delete()
            if storage and stored_name:
                try:
                    storage.delete(stored_name)
                except Exception:
                    logging.getLogger(__name__).exception(
                        "Failed to delete expense image %s",
                        stored_name,
                    )
            return Response(status=status.HTTP_204_NO_CONTENT)

        fields, error = _parse_expense_fields(request, image_required=False)
        if error:
            return error
        error = _apply_expense_fields(receipt, fields)
        if error:
            return error
        return Response(
            ExpenseReceiptSerializer(receipt, context={"request": request}).data
        )

    @action(
        detail=False,
        methods=["get", "post"],
        url_path=r"by-subdomain/(?P<subdomain>[^/.]+)/stock",
    )
    def stock(self, request, subdomain=None):
        from .models import StockItem
        from .service_merch import MerchError, clean_item_fields, staff_item

        club, error = _staff_club(request, subdomain, "stock")
        if error:
            return error
        if request.method == "GET":
            items = StockItem.objects.filter(club=club)
            return Response({
                "show_merch": club.show_merch,
                "merch_audience": club.merch_audience,
                "merch_payment_options": club.merch_payment_options,
                "merch_visitor_auth": club.merch_visitor_auth or "guest",
                "stripe_connected": bool(club.stripe_account_id),
                "items": [staff_item(item) for item in items],
            })
        if request.data.get("settings"):
            audience = request.data.get("merch_audience") or "both"
            payment = request.data.get("merch_payment_options") or "stripe"
            visitor_auth = request.data.get("merch_visitor_auth") or "guest"
            if (
                audience not in ("both", "members", "visitors")
                or payment not in ("stripe", "cash", "both")
                or visitor_auth not in ("guest", "login_required")
            ):
                return Response({"detail": "設定が正しくありません。"}, status=status.HTTP_400_BAD_REQUEST)
            if not club.stripe_account_id and payment != "cash":
                payment = "cash"
            club.show_merch = _form_flag(request.data.get("show_merch"))
            club.merch_audience = audience
            club.merch_payment_options = payment
            club.merch_visitor_auth = visitor_auth
            club.save(update_fields=["show_merch", "merch_audience", "merch_payment_options", "merch_visitor_auth"])
            return Response({
                "show_merch": club.show_merch,
                "merch_audience": club.merch_audience,
                "merch_payment_options": club.merch_payment_options,
                "merch_visitor_auth": club.merch_visitor_auth,
            })
        try:
            item = _save_stock_item(club, request, None)
        except MerchError as exc:
            return Response({"detail": exc.message}, status=exc.status)
        return Response(staff_item(item), status=status.HTTP_201_CREATED)

    @action(
        detail=False,
        methods=["patch", "delete"],
        url_path=r"by-subdomain/(?P<subdomain>[^/.]+)/stock/(?P<item_id>\d+)",
    )
    def stock_item(self, request, subdomain=None, item_id=None):
        from .models import StockItem
        from .service_merch import MerchError, staff_item

        club, error = _staff_club(request, subdomain, "stock")
        if error:
            return error
        item = StockItem.objects.filter(club=club, id=item_id).first()
        if item is None:
            return Response({"detail": "商品が見つかりません。"}, status=status.HTTP_404_NOT_FOUND)
        if request.method == "DELETE":
            item.delete()
            return Response(status=status.HTTP_204_NO_CONTENT)
        try:
            item = _save_stock_item(club, request, item)
        except MerchError as exc:
            return Response({"detail": exc.message}, status=exc.status)
        return Response(staff_item(item))

    @action(
        detail=False,
        methods=["get"],
        url_path=r"by-subdomain/(?P<subdomain>[^/.]+)/stock/orders/months",
    )
    def stock_order_months(self, request, subdomain=None):
        from .service_merch import MerchError, merch_order_months

        club, error = _staff_club(request, subdomain, "stock")
        if error:
            return error
        try:
            payload = merch_order_months(club, request.query_params.get("kind") or "")
        except MerchError as exc:
            return Response({"detail": exc.message}, status=exc.status)
        return Response(payload)

    @action(
        detail=False,
        methods=["get"],
        url_path=r"by-subdomain/(?P<subdomain>[^/.]+)/stock/orders",
    )
    def stock_orders(self, request, subdomain=None):
        from .service_merch import MerchError, merch_orders_month

        club, error = _staff_club(request, subdomain, "stock")
        if error:
            return error
        try:
            payload = merch_orders_month(
                club,
                request.query_params.get("kind") or "",
                request.query_params.get("year"),
                request.query_params.get("month"),
                user=request.user,
            )
        except MerchError as exc:
            return Response({"detail": exc.message}, status=exc.status)
        return Response(payload)

    @action(
        detail=False,
        methods=["get"],
        url_path=r"by-subdomain/(?P<subdomain>[^/.]+)/merch",
    )
    def merch_catalog(self, request, subdomain=None):
        from .models import StockItem
        from .service_merch import public_item

        club = Club.objects.filter(is_deleted=False, subdomain=subdomain).first()
        if club is None:
            return Response({"detail": "Not found"}, status=status.HTTP_404_NOT_FOUND)
        items = []
        staff_preview = has_permission(request.user, club, "site")
        if club.show_merch or staff_preview:
            items = [
                row for row in (
                    public_item(item) for item in StockItem.objects.filter(club=club)
                )
                if row["for_sale"]
            ]
        return Response({"show_merch": club.show_merch, "items": items})

    @action(
        detail=False,
        methods=["get"],
        url_path=r"by-subdomain/(?P<subdomain>[^/.]+)/merch/mine",
    )
    def merch_mine(self, request, subdomain=None):
        from .service_merch import MerchError, my_merch_orders

        club = Club.objects.filter(is_deleted=False, subdomain=subdomain).first()
        if club is None:
            return Response({"detail": "Not found"}, status=status.HTTP_404_NOT_FOUND)
        try:
            payload = my_merch_orders(club, request.user)
        except MerchError as exc:
            return Response({"detail": exc.message}, status=exc.status)
        return Response(payload)

    @action(
        detail=False,
        methods=["get"],
        url_path=r"by-subdomain/(?P<subdomain>[^/.]+)/saved-card",
    )
    def saved_card(self, request, subdomain=None):
        """The logged-in user's default card here, for the "pay now" label."""
        from .stripe_service import default_saved_card

        club = Club.objects.filter(is_deleted=False, subdomain=subdomain).first()
        if club is None:
            return Response({"detail": "Not found"}, status=status.HTTP_404_NOT_FOUND)

        card = default_saved_card(request.user, club)
        return Response({
            "card": (
                {"brand": card["brand"], "last4": card["last4"]}
                if card
                else None
            )
        })

    @action(
        detail=False,
        methods=["post"],
        url_path=r"by-subdomain/(?P<subdomain>[^/.]+)/merch/buy",
    )
    def merch_buy(self, request, subdomain=None):
        from .service_merch import MerchError, place_order

        club = Club.objects.filter(is_deleted=False, subdomain=subdomain).first()
        if club is None:
            return Response({"detail": "Not found"}, status=status.HTTP_404_NOT_FOUND)
        try:
            payload = place_order(
                club=club,
                item_id=request.data.get("item_id"),
                quantity=request.data.get("quantity") or 1,
                method=(request.data.get("payment_method") or "stripe"),
                user=request.user,
                full_name=request.data.get("full_name") or "",
                email=request.data.get("email") or "",
                origin=request.data.get("origin") or "",
            )
        except MerchError as exc:
            return Response({"detail": exc.message}, status=exc.status)
        return Response(payload)

    @action(
        detail=False,
        methods=["post"],
        url_path=r"by-subdomain/(?P<subdomain>[^/.]+)/merch/orders/(?P<order_id>\d+)",
    )
    def merch_order_action(self, request, subdomain=None, order_id=None):
        from .service_merch import (
            MerchError,
            receive_cash_order,
            refund_merch_order,
            void_cash_order,
        )

        club, error = _staff_club(request, subdomain, "stock")
        if error:
            return error
        action_name = (request.data.get("action") or "").strip()
        try:
            if action_name == "refund":
                payload = refund_merch_order(order_id=order_id, user=request.user)
            elif action_name == "void":
                payload = void_cash_order(order_id=order_id, user=request.user)
            elif action_name == "receive":
                payload = receive_cash_order(order_id=order_id, user=request.user)
            else:
                return Response({"detail": "操作を指定してください。"}, status=status.HTTP_400_BAD_REQUEST)
        except MerchError as exc:
            return Response({"detail": exc.message}, status=exc.status)
        return Response(payload)

    @action(
        detail=False,
        methods=["get"],
        url_path=r"by-subdomain/(?P<subdomain>[^/.]+)/teacher-pay",
    )
    def teacher_pay(self, request, subdomain=None):
        from .service_instructor_pay import teacher_pay_overview

        club, error = _staff_club(request, subdomain, "teacher_pay")
        if error:
            return error
        return Response(teacher_pay_overview(club))

    @action(
        detail=False,
        methods=["post"],
        url_path=r"by-subdomain/(?P<subdomain>[^/.]+)/instructor-pays",
    )
    def instructor_pays(self, request, subdomain=None):
        from .service_instructor_pay import save_instructor_pay

        club, error = _staff_club(request, subdomain, "teacher_pay")
        if error:
            return error
        payload, message = save_instructor_pay(club, request.data, request.user)
        if message:
            return Response({"detail": message}, status=status.HTTP_400_BAD_REQUEST)
        return Response(payload)

    @action(
        detail=False,
        methods=["post"],
        url_path=r"by-subdomain/(?P<subdomain>[^/.]+)/teacher-invoices",
    )
    def teacher_invoices(self, request, subdomain=None):
        from .service_instructor_pay import create_teacher_invoice

        club, error = _staff_club(request, subdomain, "teacher_pay")
        if error:
            return error
        payload, message = create_teacher_invoice(club, request.data, request.user)
        if message:
            return Response({"detail": message}, status=status.HTTP_400_BAD_REQUEST)
        return Response(payload, status=status.HTTP_201_CREATED)

    @action(
        detail=False,
        methods=["patch", "delete"],
        url_path=r"by-subdomain/(?P<subdomain>[^/.]+)/teacher-invoices/(?P<invoice_id>\d+)",
    )
    def teacher_invoice_record(self, request, subdomain=None, invoice_id=None):
        from .service_instructor_pay import delete_teacher_invoice, update_teacher_invoice

        club, error = _staff_club(request, subdomain, "teacher_pay")
        if error:
            return error
        if request.method == "DELETE":
            deleted, message = delete_teacher_invoice(club, invoice_id, request.user)
            if message:
                return Response({"detail": message}, status=status.HTTP_400_BAD_REQUEST)
            if not deleted:
                return Response({"detail": "Not found"}, status=status.HTTP_404_NOT_FOUND)
            return Response(status=status.HTTP_204_NO_CONTENT)
        payload, message = update_teacher_invoice(club, invoice_id, request.data, request.user)
        if payload is None and message is None:
            return Response({"detail": "Not found"}, status=status.HTTP_404_NOT_FOUND)
        if message:
            return Response({"detail": message}, status=status.HTTP_400_BAD_REQUEST)
        return Response(payload)

    @action(
        detail=False,
        methods=["get"],
        url_path=r"by-subdomain/(?P<subdomain>[^/.]+)/upcoming-cancels",
    )
    def upcoming_cancels(self, request, subdomain=None):
        from .service_instructor_sessions import list_upcoming_cancels

        club = Club.objects.filter(subdomain=subdomain, is_deleted=False).first()
        if not club:
            return Response({"detail": "Not found"}, status=status.HTTP_404_NOT_FOUND)
        try:
            days = int(request.query_params.get("days") or 30)
        except (TypeError, ValueError):
            days = 30
        days = max(1, min(days, 400))
        return Response(list_upcoming_cancels(club, days=days))

    @action(
        detail=False,
        methods=["get"],
        url_path=r"by-subdomain/(?P<subdomain>[^/.]+)/instructors/(?P<instructor_id>\d+)/week",
    )
    def instructor_week(self, request, subdomain=None, instructor_id=None):
        from datetime import date as date_cls, timedelta

        from .service_instructor_sessions import instructor_week_entries

        club = Club.objects.filter(subdomain=subdomain, is_deleted=False).first()
        if not club:
            return Response({"detail": "Not found"}, status=status.HTTP_404_NOT_FOUND)
        member = club.members.filter(
            id=instructor_id, is_instructor=True
        ).first()
        if not member:
            return Response({"detail": "Not found"}, status=status.HTTP_404_NOT_FOUND)
        user = request.user
        owns = (
            user.is_authenticated
            and (
                member.owner_id == user.id
                or member.user_id == user.id
                or club.owner_id == user.id
                or has_permission(user, club, "lessons")
            )
        )
        if not owns:
            return Response({"detail": "許可なし"}, status=403)
        raw = (request.query_params.get("week_start") or "").strip()
        if raw:
            try:
                week_start = date_cls.fromisoformat(raw)
            except ValueError:
                return Response({"detail": "日付が正しくありません。"}, status=400)
        else:
            today = timezone.localdate()
            week_start = today - timedelta(days=today.weekday())
        return Response(instructor_week_entries(club, member, week_start))

    @action(
        detail=False,
        methods=["get"],
        url_path=r"by-subdomain/(?P<subdomain>[^/.]+)/instructors/(?P<instructor_id>\d+)/sessions",
    )
    def instructor_sessions(self, request, subdomain=None, instructor_id=None):
        from .service_instructor_sessions import sessions_for_instructor

        club, error = _staff_club(request, subdomain, "teacher_pay")
        if error:
            return error
        member = club.members.filter(id=instructor_id).filter(
            Q(is_instructor=True) | Q(is_manager=True)
        ).first()
        if not member:
            return Response({"detail": "Not found"}, status=status.HTTP_404_NOT_FOUND)
        try:
            year = int(request.query_params.get("year"))
            month = int(request.query_params.get("month"))
        except (TypeError, ValueError):
            return Response({"detail": "年月を指定してください。"}, status=400)
        return Response(sessions_for_instructor(club, member, year, month))

    @action(
        detail=False,
        methods=["post"],
        url_path=r"by-subdomain/(?P<subdomain>[^/.]+)/instructors/(?P<instructor_id>\d+)/apply-sessions",
    )
    def apply_instructor_sessions(self, request, subdomain=None, instructor_id=None):
        from .service_instructor_sessions import apply_sessions

        club, error = _staff_club(request, subdomain, "teacher_pay")
        if error:
            return error
        member = club.members.filter(id=instructor_id).filter(
            Q(is_instructor=True) | Q(is_manager=True)
        ).first()
        if not member:
            return Response({"detail": "Not found"}, status=status.HTTP_404_NOT_FOUND)
        payload, message = apply_sessions(club, member, request.data, request.user)
        if message:
            return Response({"detail": message}, status=status.HTTP_400_BAD_REQUEST)
        return Response(payload)

    @action(
        detail=False,
        methods=["get", "post"],
        url_path=r"by-subdomain/(?P<subdomain>[^/.]+)/service-courses",
    )
    def service_courses(self, request, subdomain=None):
        from django.db.models import Exists, OuterRef

        from .models import ReservationAddon, ServiceCourse, ServiceReservation
        from .service_service_reservation import (
            course_has_open_reservations,
            open_course_reservations_q,
        )

        def course_payload(course, *, has_open=None):
            if has_open is None:
                has_open = course_has_open_reservations(course)
            addon_ids = list(
                course.addons.order_by("position", "id").values_list("id", flat=True)
            )
            return {
                "id": course.id,
                "name": course.name,
                "tagline": course.tagline,
                "badge": course.badge,
                "duration_minutes": course.duration_minutes,
                "amount": course.amount,
                "description": course.description,
                "includes": course.includes,
                "picture": course.picture.url if course.picture else None,
                "position": course.position,
                "active": course.active,
                "addon_ids": addon_ids,
                "has_open_reservations": bool(has_open),
                "bookable": bool(course.active),
            }

        def parse_addon_ids(data):
            if hasattr(data, "getlist"):
                values = data.getlist("addon_ids")
                if not values and "addon_ids" not in data:
                    return None
            else:
                raw = data.get("addon_ids")
                if raw is None:
                    return None
                values = raw if isinstance(raw, (list, tuple)) else [raw]
            ids = []
            seen = set()
            for raw in values:
                if raw in (None, ""):
                    continue
                try:
                    addon_id = int(raw)
                except (TypeError, ValueError):
                    raise ValueError("追加メニューを正しく選んでください。")
                if addon_id in seen:
                    continue
                seen.add(addon_id)
                ids.append(addon_id)
            return ids

        def set_course_addons(course, club, addon_ids):
            if addon_ids is None:
                return
            if not addon_ids:
                course.addons.clear()
                return
            allowed = list(
                ReservationAddon.objects.filter(
                    club=club,
                    lesson__isnull=True,
                    id__in=addon_ids,
                )
            )
            if len(allowed) != len(set(addon_ids)):
                raise ValueError("選べない追加メニューが含まれています。")
            by_id = {addon.id: addon for addon in allowed}
            course.addons.set([by_id[addon_id] for addon_id in addon_ids])

        club = Club.objects.filter(subdomain=subdomain, is_deleted=False).first()
        if not club:
            return Response({"detail": "Not found"}, status=status.HTTP_404_NOT_FOUND)
        if request.method == "GET":
            # Every course, including stopped ones. The booking screen hides
            # a stopped course once has_open_reservations is false. Booking
            # still requires active=True.
            qs = (
                ServiceCourse.objects.filter(club=club)
                .prefetch_related("addons")
                .annotate(
                    has_open_reservations=Exists(
                        ServiceReservation.objects.filter(
                            open_course_reservations_q(),
                            course_id=OuterRef("pk"),
                        )
                    )
                )
            )
            return Response([
                course_payload(c, has_open=c.has_open_reservations)
                for c in qs.order_by("position", "id")
            ])
        club, error = _staff_club(request, subdomain, "lessons")
        if error:
            return error
        name = (request.data.get("name") or "").strip()
        if not name:
            return Response({"detail": "コース名を入力してください。"}, status=400)
        if request.data.get("duration_minutes") in (None, ""):
            return Response({"detail": "所要分を入力してください。"}, status=400)
        if request.data.get("amount") in (None, ""):
            return Response({"detail": "料金を入力してください。"}, status=400)
        try:
            duration = int(request.data.get("duration_minutes"))
            amount = int(request.data.get("amount"))
        except (TypeError, ValueError):
            return Response(
                {"detail": "所要時間と料金を正しく入力してください。"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if duration < 1:
            return Response({"detail": "所要時間は1分以上にしてください。"}, status=400)
        from .charge_amounts import invalid_set_price

        amount_message = invalid_set_price(amount, allow_free=False)
        if amount_message:
            return Response({"detail": amount_message}, status=400)
        try:
            addon_ids = parse_addon_ids(request.data)
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=400)
        try:
            position = _course_position(request.data.get("position"))
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=400)
        course = ServiceCourse(
            club=club,
            name=name[:80],
            tagline=(request.data.get("tagline") or "")[:120],
            badge=(request.data.get("badge") or "")[:40],
            duration_minutes=duration,
            amount=amount,
            description=(request.data.get("description") or "")[:2000],
            includes=(request.data.get("includes") or "")[:2000],
            position=position,
            active=str(request.data.get("active", "true")).lower() in ("true", "1", "yes"),
        )
        picture = request.FILES.get("picture")
        if picture:
            picture_message = _new_catalog_picture_message(
                request,
                club.id,
                already_has_picture=False,
            )
            if picture_message:
                return Response(
                    {"detail": picture_message, "code": "image_limit"},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            course.picture = picture
        course.save()
        try:
            set_course_addons(course, club, addon_ids if addon_ids is not None else [])
        except ValueError as exc:
            course.delete()
            return Response({"detail": str(exc)}, status=400)
        return Response(course_payload(course), status=status.HTTP_201_CREATED)

    @action(
        detail=False,
        methods=["patch", "delete"],
        url_path=r"by-subdomain/(?P<subdomain>[^/.]+)/service-courses/(?P<course_id>\d+)",
    )
    def service_course_record(self, request, subdomain=None, course_id=None):
        from .models import ReservationAddon, ServiceCourse
        from .service_service_reservation import course_has_open_reservations

        def course_payload(course, *, has_open=None):
            if has_open is None:
                has_open = course_has_open_reservations(course)
            addon_ids = list(
                course.addons.order_by("position", "id").values_list("id", flat=True)
            )
            return {
                "id": course.id,
                "name": course.name,
                "tagline": course.tagline,
                "badge": course.badge,
                "duration_minutes": course.duration_minutes,
                "amount": course.amount,
                "description": course.description,
                "includes": course.includes,
                "picture": course.picture.url if course.picture else None,
                "position": course.position,
                "active": course.active,
                "addon_ids": addon_ids,
                "has_open_reservations": bool(has_open),
                "bookable": bool(course.active),
            }

        def parse_addon_ids(data):
            if hasattr(data, "getlist"):
                values = data.getlist("addon_ids")
                if not values and "addon_ids" not in data:
                    return None
            else:
                raw = data.get("addon_ids")
                if raw is None:
                    return None
                values = raw if isinstance(raw, (list, tuple)) else [raw]
            ids = []
            seen = set()
            for raw in values:
                if raw in (None, ""):
                    continue
                try:
                    addon_id = int(raw)
                except (TypeError, ValueError):
                    raise ValueError("追加メニューを正しく選んでください。")
                if addon_id in seen:
                    continue
                seen.add(addon_id)
                ids.append(addon_id)
            return ids

        club, error = _staff_club(request, subdomain, "lessons")
        if error:
            return error
        course = (
            ServiceCourse.objects.filter(club=club, id=course_id)
            .prefetch_related("addons")
            .first()
        )
        if not course:
            return Response({"detail": "Not found"}, status=status.HTTP_404_NOT_FOUND)
        if request.method == "DELETE":
            # Soft-archive: keep history / PROTECT FKs, stop new bookings.
            course.active = False
            course.save(update_fields=["active"])
            return Response(course_payload(course))
        if "name" in request.data:
            name = (request.data.get("name") or "").strip()
            if not name:
                return Response({"detail": "コース名を入力してください。"}, status=400)
            course.name = name[:80]
        if "tagline" in request.data:
            course.tagline = (request.data.get("tagline") or "")[:120]
        if "badge" in request.data:
            course.badge = (request.data.get("badge") or "")[:40]
        if "duration_minutes" in request.data:
            try:
                duration = int(request.data.get("duration_minutes"))
            except (TypeError, ValueError):
                return Response({"detail": "所要時間を正しく入力してください。"}, status=400)
            if duration < 1:
                return Response({"detail": "所要時間は1分以上にしてください。"}, status=400)
            course.duration_minutes = duration
        if "amount" in request.data:
            if request.data.get("amount") in (None, ""):
                return Response({"detail": "料金を入力してください。"}, status=400)
            try:
                amount = int(request.data.get("amount"))
            except (TypeError, ValueError):
                return Response({"detail": "料金を正しく入力してください。"}, status=400)
            from .charge_amounts import invalid_set_price

            amount_message = invalid_set_price(amount, allow_free=False)
            if amount_message:
                return Response({"detail": amount_message}, status=400)
            course.amount = amount
        if "description" in request.data:
            course.description = (request.data.get("description") or "")[:2000]
        if "includes" in request.data:
            course.includes = (request.data.get("includes") or "")[:2000]
        if "position" in request.data:
            try:
                course.position = _course_position(request.data.get("position"))
            except ValueError as exc:
                return Response({"detail": str(exc)}, status=400)
        if "active" in request.data:
            course.active = str(request.data.get("active")).lower() in ("true", "1", "yes")
        clear_picture = str(request.data.get("clear_picture") or "").lower() in (
            "1",
            "true",
            "yes",
        )
        picture = request.FILES.get("picture")
        if clear_picture and course.picture:
            course.picture.delete(save=False)
            course.picture = None
        elif picture:
            picture_message = _new_catalog_picture_message(
                request,
                club.id,
                already_has_picture=bool(course.picture),
            )
            if picture_message:
                return Response(
                    {"detail": picture_message, "code": "image_limit"},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if course.picture:
                course.picture.delete(save=False)
            course.picture = picture
        try:
            addon_ids = parse_addon_ids(request.data)
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=400)
        course.save()
        if addon_ids is not None:
            if not addon_ids:
                course.addons.clear()
            else:
                allowed = list(
                    ReservationAddon.objects.filter(
                        club=club,
                        lesson__isnull=True,
                        id__in=addon_ids,
                    )
                )
                if len(allowed) != len(set(addon_ids)):
                    return Response(
                        {"detail": "選べない追加メニューが含まれています。"},
                        status=400,
                    )
                by_id = {addon.id: addon for addon in allowed}
                course.addons.set([by_id[addon_id] for addon_id in addon_ids])
        return Response(course_payload(course))

    @action(
        detail=False,
        methods=["get", "post"],
        url_path=r"by-subdomain/(?P<subdomain>[^/.]+)/service-windows",
    )
    def service_windows(self, request, subdomain=None):
        from .models import ServiceWindow

        club = Club.objects.filter(subdomain=subdomain, is_deleted=False).first()
        if not club:
            return Response({"detail": "Not found"}, status=status.HTTP_404_NOT_FOUND)
        section_id = request.query_params.get("section_id") or request.data.get("section_id")
        try:
            section_id = int(section_id) if section_id not in (None, "") else None
        except (TypeError, ValueError):
            section_id = None
        def _window_payload(w):
            return {
                "id": w.id,
                "section_id": w.section_id,
                "weekday": w.weekday,
                "earliest_start": w.earliest_start.strftime("%H:%M"),
                "latest_start": w.latest_start.strftime("%H:%M"),
                "max_finish": w.max_finish.strftime("%H:%M"),
                "position": w.position,
            }

        if request.method == "GET":
            qs = ServiceWindow.objects.filter(club=club)
            if section_id is not None:
                qs = qs.filter(section_id=section_id)
            return Response([
                _window_payload(w)
                for w in qs.order_by("weekday", "position", "earliest_start", "id")
            ])
        club, error = _staff_club(request, subdomain, "lessons")
        if error:
            return error
        from .service_worker_schedule import _parse_hhmm
        earliest = _parse_hhmm(request.data.get("earliest_start"))
        latest = _parse_hhmm(request.data.get("latest_start"))
        finish = _parse_hhmm(request.data.get("max_finish"))
        if not earliest or not latest or not finish:
            return Response({"detail": "時間帯を正しく入力してください。"}, status=400)
        if earliest > latest or latest > finish:
            return Response({"detail": "時間帯の順序が正しくありません。"}, status=400)

        raw_weekdays = request.data.get("weekdays")
        if raw_weekdays is None and request.data.get("weekday") is not None:
            raw_weekdays = [request.data.get("weekday")]
        if not isinstance(raw_weekdays, list) or not raw_weekdays:
            return Response({"detail": "曜日を選択してください。"}, status=400)
        weekdays = []
        seen = set()
        for raw in raw_weekdays:
            try:
                value = int(raw)
            except (TypeError, ValueError):
                return Response({"detail": "曜日が正しくありません。"}, status=400)
            if value < 0 or value > 6:
                return Response({"detail": "曜日が正しくありません。"}, status=400)
            if value in seen:
                continue
            seen.add(value)
            weekdays.append(value)

        position = int(request.data.get("position") or 0)
        created = [
            ServiceWindow.objects.create(
                club=club,
                section_id=section_id,
                weekday=weekday,
                earliest_start=earliest,
                latest_start=latest,
                max_finish=finish,
                position=position,
            )
            for weekday in weekdays
        ]
        if len(created) == 1:
            return Response(_window_payload(created[0]), status=status.HTTP_201_CREATED)
        return Response(
            [_window_payload(row) for row in created],
            status=status.HTTP_201_CREATED,
        )

    @action(
        detail=False,
        methods=["delete"],
        url_path=r"by-subdomain/(?P<subdomain>[^/.]+)/service-windows/(?P<window_id>\d+)",
    )
    def service_window_record(self, request, subdomain=None, window_id=None):
        from .models import ServiceWindow

        club, error = _staff_club(request, subdomain, "lessons")
        if error:
            return error
        deleted, _ = ServiceWindow.objects.filter(club=club, id=window_id).delete()
        if not deleted:
            return Response({"detail": "Not found"}, status=status.HTTP_404_NOT_FOUND)
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(
        detail=False,
        methods=["get"],
        url_path=r"by-subdomain/(?P<subdomain>[^/.]+)/service-slots",
    )
    def service_slots(self, request, subdomain=None):
        from datetime import date as date_cls
        from .service_worker_schedule import available_slots, available_week_slots

        club = Club.objects.filter(subdomain=subdomain, is_deleted=False).first()
        if not club:
            return Response({"detail": "Not found"}, status=status.HTTP_404_NOT_FOUND)
        section_id = request.query_params.get("section_id")
        try:
            section_id = int(section_id) if section_id not in (None, "") else None
        except (TypeError, ValueError):
            section_id = None

        week_start_raw = request.query_params.get("week_start")
        if week_start_raw not in (None, ""):
            try:
                course_id = int(request.query_params.get("course_id"))
                week_start = date_cls.fromisoformat(str(week_start_raw)[:10])
            except (TypeError, ValueError):
                return Response(
                    {"detail": "コースと週の開始日を指定してください。"},
                    status=400,
                )
            payload, message = available_week_slots(
                club, course_id, week_start, section_id, user=request.user
            )
            if message:
                return Response({"detail": message, "days": {}}, status=400)
            return Response(payload)

        try:
            course_id = int(request.query_params.get("course_id"))
            day = date_cls.fromisoformat(str(request.query_params.get("date"))[:10])
        except (TypeError, ValueError):
            return Response({"detail": "コースと日付を指定してください。"}, status=400)
        payload, message = available_slots(
            club, course_id, day, section_id, user=request.user
        )
        if message:
            return Response({"detail": message, "slots": []}, status=400)
        return Response(payload)

    @action(
        detail=False,
        methods=["get", "post"],
        url_path=r"by-subdomain/(?P<subdomain>[^/.]+)/service-settings",
    )
    def service_settings(self, request, subdomain=None):
        club = Club.objects.filter(subdomain=subdomain, is_deleted=False).first()
        if not club:
            return Response({"detail": "Not found"}, status=status.HTTP_404_NOT_FOUND)
        from .cash_reservations import (
            OPTION_CASH,
            card_payments_ready,
            clean_payment_option,
        )
        from .service_worker_schedule import assignment_mode

        payment_options = clean_payment_option(
            getattr(club, "service_reservation_payment_options", None),
        )
        if not card_payments_ready(club):
            payment_options = OPTION_CASH

        from .visitor_booking import (
            AUTH_CHOICES,
            AUTH_GUEST,
            CONFIRM_CHOICES,
            CONFIRM_INSTANT,
            visitor_booking_auth,
            visitor_booking_confirm,
        )

        confirm_values = {key for key, _ in CONFIRM_CHOICES}
        auth_values = {key for key, _ in AUTH_CHOICES}

        if request.method == "GET":
            return Response({
                "service_slot_step_minutes": getattr(
                    club, "service_slot_step_minutes", 15
                ) or 15,
                "service_reservation_payment_options": payment_options,
                "service_allow_choose_worker": bool(
                    getattr(club, "service_allow_choose_worker", False)
                ),
                "service_worker_assignment": assignment_mode(club),
                "visitor_booking_confirm": visitor_booking_confirm(club),
                "visitor_booking_auth": visitor_booking_auth(club),
            })
        club, error = _staff_club(request, subdomain, "lessons")
        if error:
            return error

        update_fields = []
        if "service_slot_step_minutes" in request.data:
            try:
                step = int(request.data.get("service_slot_step_minutes"))
            except (TypeError, ValueError):
                return Response({"detail": "予約間隔を選んでください。"}, status=400)
            if step not in (15, 30, 60):
                return Response(
                    {"detail": "予約間隔は15分・30分・60分から選んでください。"},
                    status=400,
                )
            club.service_slot_step_minutes = step
            update_fields.append("service_slot_step_minutes")

        if "service_reservation_payment_options" in request.data:
            try:
                option = clean_payment_option(
                    request.data.get("service_reservation_payment_options"),
                )
            except ValueError as exc:
                return Response({"detail": str(exc)}, status=400)
            if not card_payments_ready(club):
                option = OPTION_CASH
            club.service_reservation_payment_options = option
            update_fields.append("service_reservation_payment_options")

        if "service_worker_assignment" in request.data:
            mode = str(request.data.get("service_worker_assignment") or "").strip()
            if mode not in ("random", "choose", "balanced"):
                return Response(
                    {"detail": "担当の決め方を選んでください。"},
                    status=400,
                )
            club.service_worker_assignment = mode
            club.service_allow_choose_worker = mode == "choose"
            update_fields.extend([
                "service_worker_assignment",
                "service_allow_choose_worker",
            ])
        elif "service_allow_choose_worker" in request.data:
            raw = request.data.get("service_allow_choose_worker")
            if isinstance(raw, str):
                choose = raw.strip().lower() in {"1", "true", "yes", "on"}
            else:
                choose = bool(raw)
            club.service_allow_choose_worker = choose
            club.service_worker_assignment = "choose" if choose else "random"
            update_fields.extend([
                "service_allow_choose_worker",
                "service_worker_assignment",
            ])

        if "visitor_booking_confirm" in request.data:
            confirm = str(
                request.data.get("visitor_booking_confirm") or ""
            ).strip()
            if confirm not in confirm_values:
                return Response(
                    {"detail": "予約の完了方法を選んでください。"},
                    status=400,
                )
            club.visitor_booking_confirm = confirm or CONFIRM_INSTANT
            update_fields.append("visitor_booking_confirm")

        if "visitor_booking_auth" in request.data:
            auth = str(request.data.get("visitor_booking_auth") or "").strip()
            if auth not in auth_values:
                return Response(
                    {"detail": "予約時のログイン要件を選んでください。"},
                    status=400,
                )
            club.visitor_booking_auth = auth or AUTH_GUEST
            update_fields.append("visitor_booking_auth")

        if not update_fields:
            return Response(
                {"detail": "保存する設定がありません。"},
                status=400,
            )
        club.save(update_fields=update_fields)
        saved_option = clean_payment_option(
            club.service_reservation_payment_options,
        )
        if not card_payments_ready(club):
            saved_option = OPTION_CASH
        return Response({
            "service_slot_step_minutes": club.service_slot_step_minutes,
            "service_reservation_payment_options": saved_option,
            "service_allow_choose_worker": bool(
                club.service_allow_choose_worker
            ),
            "service_worker_assignment": assignment_mode(club),
            "visitor_booking_confirm": visitor_booking_confirm(club),
            "visitor_booking_auth": visitor_booking_auth(club),
        })

    @action(
        detail=False,
        methods=["post"],
        url_path=r"by-subdomain/(?P<subdomain>[^/.]+)/service-reservations",
    )
    def service_reservations(self, request, subdomain=None):
        from .service_worker_schedule import create_service_reservation

        club = Club.objects.filter(subdomain=subdomain, is_deleted=False).first()
        if not club:
            return Response({"detail": "Not found"}, status=status.HTTP_404_NOT_FOUND)
        user = request.user if request.user.is_authenticated else None
        payload, message = create_service_reservation(
            club, request.data, user=user
        )
        if message:
            return Response({"detail": message}, status=status.HTTP_400_BAD_REQUEST)
        return Response(payload, status=status.HTTP_201_CREATED)

    @action(
        detail=False,
        methods=["get"],
        url_path=r"by-subdomain/(?P<subdomain>[^/.]+)/my-service-reservations",
    )
    def my_service_reservations(self, request, subdomain=None):
        from .service_my_service_reservation import (
            MyServiceReservationError,
            list_my_service_reservations,
        )

        club = Club.objects.filter(subdomain=subdomain, is_deleted=False).first()
        if not club:
            return Response({"detail": "Not found"}, status=status.HTTP_404_NOT_FOUND)
        try:
            rows = list_my_service_reservations(club, request.user)
        except MyServiceReservationError as exc:
            return Response(
                {"detail": exc.message},
                status=exc.status_code,
            )
        return Response({"reservations": rows})

    @action(
        detail=False,
        methods=["post"],
        url_path=(
            r"by-subdomain/(?P<subdomain>[^/.]+)/my-service-reservations/"
            r"(?P<reservation_id>\d+)/cancel"
        ),
    )
    def my_service_reservation_cancel(
        self, request, subdomain=None, reservation_id=None
    ):
        from .service_my_service_reservation import (
            MyServiceReservationError,
            cancel_my_service_reservation,
        )

        club = Club.objects.filter(subdomain=subdomain, is_deleted=False).first()
        if not club:
            return Response({"detail": "Not found"}, status=status.HTTP_404_NOT_FOUND)
        try:
            payload = cancel_my_service_reservation(
                club, request.user, int(reservation_id)
            )
        except (TypeError, ValueError):
            return Response(
                {"detail": "予約が見つかりません。"},
                status=status.HTTP_404_NOT_FOUND,
            )
        except MyServiceReservationError as exc:
            return Response(
                {"detail": exc.message},
                status=exc.status_code,
            )
        return Response(payload)

    @action(
        detail=False,
        methods=["get"],
        url_path=r"by-subdomain/(?P<subdomain>[^/.]+)/service-reservation-manage",
    )
    def service_reservation_manage(self, request, subdomain=None):
        from .cash_reservations import CashReservationError
        from .service_reservation_manage import (
            list_manageable_reservations,
            resolve_service_actor,
        )

        club = Club.objects.filter(subdomain=subdomain, is_deleted=False).first()
        if not club:
            return Response({"detail": "Not found"}, status=status.HTTP_404_NOT_FOUND)
        actor = resolve_service_actor(request.user, club)
        if not actor:
            return Response({"detail": "許可なし"}, status=status.HTTP_403_FORBIDDEN)
        try:
            rows = list_manageable_reservations(
                club, request.user, actor=actor
            )
        except CashReservationError as exc:
            return Response(
                {"detail": exc.message},
                status=exc.status_code,
            )
        return Response({"role": actor["role"], "reservations": rows})

    @action(
        detail=False,
        methods=["get"],
        url_path=r"by-subdomain/(?P<subdomain>[^/.]+)/worker-appointments",
    )
    def worker_appointments(self, request, subdomain=None):
        from .cash_reservations import CashReservationError
        from .service_reservation_manage import list_worker_appointments

        club = Club.objects.filter(subdomain=subdomain, is_deleted=False).first()
        if not club:
            return Response({"detail": "Not found"}, status=status.HTTP_404_NOT_FOUND)
        try:
            rows = list_worker_appointments(club, request.user)
        except CashReservationError as exc:
            return Response({"detail": exc.message}, status=exc.status_code)
        return Response({"reservations": rows})

    @action(
        detail=False,
        methods=["post"],
        url_path=(
            r"by-subdomain/(?P<subdomain>[^/.]+)/service-reservations/"
            r"(?P<reservation_id>\d+)/manage"
        ),
    )
    def service_reservation_manage_action(
        self, request, subdomain=None, reservation_id=None
    ):
        from .cash_reservations import CashReservationError
        from .service_reservation_manage import (
            apply_service_manage_action,
            resolve_service_actor,
        )

        club = Club.objects.filter(subdomain=subdomain, is_deleted=False).first()
        if not club:
            return Response({"detail": "Not found"}, status=status.HTTP_404_NOT_FOUND)
        if not resolve_service_actor(request.user, club):
            return Response({"detail": "許可なし"}, status=status.HTTP_403_FORBIDDEN)
        action = str(request.data.get("action") or "").strip().lower()
        try:
            payload = apply_service_manage_action(
                reservation_id=int(reservation_id),
                action=action,
                user=request.user,
                club=club,
            )
        except (TypeError, ValueError):
            return Response(
                {"detail": "予約が見つかりません。"},
                status=status.HTTP_404_NOT_FOUND,
            )
        except CashReservationError as exc:
            return Response(
                {"detail": exc.message},
                status=exc.status_code,
            )
        return Response(payload)

    @action(
        detail=False,
        methods=["get", "post"],
        url_path=(
            r"by-subdomain/(?P<subdomain>[^/.]+)/service-reservations/"
            r"(?P<reservation_id>\d+)/refund"
        ),
    )
    def service_reservation_refund(
        self, request, subdomain=None, reservation_id=None
    ):
        from .service_reservation_refund import (
            RefundError,
            refund_service_preview,
            refund_service_reservation,
        )

        club = Club.objects.filter(subdomain=subdomain, is_deleted=False).first()
        if not club:
            return Response({"detail": "Not found"}, status=status.HTTP_404_NOT_FOUND)
        try:
            reservation_id = int(reservation_id)
        except (TypeError, ValueError):
            return Response(
                {"detail": "予約が見つかりません。"},
                status=status.HTTP_404_NOT_FOUND,
            )
        try:
            if request.method == "GET":
                payload = refund_service_preview(
                    reservation_id=reservation_id,
                    user=request.user,
                    club=club,
                )
            else:
                payload = refund_service_reservation(
                    reservation_id=reservation_id,
                    user=request.user,
                    club=club,
                )
        except RefundError as exc:
            return Response(
                {"detail": exc.message},
                status=exc.status_code,
            )
        return Response(payload)

    @action(
        detail=False,
        methods=["get"],
        url_path=r"by-subdomain/(?P<subdomain>[^/.]+)/service-reservation-history",
    )
    def service_reservation_history(self, request, subdomain=None):
        from .service_reservation_history import (
            can_view_service_reservation_history,
            service_reservation_history_index,
            service_reservation_history_month,
        )

        club = Club.objects.filter(subdomain=subdomain, is_deleted=False).first()
        if not club:
            return Response({"detail": "Not found"}, status=status.HTTP_404_NOT_FOUND)
        if not can_view_service_reservation_history(request.user, club):
            return Response({"detail": "許可なし"}, status=status.HTTP_403_FORBIDDEN)

        year = request.query_params.get("year")
        month = request.query_params.get("month")
        if not year and not month:
            return Response({"months": service_reservation_history_index(club)})
        try:
            year_n = int(year)
            month_n = int(month)
        except (TypeError, ValueError):
            return Response(
                {"detail": "year と month が必要です。"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if month_n < 1 or month_n > 12:
            return Response(
                {"detail": "month が不正です。"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return Response(
            service_reservation_history_month(
                club, year_n, month_n, user=request.user
            )
        )

    def _worker_patch_data(self, data):
        """Copy a worker PATCH body and decode JSON lists sent as form fields."""
        if hasattr(data, "keys") and hasattr(data, "get"):
            plain = {key: data.get(key) for key in data.keys()}
        else:
            plain = dict(data or {})
        for key in ("course_ids", "availability", "booking_hours", "breaks"):
            value = plain.get(key)
            if isinstance(value, str) and value[:1] in "[{":
                try:
                    plain[key] = json.loads(value)
                except json.JSONDecodeError:
                    pass
        return plain

    @action(
        detail=False,
        methods=["get", "post"],
        url_path=r"by-subdomain/(?P<subdomain>[^/.]+)/workers",
    )
    def workers(self, request, subdomain=None):
        from .service_worker_schedule import create_owner_worker, worker_detail

        club = Club.objects.filter(subdomain=subdomain, is_deleted=False).first()
        if not club:
            return Response({"detail": "Not found"}, status=status.HTTP_404_NOT_FOUND)
        if request.method == "GET":
            from .manager_permissions import has_permission

            include_all = request.user.is_authenticated and (
                club.owner_id == request.user.id
                or has_permission(request.user, club, "lessons")
            )
            workers = (
                club.members.filter(is_worker=True)
                .select_related("user", "club")
                .order_by("full_name", "id")
            )
            return Response([
                worker_detail(
                    member,
                    include_login=include_all or (
                        request.user.is_authenticated
                        and member.user_id == request.user.id
                    ),
                )
                for member in workers
            ])
        if not request.user.is_authenticated or club.owner_id != request.user.id:
            return Response(
                {"detail": "クラブのオーナーだけがワーカーを作成できます。"},
                status=status.HTTP_403_FORBIDDEN,
            )
        payload, message = create_owner_worker(
            club, request.user, request.data, request.FILES
        )
        if message:
            return Response({"detail": message}, status=status.HTTP_400_BAD_REQUEST)
        return Response(payload, status=status.HTTP_201_CREATED)

    @action(
        detail=False,
        methods=["get", "patch", "delete"],
        url_path=r"by-subdomain/(?P<subdomain>[^/.]+)/workers/(?P<worker_id>\d+)",
    )
    def worker_record(self, request, subdomain=None, worker_id=None):
        from .service_worker_schedule import (
            remove_owner_worker,
            replace_worker_availability,
            set_worker_courses,
            update_worker_profile,
            update_worker_public_profile,
            worker_deletion_summary,
            worker_detail,
        )

        club = Club.objects.filter(subdomain=subdomain, is_deleted=False).first()
        if not club:
            return Response({"detail": "Not found"}, status=status.HTTP_404_NOT_FOUND)
        member = club.members.filter(id=worker_id, is_worker=True).first()
        if not member:
            return Response({"detail": "Not found"}, status=status.HTTP_404_NOT_FOUND)
        if request.method == "DELETE":
            payload, message = remove_owner_worker(club, request.user, member)
            if message:
                return Response({"detail": message}, status=400)
            return Response(payload)
        if request.method == "GET":
            if request.query_params.get("delete_preview") in ("1", "true", "True"):
                if not request.user.is_authenticated or club.owner_id != request.user.id:
                    return Response({"detail": "許可なし"}, status=403)
                return Response(worker_deletion_summary(member))
            return Response(worker_detail(member))
        is_self = request.user.is_authenticated and member.user_id == request.user.id
        is_member_owner = (
            request.user.is_authenticated and member.owner_id == request.user.id
        )
        club_staff, error = _staff_club(request, subdomain, "lessons")
        if error and not is_self and not is_member_owner:
            return error
        data = self._worker_patch_data(request.data)
        if (
            "introduction" in data
            or "full_name" in data
            or "furigana" in data
            or "birth_date" in data
            or "gender" in data
            or "phone_number" in data
            or "clear_picture" in data
            or request.FILES.get("picture")
        ):
            payload, message = update_worker_public_profile(
                member, data, request.FILES
            )
            if message:
                return Response({"detail": message}, status=400)
            member = club.members.filter(id=worker_id, is_worker=True).first()
        if "course_ids" in data:
            if error and not is_member_owner:
                return error
            _, message = set_worker_courses(member, data.get("course_ids"))
            if message:
                return Response({"detail": message}, status=400)
        if "availability" in data or "booking_hours" in data or "breaks" in data:
            if error and not is_member_owner:
                return error
            _, message = replace_worker_availability(
                member,
                data.get("availability"),
                data.get("booking_hours") or [],
                data.get("breaks") or [],
            )
            if message:
                return Response({"detail": message}, status=400)
        if (
            "monthly_hour_cap" in data
            or "hourly_rate" in data
            or "shift_hourly_rate" in data
        ):
            if error and not is_member_owner:
                return error
            payload, message = update_worker_profile(member, data)
            if message:
                return Response({"detail": message}, status=400)
            return Response(payload)
        return Response(worker_detail(member))

    def _salon_worker(self, request, subdomain, worker_id):
        club = Club.objects.filter(subdomain=subdomain, is_deleted=False).first()
        if not club:
            return None, None, Response({"detail": "Not found"}, status=status.HTTP_404_NOT_FOUND)
        member = (
            club.members.filter(id=worker_id, is_worker=True)
            .select_related("user", "club")
            .first()
        )
        if not member:
            return None, None, Response({"detail": "Not found"}, status=status.HTTP_404_NOT_FOUND)
        if not request.user.is_authenticated:
            return None, None, Response({"detail": "ログインしてください。"}, status=401)
        if club.owner_id == request.user.id or member.user_id == request.user.id:
            return club, member, None
        _club, error = _staff_club(request, subdomain, "lessons")
        if error:
            return None, None, error
        return club, member, None

    @action(
        detail=False,
        methods=["post"],
        url_path=r"by-subdomain/(?P<subdomain>[^/.]+)/workers/(?P<worker_id>\d+)/login",
    )
    def worker_login(self, request, subdomain=None, worker_id=None):
        from .service_worker_schedule import link_worker_account

        club = Club.objects.filter(subdomain=subdomain, is_deleted=False).first()
        if not club:
            return Response({"detail": "Not found"}, status=status.HTTP_404_NOT_FOUND)
        member = club.members.filter(id=worker_id, is_worker=True).select_related("user").first()
        if not member:
            return Response({"detail": "Not found"}, status=status.HTTP_404_NOT_FOUND)
        payload, message = link_worker_account(
            club, request.user, member, request.data.get("email")
        )
        if message:
            status_code = 403 if message.startswith("クラブのオーナー") or message == "ログインしてください。" else 400
            return Response({"detail": message}, status=status_code)
        return Response(payload)

    @action(
        detail=False,
        methods=["get"],
        url_path=r"by-subdomain/(?P<subdomain>[^/.]+)/workers/(?P<worker_id>\d+)/board",
    )
    def worker_board(self, request, subdomain=None, worker_id=None):
        from datetime import datetime

        from .service_worker_schedule import worker_week_board

        _club, member, error = self._salon_worker(request, subdomain, worker_id)
        if error:
            return error
        raw = request.query_params.get("week_start")
        week_start = None
        if raw:
            try:
                week_start = datetime.strptime(raw, "%Y-%m-%d").date()
            except ValueError:
                return Response({"detail": "週の開始日が正しくありません。"}, status=400)
        return Response(worker_week_board(member, week_start))

    @action(
        detail=False,
        methods=["get"],
        url_path=r"by-subdomain/(?P<subdomain>[^/.]+)/workers/(?P<worker_id>\d+)/work",
    )
    def worker_work(self, request, subdomain=None, worker_id=None):
        from .service_worker_schedule import worker_work_month, worker_work_months

        _club, member, error = self._salon_worker(request, subdomain, worker_id)
        if error:
            return error
        year = request.query_params.get("year")
        month = request.query_params.get("month")
        if not year and not month:
            return Response(worker_work_months(member))
        try:
            year_n = int(year)
            month_n = int(month)
        except (TypeError, ValueError):
            return Response({"detail": "year と month が必要です。"}, status=400)
        if month_n < 1 or month_n > 12:
            return Response({"detail": "month が不正です。"}, status=400)
        return Response(worker_work_month(member, year_n, month_n))

    @action(
        detail=False,
        methods=["get"],
        url_path=r"by-subdomain/(?P<subdomain>[^/.]+)/workers/(?P<worker_id>\d+)/schedule",
    )
    def worker_schedule_month(self, request, subdomain=None, worker_id=None):
        from .manager_permissions import has_permission, manager_role
        from .service_worker_schedule import worker_month_schedule

        club = Club.objects.filter(subdomain=subdomain, is_deleted=False).first()
        if not club:
            return Response({"detail": "Not found"}, status=status.HTTP_404_NOT_FOUND)
        member = (
            club.members.filter(id=worker_id, is_worker=True)
            .select_related("user", "club")
            .first()
        )
        if not member:
            return Response({"detail": "Not found"}, status=status.HTTP_404_NOT_FOUND)
        if not request.user.is_authenticated:
            return Response({"detail": "ログインしてください。"}, status=401)
        can_read = (
            club.owner_id == request.user.id
            or member.user_id == request.user.id
            or has_permission(request.user, club, "lessons")
            or manager_role(request.user, club) is not None
        )
        if not can_read:
            return Response({"detail": "許可なし"}, status=status.HTTP_403_FORBIDDEN)
        try:
            year_n = int(request.query_params.get("year"))
            month_n = int(request.query_params.get("month"))
        except (TypeError, ValueError):
            return Response({"detail": "year と month が必要です。"}, status=400)
        if month_n < 1 or month_n > 12:
            return Response({"detail": "month が不正です。"}, status=400)
        return Response(worker_month_schedule(member, year_n, month_n))

    @action(
        detail=False,
        methods=["post"],
        url_path=r"by-subdomain/(?P<subdomain>[^/.]+)/workers/(?P<worker_id>\d+)/pay-extras",
    )
    def worker_pay_extras(self, request, subdomain=None, worker_id=None):
        from .service_worker_pay import add_worker_pay_extra

        club, error = _staff_club(request, subdomain, "teacher_pay")
        if error:
            return error
        member = club.members.filter(id=worker_id, is_worker=True).first()
        if not member:
            return Response({"detail": "Not found"}, status=status.HTTP_404_NOT_FOUND)
        payload, message = add_worker_pay_extra(club, member, request.data, request.user)
        if message:
            return Response({"detail": message}, status=400)
        return Response(payload, status=status.HTTP_201_CREATED)

    @action(
        detail=False,
        methods=["delete"],
        url_path=r"by-subdomain/(?P<subdomain>[^/.]+)/workers/(?P<worker_id>\d+)/pay-extras/(?P<extra_id>\d+)",
    )
    def worker_pay_extra_record(self, request, subdomain=None, worker_id=None, extra_id=None):
        from .service_worker_pay import delete_worker_pay_extra

        club, error = _staff_club(request, subdomain, "teacher_pay")
        if error:
            return error
        member = club.members.filter(id=worker_id, is_worker=True).first()
        if not member:
            return Response({"detail": "Not found"}, status=status.HTTP_404_NOT_FOUND)
        deleted, message = delete_worker_pay_extra(club, member, extra_id, request.user)
        if message:
            return Response({"detail": message}, status=400)
        if not deleted:
            return Response({"detail": "Not found"}, status=status.HTTP_404_NOT_FOUND)
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(
        detail=False,
        methods=["post", "delete"],
        url_path=r"by-subdomain/(?P<subdomain>[^/.]+)/workers/(?P<worker_id>\d+)/time-offs(?:/(?P<time_off_id>\d+))?",
    )
    def worker_time_offs(self, request, subdomain=None, worker_id=None, time_off_id=None):
        from .service_worker_schedule import add_worker_time_off, delete_worker_time_off

        club = Club.objects.filter(subdomain=subdomain, is_deleted=False).first()
        if not club:
            return Response({"detail": "Not found"}, status=status.HTTP_404_NOT_FOUND)
        member = club.members.filter(id=worker_id, is_worker=True).first()
        if not member:
            return Response({"detail": "Not found"}, status=status.HTTP_404_NOT_FOUND)
        is_member_owner = (
            request.user.is_authenticated and member.owner_id == request.user.id
        )
        _, error = _staff_club(request, subdomain, "lessons")
        if error and not is_member_owner:
            return error
        if request.method == "DELETE":
            if not time_off_id:
                return Response({"detail": "休みを指定してください。"}, status=400)
            deleted, message = delete_worker_time_off(member, time_off_id)
            if not deleted:
                code = 404 if message == "休みが見つかりません。" else 400
                return Response({"detail": message}, status=code)
            return Response(status=status.HTTP_204_NO_CONTENT)
        payload, message = add_worker_time_off(member, request.data)
        if message:
            return Response({"detail": message}, status=400)
        return Response(payload, status=status.HTTP_201_CREATED)

    @action(
        detail=False,
        methods=["get"],
        url_path=r"by-subdomain/(?P<subdomain>[^/.]+)/worker-pay",
    )
    def worker_pay(self, request, subdomain=None):
        from .service_worker_pay import worker_pay_overview

        club, error = _staff_club(request, subdomain, "teacher_pay")
        if error:
            return error
        return Response(worker_pay_overview(club))

    @action(
        detail=False,
        methods=["post"],
        url_path=r"by-subdomain/(?P<subdomain>[^/.]+)/worker-pays",
    )
    def worker_pays(self, request, subdomain=None):
        from .service_worker_pay import save_worker_pay

        club, error = _staff_club(request, subdomain, "teacher_pay")
        if error:
            return error
        payload, message = save_worker_pay(club, request.data, request.user)
        if message:
            return Response({"detail": message}, status=status.HTTP_400_BAD_REQUEST)
        return Response(payload)

    @action(
        detail=False,
        methods=["post"],
        url_path=r"by-subdomain/(?P<subdomain>[^/.]+)/worker-invoices",
    )
    def worker_invoices(self, request, subdomain=None):
        from .service_worker_pay import create_worker_invoice

        club, error = _staff_club(request, subdomain, "teacher_pay")
        if error:
            return error
        payload, message = create_worker_invoice(club, request.data, request.user)
        if message:
            return Response({"detail": message}, status=status.HTTP_400_BAD_REQUEST)
        return Response(payload, status=status.HTTP_201_CREATED)

    @action(
        detail=False,
        methods=["patch", "delete"],
        url_path=r"by-subdomain/(?P<subdomain>[^/.]+)/worker-invoices/(?P<invoice_id>\d+)",
    )
    def worker_invoice_record(self, request, subdomain=None, invoice_id=None):
        from .service_worker_pay import delete_worker_invoice, update_worker_invoice

        club, error = _staff_club(request, subdomain, "teacher_pay")
        if error:
            return error
        if request.method == "DELETE":
            deleted, message = delete_worker_invoice(club, invoice_id, request.user)
            if message:
                return Response({"detail": message}, status=status.HTTP_400_BAD_REQUEST)
            if not deleted:
                return Response({"detail": "Not found"}, status=status.HTTP_404_NOT_FOUND)
            return Response(status=status.HTTP_204_NO_CONTENT)
        payload, message = update_worker_invoice(club, invoice_id, request.data, request.user)
        if payload is None and message is None:
            return Response({"detail": "Not found"}, status=status.HTTP_404_NOT_FOUND)
        if message:
            return Response({"detail": message}, status=status.HTTP_400_BAD_REQUEST)
        return Response(payload)

    def _payslip_month(self, request):
        from django.utils import timezone

        source = request.query_params if request.method == "GET" else request.data
        try:
            year = int(source.get("year"))
            month = int(source.get("month"))
        except (TypeError, ValueError):
            return None, None, Response({"detail": "年月を入力してください。"}, status=400)
        if year < 2000 or year > 2100 or month < 1 or month > 12:
            return None, None, Response({"detail": "年月が正しくありません。"}, status=400)
        today = timezone.localdate()
        if (year, month) > (today.year, today.month):
            return None, None, Response({"detail": "未来の月の明細は作成できません。"}, status=400)
        return year, month, None

    @action(
        detail=False,
        methods=["get", "post"],
        url_path=r"by-subdomain/(?P<subdomain>[^/.]+)/worker-payslips",
    )
    def worker_payslips(self, request, subdomain=None):
        from .service_worker_pay import create_club_worker_payslips, preview_club_worker_payslips

        club, error = _staff_club(request, subdomain, "teacher_pay")
        if error:
            return error
        year, month, error = self._payslip_month(request)
        if error:
            return error
        if request.method == "GET":
            return Response(preview_club_worker_payslips(club, year, month, request.user))
        payload, message = create_club_worker_payslips(club, year, month, request.user)
        if message:
            return Response({"detail": message}, status=400)
        return Response(payload, status=status.HTTP_201_CREATED)

    @action(
        detail=False,
        methods=["get", "post", "delete"],
        url_path=r"by-subdomain/(?P<subdomain>[^/.]+)/instructor-payslips",
    )
    def instructor_payslips(self, request, subdomain=None):
        from .service_instructor_pay import (
            create_club_instructor_payslips,
            delete_generated_instructor_payslips,
            preview_club_instructor_payslips,
        )

        club, error = _staff_club(request, subdomain, "teacher_pay")
        if error:
            return error
        year, month, error = self._payslip_month(request)
        if error:
            return error
        if request.method == "GET":
            return Response(preview_club_instructor_payslips(club, year, month, request.user))
        if request.method == "DELETE":
            payload, message = delete_generated_instructor_payslips(
                club, year, month, request.user
            )
            if message:
                return Response({"detail": message}, status=400)
            return Response(payload)
        payload, message = create_club_instructor_payslips(club, year, month, request.user)
        if message:
            return Response({"detail": message}, status=400)
        return Response(payload, status=status.HTTP_201_CREATED)

    @action(
        detail=False,
        methods=["post", "delete"],
        url_path=r"by-subdomain/(?P<subdomain>[^/.]+)/lesson-date-staff",
    )
    def lesson_date_staff(self, request, subdomain=None):
        from datetime import date as date_cls

        from .models import Lesson
        from .service_instructor_sessions import clear_lesson_date_staff, set_lesson_date_staff

        club, error = _staff_club(request, subdomain, "teacher_pay")
        if error:
            return error
        try:
            lesson_id = int(request.data.get("lesson_id") or request.query_params.get("lesson_id"))
            raw_day = request.data.get("date") or request.query_params.get("date")
            day = date_cls.fromisoformat(str(raw_day)[:10])
        except (TypeError, ValueError):
            return Response({"detail": "レッスンと日付を指定してください。"}, status=400)
        lesson = Lesson.objects.filter(club=club, id=lesson_id).first()
        if lesson is None:
            return Response({"detail": "レッスンが見つかりません。"}, status=404)
        if request.method == "DELETE":
            clear_lesson_date_staff(lesson, day)
            return Response(status=status.HTTP_204_NO_CONTENT)
        payload, message = set_lesson_date_staff(
            lesson,
            day,
            request.data.get("instructor_ids") or [],
        )
        if message:
            return Response({"detail": message}, status=400)
        return Response(payload)

    @action(
        detail=False,
        methods=["get"],
        url_path=r"by-subdomain/(?P<subdomain>[^/.]+)/workers/(?P<worker_id>\d+)/history",
    )
    def worker_history(self, request, subdomain=None, worker_id=None):
        from .service_worker_pay import worker_history_month, worker_history_months

        club, error = _staff_club(request, subdomain, "teacher_pay")
        if error:
            return error
        member = club.members.filter(id=worker_id, is_worker=True).first()
        if not member:
            return Response({"detail": "Not found"}, status=status.HTTP_404_NOT_FOUND)
        year = request.query_params.get("year")
        month = request.query_params.get("month")
        if year and month:
            try:
                return Response(worker_history_month(member, int(year), int(month)))
            except (TypeError, ValueError):
                return Response({"detail": "年月が正しくありません。"}, status=400)
        return Response(worker_history_months(member))

    @action(detail=True, methods=["post"], url_path="pricing_preview")
    def pricing_preview(self, request, pk=None):
    
        club = self.get_object()
    
        preview_member = PreviewMember(
            gender=request.data.get("gender"),
            age=request.data.get("age"),
            family_count=request.data.get("family_count", 0),
        )
    
        data = build_pricing_map(
            club,
            request.user if request.user.is_authenticated else None,
            preview_member=preview_member,
        )

        return Response(data[-1])

    @action(detail=True, methods=["get"])
    def pricing_map(self, request, pk=None):
   
        club = self.get_object()
        data = build_pricing_map(club, request.user)

        return Response(data)


    @action(detail=False, methods=["post"], url_path="create-trial")
    def create_trial(self, request):
        subdomain = str(request.data.get("subdomain") or "").strip().lower()
        language = str(request.data.get("language") or "ja").strip().lower()
        if language not in {"ja", "en"}:
            language = "ja"

        def say(ja, en):
            return en if language == "en" else ja

        def subdomain_problem(ja, en):
            message = say(ja, en)
            return Response(
                {"error": message, "subdomain": message},
                status=status.HTTP_400_BAD_REQUEST,
            )

        accepted = request.data.get("terms_accepted")
        if accepted is not True and str(accepted or "").strip().lower() not in {
            "1",
            "true",
            "on",
            "yes",
        }:
            return Response(
                {"error": say(
                    "利用規約への同意が必要です。",
                    "You need to agree to the terms of use.",
                )},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not request.user.is_authenticated:
            return Response(
                {"error": say("ログインしてください。", "Sign in first.")},
                status=status.HTTP_401_UNAUTHORIZED,
            )

        unpaid = (
            Club.objects.filter(owner=request.user)
            .filter(Q(last_paid_invoice_id__isnull=True) | Q(last_paid_invoice_id=""))
            .filter(Q(stripe_subscription_id__isnull=True) | Q(stripe_subscription_id=""))
            .order_by("id")
            .first()
        )
        if unpaid is not None:
            return Response(
                {
                    "code": "unpaid_club",
                    "error": say(
                        "サブスクリプション未加入のクラブがすでにあります。"
                        "まずはそちらを整えてください。"
                        "クラブを増やしたい場合は、先にそのクラブでサブスクリプションに登録してください。",
                        "You already have a club that is not on a subscription. "
                        "Finish that one first. To add another club, subscribe on the existing one.",
                    ),
                    "subdomain": unpaid.subdomain,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not subdomain:
            return subdomain_problem(
                "サブドメインは必須項目です。",
                "The web address is required.",
            )

        if not VALID_SUBDOMAIN_RE.match(subdomain):
            return subdomain_problem(
                "サブドメインは英数字とハイフンのみ使用可能です。",
                "Use only letters, numbers, and hyphens.",
            )

        if subdomain.startswith("-") or subdomain.endswith("-"):
            return subdomain_problem(
                "サブドメインはハイフンで始めたり終えたりできません。",
                "Don't start or end the web address with a hyphen.",
            )

        # Deleted clubs still keep the address, so check every club.
        if Club.all_objects.filter(subdomain__iexact=subdomain).exists():
            return subdomain_problem(
                "このサブドメインはすでに使用されています。",
                "That web address is already taken.",
            )

        FORBIDDEN_SUBDOMAINS = ["www", "kaibaru"]

        if subdomain in FORBIDDEN_SUBDOMAINS:
            return subdomain_problem(
                f"サブドメイン '{subdomain}' は使用できません。",
                f"'{subdomain}' can't be used.",
            )
        
        # Optional ready-made site: "template" is a Club.layout key. Blank or
        # missing keeps the old behaviour (empty site, default layout).
        template = request.data.get("template") or ""
        # "hero" picks what opens the page: "slideshow" (pictures), "video",
        # or "both". Default is picture slides only.
        hero = request.data.get("hero") or HERO_SLIDESHOW
        extra = {}
        if template:
            if not is_template_key(template):
                return Response(
                    {"error": say(
                        "選択されたテンプレートは使用できません。",
                        "That template can't be used.",
                    )},
                    status=status.HTTP_400_BAD_REQUEST
                )
            if not is_hero_choice(hero):
                return Response(
                    {"error": say(
                        "ページの最初に置くものが正しくありません。",
                        "That choice for the top of the page isn't valid.",
                    )},
                    status=status.HTTP_400_BAD_REQUEST
                )
            page = page_content_for_club(template, hero, language)
            if language == "en" and english_template_path(template) is None:
                from .layout_english import english_page
                page = english_page(page)
            extra = {
                "layout": template,
                "page_content": page,
            }

        try:
            club = Club.objects.create(
                subdomain=subdomain,
                owner=request.user,
                expiration_date=timezone.now(),
                language=language,
                **extra,
            )
        except IntegrityError:
            return subdomain_problem(
                "このサブドメインはすでに使用されています。",
                "That web address is already taken.",
            )

        serializer = self.get_serializer(club, context={"request": request})
        return Response(serializer.data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=["post"], url_path="apply-template")
    def apply_template(self, request, pk=None):
        club = self.get_object()
        if not request.user.is_authenticated:
            return Response({"detail": "許可なし"}, status=status.HTTP_403_FORBIDDEN)
        if not has_permission(request.user, club, "site"):
            return Response({"detail": "許可なし"}, status=status.HTTP_403_FORBIDDEN)

        template = request.data.get("template") or ""
        if not is_template_key(template):
            return Response(
                {"error": "選択されたテンプレートは使用できません。"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        hero = request.data.get("hero") or HERO_SLIDESHOW
        if not is_hero_choice(hero):
            return Response(
                {"error": "ページの最初に置くものが正しくありません。"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        template_page = apply_hero(
            load_page_content(template, getattr(club, "language", None) or "ja"),
            hero,
        )
        merged_page, event_section_remap = merge_carried_sections(
            template_page, club.page_content
        )
        merged_page, schedule_remap = carry_schedule_sections(
            merged_page, club.page_content
        )

        from django.db import transaction

        with transaction.atomic():
            club.layout = template
            club.page_content = json.dumps(merged_page, ensure_ascii=False)
            update_fields = ["layout", "page_content"]
            color = request.data.get("default_background_color")
            if isinstance(color, str) and re.fullmatch(r"#[0-9A-Fa-f]{6}", color.strip()):
                club.default_background_color = color.strip().lower()
                update_fields.append("default_background_color")
            club.save(update_fields=update_fields)
            # A new id can be the section a later live event still holds.
            # Moving the highest id first frees that slot before the next
            # event is written onto it. MySQL checks the unique key on each
            # UPDATE, so the order of these writes is what avoids the clash.
            for old_id, new_id in sorted(
                event_section_remap.items(), key=lambda item: item[1], reverse=True
            ):
                Event.objects.filter(club=club, section_id=old_id).update(section_id=new_id)
                Event.objects.filter(club=club, live_section_id=old_id).update(
                    live_section_id=new_id
                )
            # Every schedule the club had stays a schedule, with its lessons.
            # Each row moves once, from the id it held before, so a schedule
            # taking over another one's old id cannot pull its rows along.
            # Inactive lessons (no schedule) stay inactive.
            moves = {old: new for old, new in schedule_remap.items() if old != new}
            if moves:
                for lesson in list(
                    Lesson.objects.filter(club=club, section_id__in=list(moves))
                ):
                    lesson.section_id = moves[lesson.section_id]
                    lesson.save(update_fields=["section_id"])
                from .models import ServiceReservation, ServiceWindow

                for model in (ServiceWindow, ServiceReservation):
                    for row in list(
                        model.objects.filter(club=club, section_id__in=list(moves))
                    ):
                        row.section_id = moves[row.section_id]
                        row.save(update_fields=["section_id"])

        club = self.get_queryset().get(pk=club.pk)
        serializer = self.get_serializer(club, context={"request": request})
        return Response(serializer.data)

    @action(detail=True, methods=["patch"], url_path="update_section_layout")
    def update_section_layout(self, request, pk=None):
        club = self.get_object()
        if not has_permission(request.user, club, "site"):
            return Response({"detail": "許可なし"}, status=status.HTTP_403_FORBIDDEN)

        section_id = request.data.get("section_id")
        layout = request.data.get("layout")
    
        if not section_id or not isinstance(layout, dict):
            return Response(
                {"detail": "section_id and layout are required"},
                status=status.HTTP_400_BAD_REQUEST
            )
    
        try:
            page_content = json.loads(club.page_content)
        except Exception:
            return Response(
                {"detail": "Invalid page_content"},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )
    
        section = page_content.get("sections", {}).get(str(section_id))
    
        if not section:
            return Response(
                {"detail": "Section not found"},
                status=status.HTTP_404_NOT_FOUND
            )
    
        if section.get("type") != "custom":
            return Response(
                {"detail": "Only custom sections can have layouts"},
                status=status.HTTP_400_BAD_REQUEST
            )
    
        section["layout"] = layout
    
        club.page_content = json.dumps(page_content)
        club.save()
    
        serializer = self.get_serializer(club, context={"request": request})
        return Response(serializer.data, status=status.HTTP_200_OK)
    
    

    @action(detail=True, methods=["patch"], url_path="schedule-shape")
    def schedule_shape(self, request, pk=None):
        """Set how one schedule section lays out its classes. Only the shape
        changes; the lessons, text and colours stay as they are."""
        club = self.get_object()
        if not has_permission(request.user, club, "lessons"):
            return Response({"detail": "許可なし"}, status=status.HTTP_403_FORBIDDEN)

        section_id = request.data.get("section_id")
        shape = request.data.get("shape")
        if section_id in (None, "") or not is_schedule_shape(shape):
            return Response(
                {"detail": "section_id and a valid shape are required"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            page_content = json.loads(club.page_content or "{}")
        except (TypeError, ValueError):
            return Response(
                {"detail": "Invalid page_content"},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        sections = page_content.get("sections") or {}
        section = sections.get(str(section_id)) if isinstance(sections, dict) else None
        if not isinstance(section, dict) or section.get("type") != "schedule":
            return Response({"detail": "Schedule not found"}, status=status.HTTP_404_NOT_FOUND)

        section["shape"] = shape
        club.page_content = json.dumps(page_content, ensure_ascii=False)
        club.save(update_fields=["page_content"])

        serializer = self.get_serializer(club, context={"request": request})
        return Response(serializer.data, status=status.HTTP_200_OK)

    @action(detail=True, methods=["post"], url_path="finish-event")
    def finish_event(self, request, pk=None):
        club = self.get_object()
        if not has_permission(request.user, club, "events"):
            return Response(
                {"detail": "このイベントを終了する権限がありません。"},
                status=status.HTTP_403_FORBIDDEN,
            )
        try:
            finish_section_event(
                club=club,
                event_id=request.data.get("event_id"),
                visibility=request.data.get("visibility"),
            )
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response({"ok": True})

    @action(detail=True, methods=["post"], url_path="pause-event")
    def pause_event(self, request, pk=None):
        club = self.get_object()
        if not has_permission(request.user, club, "events"):
            return Response(
                {"detail": "予約受付を変更する権限がありません。"},
                status=status.HTTP_403_FORBIDDEN,
            )
        try:
            set_event_reservations_paused(
                club=club,
                event_id=request.data.get("event_id"),
                paused=bool(request.data.get("paused")),
            )
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response({"ok": True})

    @action(detail=True, methods=["post"], url_path="cancel-event")
    def cancel_event(self, request, pk=None):
        club = self.get_object()
        if not has_permission(request.user, club, "events"):
            return Response(
                {"detail": "このイベントを中止する権限がありません。"},
                status=status.HTTP_403_FORBIDDEN,
            )
        try:
            cancel_section_event(
                club=club,
                event_id=request.data.get("event_id"),
                reason=request.data.get("reason"),
                visible_until=request.data.get("visible_until"),
            )
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response({"ok": True})

    @action(detail=True, methods=["post"], url_path="update-cancellation")
    def update_cancellation(self, request, pk=None):
        club = self.get_object()
        if not has_permission(request.user, club, "events"):
            return Response(
                {"detail": "中止の内容を変更する権限がありません。"},
                status=status.HTTP_403_FORBIDDEN,
            )
        try:
            update_event_cancellation(
                club=club,
                event_id=request.data.get("event_id"),
                reason=request.data.get("reason"),
                visible_until=request.data.get("visible_until"),
            )
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response({"ok": True})

    @action(detail=True, methods=["post"], url_path="event-visibility")
    def event_visibility(self, request, pk=None):
        club = self.get_object()
        if not has_permission(request.user, club, "events"):
            return Response(
                {"detail": "公開範囲を変更する権限がありません。"},
                status=status.HTTP_403_FORBIDDEN,
            )
        try:
            set_event_archive_visibility(
                club=club,
                event_id=request.data.get("event_id"),
                visibility=request.data.get("visibility"),
            )
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response({"ok": True})

    @action(detail=True, methods=["delete"], url_path="section-video")
    def section_video(self, request, pk=None):
        club = self.get_object()
        if not has_permission(request.user, club, "site"):
            return Response({"detail": "許可なし"}, status=status.HTTP_403_FORBIDDEN)

        _delete_club_video(club)
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(detail=True, methods=["post"], url_path="section-video/start")
    def section_video_start(self, request, pk=None):
        """Open an upload the browser sends straight to cloud storage."""
        club = self.get_object()
        if not has_permission(request.user, club, "site"):
            return Response({"detail": "許可なし"}, status=status.HTTP_403_FORBIDDEN)

        try:
            size = int(request.data.get("size"))
        except (TypeError, ValueError):
            size = 0
        if size <= 0:
            return Response({"detail": "動画ファイルがありません。"}, status=status.HTTP_400_BAD_REQUEST)
        if size > VIDEO_MAX_BYTES:
            return Response(
                {"detail": VIDEO_SIZE_MESSAGE, "code": "video_size"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        content_type = video_content_type(
            request.data.get("content_type"), request.data.get("filename")
        )
        if content_type is None:
            return Response(
                {"detail": VIDEO_TYPE_MESSAGE, "code": "video_type"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        extension = ".webm" if content_type == "video/webm" else ".mp4"
        name = club_video_upload_to(ClubVideo(club=club), f"video{extension}")
        # Cloud storage only accepts the upload from the page that asked for it.
        origin = request.headers.get("Origin") or f"https://{request.get_host()}"
        blob = default_storage.bucket.blob(name)
        blob.cache_control = VIDEO_CACHE_CONTROL
        upload_url = blob.create_resumable_upload_session(
            content_type=content_type,
            size=size,
            origin=origin,
        )
        token = signing.dumps({"club": club.id, "name": name}, salt=VIDEO_UPLOAD_SALT)
        return Response({"upload_url": upload_url, "token": token, "content_type": content_type})

    @action(detail=True, methods=["post"], url_path="section-video/finish")
    def section_video_finish(self, request, pk=None):
        """Put an uploaded video on the site and drop the one it replaces."""
        club = self.get_object()
        if not has_permission(request.user, club, "site"):
            return Response({"detail": "許可なし"}, status=status.HTTP_403_FORBIDDEN)

        failed = Response(
            {"detail": VIDEO_UPLOAD_FAILED_MESSAGE}, status=status.HTTP_400_BAD_REQUEST
        )
        try:
            ticket = signing.loads(
                str(request.data.get("token") or ""),
                salt=VIDEO_UPLOAD_SALT,
                max_age=VIDEO_UPLOAD_MAX_AGE,
            )
        except signing.BadSignature:
            return failed
        if ticket.get("club") != club.id:
            return failed
        name = ticket.get("name")
        blob = default_storage.bucket.get_blob(name)
        if blob is None:
            return failed
        if blob.size > VIDEO_MAX_BYTES:
            blob.delete()
            return Response(
                {"detail": VIDEO_SIZE_MESSAGE, "code": "video_size"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        video = ClubVideo.objects.filter(club=club).first()
        old_name = video.file.name if video is not None and video.file else ""
        if video is None:
            video = ClubVideo(club=club)
        video.file = name
        video.save()
        if old_name and old_name != video.file.name:
            try:
                video.file.storage.delete(old_name)
            except Exception:
                logging.getLogger(__name__).exception("replaced club video was not removed from storage")
        url = video.file.url
        page = _page_dict(club)
        if page is not None and sync_video_url(page, url):
            _save_page(club, page)
        return Response({"url": url})

    @action(detail=True, methods=["post"], url_path="mutate_page_section")
    def mutate_page_section(self, request, pk=None):
      with transaction.atomic():
        club = self.get_object()

        action_type = request.data.get("action")
        section_id = request.data.get("section")  # only for remove
        title = request.data.get("title", "")
        profile_title = request.data.get("profile_title", "")
        style = request.data.get("style")
        requested_order = request.data.get("order")
        section_type = request.data.get("type", "custom")
        icon = request.data.get("icon")

        ALLOWED_TYPES = {"custom", "schedule", "join", "member", "teacher", "slideshow", "header", "memberplans", "event", "inquiry", "video", "news", "merch"}

        if action_type not in {"add", "remove", "edit", "add_slide", "remove_slide", "update_slide", "set_sticky_nav"}:
            return Response(
                {"detail": "Invalid action"},
                status=status.HTTP_400_BAD_REQUEST
            )

        if action_type == "add" and section_type not in ALLOWED_TYPES:
            return Response(
                {"detail": "Invalid section type"},
                status=status.HTTP_400_BAD_REQUEST
            )

        try:
            page_content = json.loads(club.page_content) if club.page_content else {
                "version": 1,
                "next_section_id": 1,
                "sections": {}
            }
        except json.JSONDecodeError:
            return Response(
                {"detail": "Invalid page_content JSON"},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )

        sections = page_content.setdefault("sections", {})
        next_id = page_content.setdefault("next_section_id", 1)
        target = sections.get(str(section_id)) if section_id else None
        touches_event = (
            (action_type == "add" and section_type == "event")
            or (target and target.get("type") == "event")
        )
        needed = "events" if touches_event else "site"
        if not has_permission(request.user, club, needed):
            return Response({"detail": "許可なし"}, status=status.HTTP_403_FORBIDDEN)

        # Convert to list for ordering logic
        section_list = list(sections.values())

        def _numbered_sections(items):
            """Sections that take a 表示順 slot.

            A header stored at 0 stands outside the sequence. An older header
            that still has a positive order stays in it.
            """
            header_aside = any(
                item.get("type") == "header" and int(item.get("order") or 0) < 1
                for item in items
            )
            if not header_aside:
                return items
            return [item for item in items if item.get("type") != "header"]

        # ----- RULE ENFORCEMENT -----

        has_join = any(
            s.get("type") == "join"
            for s in section_list
        )

        if action_type == "add" and section_type in {"member", "teacher"} and not has_join:
            return Response(
                {"detail": "Join section is required before adding this section"},
                status=status.HTTP_400_BAD_REQUEST
            )

        # Prevent duplicate system sections

        if action_type == "add" and section_type == "news":
            if any(s.get("type") == "news" for s in section_list):
                return Response(
                    {"detail": "ニュースは1つまでです。", "code": "news_section_limit"},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        if action_type == "add" and section_type == "video":
            if any(s.get("type") == "video" for s in section_list):
                return Response(
                    {"detail": VIDEO_SECTION_MESSAGE, "code": "video_section_limit"},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        UNIQUE_TYPES = {"join", "member", "teacher", "header", "memberplans", "inquiry", "merch"}
        if action_type == "add" and section_type in UNIQUE_TYPES:
            if any(s.get("type") == section_type for s in section_list):
                return Response(
                    {"detail": "This section type already exists"},
                    status=status.HTTP_400_BAD_REQUEST
                )

        # ----- ADD SECTION -----
        if action_type == "add":
            # The header is not part of 表示順. It stays at 0 and does not take a slot.
            if section_type == "header":
                order = 0
            else:
                pool = _numbered_sections(section_list)
                try:
                    order = int(requested_order)
                except (TypeError, ValueError):
                    order = len(pool) + 1

                order = max(1, min(order, len(pool) + 1))

                for section in pool:
                    if section["order"] >= order:
                        section["order"] += 1

            new_id = next_id
            page_content["next_section_id"] = new_id + 1

            base_slug = slugify(title or f"section-{new_id}")

            existing_slugs = {s.get("slug") for s in section_list if s.get("slug")}
            slug = base_slug
            i = 2
            while slug in existing_slugs:
                slug = f"{base_slug}-{i}"
                i += 1

            new_section = {
                "id": new_id,
                "order": order,
                "title": title or f"Section {new_id}",
                "type": section_type,
                "slug": slug,
            }
            if section_type == "member":
                new_section["profile_title"] = (profile_title or "").strip() or "プロフィール"
            if style:
                new_section["style"] = style
            if icon:
                new_section["icon"] = icon

            show_in_menu = request.data.get("show_in_menu")
            if section_type != "header" and isinstance(show_in_menu, bool):
                new_section["show_in_menu"] = show_in_menu
            elif section_type == "inquiry":
                new_section["show_in_menu"] = False

            # News sits in the home page scroll unless the owner gives it a page.
            if section_type == "news":
                new_section["own_page"] = request.data.get("own_page") is True

            # Only custom sections get editable content
            if section_type == "custom":
                new_section["layout"] = {
                    "version": 2,
                    "boxes": []
                }

            if section_type == "header":
                header_data = request.data.get("header", {})

                new_section["header"] = {
                    "logo": header_data.get("logo"),
                    "logoHeight": header_data.get("logoHeight", 40),
                    "title": header_data.get("title", ""),
                    "subtitle": header_data.get("subtitle", ""),
                    "transparent": header_data.get("transparent", False),
                    "collapseAllNav": header_data.get("collapseAllNav", False),
                }

            if section_type == "slideshow":
                slides = request.data.get("slides")

                if isinstance(slides, list) and len(slides) >= 1:
                    new_section["slides"] = slides
                else:
                    new_section["slides"] = [
                        {
                            "id": str(uuid.uuid4()),
                            "image": None,
                            "heading": "New Slide",
                            "subheading": "",
                            "buttonText": "",
                            "buttonLink": "",
                            "buttonSectionId": None,
                            "buttonBoxId": None,
                            "textAlign": "center"
                        }
                    ]

            if section_type == "video":
                video = ClubVideo.objects.filter(club=club).first()
                new_section["video_url"] = video.file.url if video is not None and video.file else None

            if section_type == "news":
                try:
                    _save_news_categories(club, request.data.get("news_categories"))
                except ValueError as exc:
                    transaction.set_rollback(True)
                    return Response(
                        {"detail": str(exc)},
                        status=status.HTTP_400_BAD_REQUEST,
                    )

            if section_type == "event":
                try:
                    save_section_event(
                        club=club,
                        section_id=new_id,
                        title=title,
                        payload=request.data.get("event") or {},
                    )
                except ValueError as exc:
                    transaction.set_rollback(True)
                    return Response(
                        {"detail": str(exc)},
                        status=status.HTTP_400_BAD_REQUEST,
                    )
            
            section_list.append(new_section)

        


        elif action_type == "edit":
            if not section_id or str(section_id) not in sections:
                return Response(
                    {"detail": "Section does not exist"},
                    status=status.HTTP_400_BAD_REQUEST
                )
        
            section = sections[str(section_id)]
            old_order = section["order"]

            if title and title != section.get("title"):
                old_slug = section.get("slug")
            
                # Build a set of all used slugs (current + previous) except this section
                existing_slugs = set()
                for s in section_list:
                    if s["id"] == section["id"]:
                        continue
                    if "slug" in s and s["slug"]:
                        existing_slugs.add(s["slug"])
                    if "previous_slugs" in s:
                        existing_slugs.update(s["previous_slugs"])
            
                # Generate a unique slug
                base_slug = slugify(title)
                slug = base_slug
                i = 2
                while slug in existing_slugs:
                    slug = f"{base_slug}-{i}"
                    i += 1
            
                # Save old slug in previous_slugs
                previous_slugs = section.setdefault("previous_slugs", [])
                if old_slug and old_slug != slug and old_slug not in previous_slugs:
                    previous_slugs.append(old_slug)
            
                section["slug"] = slug        

            # ---- title update ----
            if title:
                section["title"] = title

            if section.get("type") == "member" and "profile_title" in request.data:
                section["profile_title"] = (profile_title or "").strip() or "プロフィール"

            if section.get("type") == "news" and "news_categories" in request.data:
                try:
                    _save_news_categories(club, request.data.get("news_categories"))
                except ValueError as exc:
                    transaction.set_rollback(True)
                    return Response(
                        {"detail": str(exc)},
                        status=status.HTTP_400_BAD_REQUEST,
                    )

            if section.get("type") == "event" and "event" in request.data:
                try:
                    save_section_event(
                        club=club,
                        section_id=section["id"],
                        title=section.get("title") or title,
                        payload=request.data.get("event") or {},
                    )
                except ValueError as exc:
                    transaction.set_rollback(True)
                    return Response(
                        {"detail": str(exc)},
                        status=status.HTTP_400_BAD_REQUEST,
                    )
            
            if style is not None:
                section["style"] = style
            
            if "icon" in request.data:
                section["icon"] = icon

            show_in_menu = request.data.get("show_in_menu")
            if section.get("type") != "header" and isinstance(show_in_menu, bool):
                section["show_in_menu"] = show_in_menu

            own_page = request.data.get("own_page")
            if section.get("type") == "news" and isinstance(own_page, bool):
                section["own_page"] = own_page

            if section.get("type") == "header" and "header" in request.data:
                header_data = request.data.get("header")

                if isinstance(header_data, dict):
                    section["header"] = {
                        "logo": header_data.get("logo"),
                        "logoHeight": header_data.get("logoHeight", 40),
                        "title": header_data.get("title", ""),
                        "subtitle": header_data.get("subtitle", ""),
                        "transparent": header_data.get("transparent", False),
                        "collapseAllNav": header_data.get("collapseAllNav", False),
                    }

            # ---- slideshow slides update ----
            if section.get("type") == "slideshow" and "slides" in request.data:
                slides = request.data.get("slides")
            
                if isinstance(slides, list) and len(slides) >= 1:
                    section["slides"] = slides
                else:
                    return Response(
                        {"detail": "Slideshow must contain at least one slide"},
                        status=status.HTTP_400_BAD_REQUEST
                    )

            if section.get("type") == "video":
                # A template clip lives only in the page. Leave that address
                # alone unless this club has uploaded its own file.
                video = ClubVideo.objects.filter(club=club).first()
                if video is not None and video.file:
                    section["video_url"] = video.file.url
                    
            # The header has no 表示順, so editing it does not move other sections.
            if section.get("type") != "header":
                try:
                    new_order = int(requested_order)
                except (TypeError, ValueError):
                    new_order = old_order

                pool = _numbered_sections(section_list)
                new_order = max(1, min(new_order, len(pool)))

                if new_order != old_order:
                    for s in pool:
                        if s["id"] == section["id"]:
                            continue

                        if new_order > old_order:
                            if old_order < s["order"] <= new_order:
                                s["order"] -= 1
                        else:
                            if new_order <= s["order"] < old_order:
                                s["order"] += 1

                    section["order"] = new_order
        
        
        # ----- ADD SLIDE -----
        elif action_type == "add_slide":
            if not section_id or str(section_id) not in sections:
                return Response(
                    {"detail": "Section does not exist"},
                    status=status.HTTP_400_BAD_REQUEST
                )

            section = sections[str(section_id)]

            if section.get("type") != "slideshow":
                return Response(
                    {"detail": "Not a slideshow section"},
                    status=status.HTTP_400_BAD_REQUEST
                )

            slides = section.setdefault("slides", [])

            slides.append({
                "id": str(uuid.uuid4()),
                "image": None,
                "heading": "New Slide",
                "subheading": "",
                "buttonText": "",
                "buttonLink": "",
                "textAlign": "center"
            })


        # ----- REMOVE SLIDE -----
        elif action_type == "remove_slide":
            slide_id = request.data.get("slide_id")

            if not section_id or str(section_id) not in sections:
                return Response(
                    {"detail": "Section does not exist"},
                    status=status.HTTP_400_BAD_REQUEST
                )

            section = sections[str(section_id)]

            if section.get("type") != "slideshow":
                return Response(
                    {"detail": "Not a slideshow section"},
                    status=status.HTTP_400_BAD_REQUEST
                )

            slides = section.get("slides", [])

            if len(slides) <= 1:
                return Response(
                    {"detail": "Slideshow must have at least one slide"},
                    status=status.HTTP_400_BAD_REQUEST
                )

            section["slides"] = [
                s for s in slides if str(s.get("id")) != str(slide_id)
            ]


        # ----- UPDATE SLIDE -----
        elif action_type == "update_slide":
            slide_id = request.data.get("slide_id")
            field = request.data.get("field")
            value = request.data.get("value")

            if not section_id or str(section_id) not in sections:
                return Response(
                    {"detail": "Section does not exist"},
                    status=status.HTTP_400_BAD_REQUEST
                )

            section = sections[str(section_id)]

            if section.get("type") != "slideshow":
                return Response(
                    {"detail": "Not a slideshow section"},
                    status=status.HTTP_400_BAD_REQUEST
                )

            valid_fields = {
                "heading",
                "subheading",
                "image",
                "buttonText",
                "buttonLink",
                "buttonSectionId",   # ADD
                "buttonBoxId",
                "textAlign",
            }

            if field not in valid_fields:
                return Response(
                    {"detail": "Invalid slide field"},
                    status=status.HTTP_400_BAD_REQUEST
                )

            for slide in section.get("slides", []):
                if str(slide.get("id")) == str(slide_id):
                    slide[field] = value

                    # ---- VALIDATION RULES ----

                    section_id_value = slide.get("buttonSectionId")
                    box_id_value = slide.get("buttonBoxId")
            
                    # Normalize empty values to None
                    if not section_id_value:
                        slide["buttonSectionId"] = None
                        slide["buttonBoxId"] = None
            
                    if slide.get("buttonBoxId") and not slide.get("buttonSectionId"):
                        return Response(
                            {"detail": "Box cannot be set without section"},
                            status=status.HTTP_400_BAD_REQUEST
                        )
                    break



        elif action_type == "set_sticky_nav":
            try:
                page_content["sticky_nav"] = clean_sticky_nav(
                    page_content, request.data.get("sticky_nav") or {}
                )
            except ValueError as exc:
                transaction.set_rollback(True)
                return Response(
                    {"detail": str(exc)},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        # ----- REMOVE SECTION -----
        elif action_type == "remove":
            if not section_id or str(section_id) not in sections:
                return Response(
                    {"detail": "Section does not exist"},
                    status=status.HTTP_400_BAD_REQUEST
                )

            removed_section = sections[str(section_id)]
            removed_order = removed_section["order"]

            if removed_section.get("type") == "event":
                Event.objects.filter(
                    club=club,
                    section_id=removed_section["id"],
                ).delete()

            if removed_section.get("type") == "video":
                _delete_club_video(club)

            if removed_section.get("type") == "schedule":
                # Its lessons keep their reservations and history; with no
                # schedule they are inactive until put into another one.
                Lesson.objects.filter(
                    club=club,
                    section_id=removed_section["id"],
                ).update(section_id=None, inactivated_at=timezone.now())

            if removed_section.get("type") == "past":
                if Event.objects.filter(
                    club=club,
                    section_id=removed_section["id"],
                ).exists():
                    return Response(
                        {"detail": "過去のイベントが残っているため、このセクションは削除できません。"},
                        status=status.HTTP_400_BAD_REQUEST,
                    )

            # Prevent removing join if dependent sections exist
            if removed_section.get("type") == "join":
                if any(
                    s.get("type") in {"member", "teacher"}
                    for s in section_list
                ):
                    return Response(
                        {"detail": "Cannot remove join section while member or teacher sections exist"},
                        status=status.HTTP_400_BAD_REQUEST
                    )

            # Remove section
            section_list = [
                s for s in section_list if s["id"] != int(section_id)
            ]

            # A header at 0 is outside 表示順, so removing it leaves the others put.
            if not (removed_section.get("type") == "header" and int(removed_order or 0) < 1):
                for section in section_list:
                    if section["order"] > removed_order:
                        section["order"] -= 1

        # ----- REBUILD SECTIONS DICT -----
        sections.clear()
        for section in section_list:
            sections[str(section["id"])] = section

        scrub_sticky_nav(page_content)
        club.page_content = json.dumps(page_content)
        club.save()

        serializer = self.get_serializer(club, context={"request": request})
        return Response(serializer.data, status=status.HTTP_200_OK)

    @action(detail=True, methods=["post"], url_path="inquiry")
    def inquiry(self, request, pk=None):
        club = self.get_object()
        if str(request.data.get("company") or "").strip():
            return Response({"ok": True})
        if not _inquiry_allowed(request, club.id):
            return Response(
                {"detail": "送信が続いています。しばらくしてからもう一度お試しください。"},
                status=status.HTTP_429_TOO_MANY_REQUESTS,
            )

        name = _inquiry_text(request.data.get("name"), 80)
        furigana = _inquiry_text(request.data.get("furigana"), 80)
        phone = _inquiry_text(request.data.get("phone_number"), 40)
        email = _inquiry_text(request.data.get("email"), 254)
        header = _inquiry_text(request.data.get("header"), 120).replace("\n", " ").replace("\r", "")
        message = _inquiry_text(request.data.get("message"), 4000)
        if not all([name, furigana, phone, email, header, message]):
            return Response(
                {"detail": "すべての項目を入力してください。"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            validate_email(email)
        except ValidationError:
            return Response(
                {"detail": "メールアドレスの形式が正しくありません。"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        digits = re.sub(r"\D", "", phone)
        if len(digits) < 10 or len(digits) > 15:
            return Response(
                {"detail": "電話番号の形式が正しくありません。"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        from .tasks_emails import send_inquiry_email

        send_inquiry_email.delay(
            club.id, name, furigana, phone, email, header, message
        )
        return Response({"ok": True})

