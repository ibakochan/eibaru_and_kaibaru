import stripe

from django.db import transaction
from django.utils import timezone

from .pricing import calculate_ticket_expiration
from .charge_amounts import normalize_paid_amount, platform_fee_kwargs
from .cash_reservations import resolve_payment_method

from .models import (
    Member,
    TicketPackage,
    TicketPurchase,
    TicketGrant,
    Subscription,
)
from .stripe_service import (
    get_or_create_stripe_customer,
    saved_card_checkout_options,
)


STRIPE_CHECKOUT_MINUTES = 30

OWN_HOUSEHOLD_MESSAGE = (
    "自分のアカウントの会員は支払い済みにできません。"
    "ほかの管理人、またはオーナーに記録してもらってください。"
)


def _is_own_household(member, user):
    return user.id in (member.user_id, member.owner_id)


def unpaid_cash_purchase_rows(club, user):
    """Pay-in-person ticket requests waiting to be marked paid or canceled."""
    purchases = (
        TicketPurchase.objects
        .filter(
            package__club=club,
            payment_method="cash",
            status=TicketPurchase.Status.PENDING,
        )
        .select_related("member", "package__ticket_type")
        .order_by("created_at", "id")
    )
    rows = []
    for purchase in purchases:
        member = purchase.member
        own = (
            member is not None
            and club.owner_id != user.id
            and _is_own_household(member, user)
        )
        rows.append({
            "id": purchase.id,
            "member_name": member.full_name if member else purchase.member_name,
            "member_deleted": member is None,
            "package_name": purchase.package.name,
            "ticket_type_name": purchase.package.ticket_type.name,
            "ticket_type_stopped": not purchase.package.ticket_type.active,
            "quantity": purchase.quantity,
            "amount": purchase.amount,
            "created_at": purchase.created_at.isoformat(),
            "can_mark_paid": member is not None and not own,
        })
    return rows


def mark_cash_purchase(*, purchase_id, action, user):
    """Settle a pay-in-person request once: paid grants the tickets."""
    if action not in ("paid", "canceled"):
        raise ValueError("支払い状況の指定が正しくありません。")

    with transaction.atomic():
        purchase = (
            TicketPurchase.objects
            .select_for_update()
            .get(id=purchase_id, payment_method="cash")
        )

        if purchase.status != TicketPurchase.Status.PENDING:
            raise ValueError("この支払い状況はすでに確定しているため、変更できません。")

        if action == "canceled":
            purchase.status = TicketPurchase.Status.CANCELED
            purchase.save(update_fields=["status"])
            return purchase

        member = purchase.member
        if member is None:
            raise ValueError("削除された会員のため、支払い済みにできません。")

        package = purchase.package
        if package.club.owner_id != user.id and _is_own_household(member, user):
            raise ValueError(OWN_HOUSEHOLD_MESSAGE)

        paid_at = timezone.now()
        purchase.status = TicketPurchase.Status.PAID
        purchase.paid_at = paid_at
        purchase.save(update_fields=["status", "paid_at"])

        validity = purchase if purchase.ticket_expiration_mode else package
        TicketGrant.objects.create(
            member=member,
            ticket_type=package.ticket_type,
            source=TicketGrant.Source.PURCHASE,
            package=package,
            quantity=purchase.quantity,
            expires_at=calculate_ticket_expiration(
                plan=validity,
                granted_at=paid_at,
            ),
        )
    return purchase


class TicketPurchaseService:

    @staticmethod
    def _request_cash_purchase(*, package, member, amount):
        """Record a pay-in-person request. Tickets come when it is marked paid."""
        with transaction.atomic():
            # Locking the member keeps a double click from making two requests.
            Member.objects.select_for_update().get(pk=member.pk)

            if TicketPurchase.objects.filter(
                member=member,
                package=package,
                payment_method="cash",
                status=TicketPurchase.Status.PENDING,
            ).exists():
                raise ValueError(
                    "このチケットは現地払いの受付済みです。お支払いが確認されるとチケットが追加されます。"
                )

            purchase = TicketPurchase.objects.create(
                member=member,
                package=package,
                quantity=package.quantity,
                amount=amount,
                currency=package.currency,
                status=TicketPurchase.Status.PENDING,
                payment_method="cash",
                ticket_expiration_mode=package.ticket_expiration_mode,
                ticket_expiration_days=package.ticket_expiration_days,
            )

        return {
            "purchase_id": purchase.id,
            "success": True,
            "paid": False,
            "pay_in_person": True,
            "requires_checkout": False,
        }

    @staticmethod
    def create_purchase(
        *,
        club,
        package,
        member,
        payment_method=None,
    ):
        # --------------------------------------------------
        # Basic validation
        # --------------------------------------------------

        if package.club_id != club.id:
            raise ValueError(
                "このチケットパッケージは指定されたクラブに属していません。"
            )

        if member.club_id != club.id:
            raise ValueError(
                "この会員は指定されたクラブに所属していません。"
            )

        if not package.active:
            raise ValueError(
                "このチケットパッケージは現在販売されていません。"
            )

        ticket_type = package.ticket_type

        if not ticket_type.active:
            raise ValueError(
                "このチケットタイプは現在利用できません。"
            )

        # --------------------------------------------------
        # Make sure this package really belongs to this
        # ticket type / club.
        # --------------------------------------------------

        if ticket_type.club_id != club.id:
            raise ValueError(
                "チケットタイプとクラブが一致していません。"
            )

        # --------------------------------------------------
        # Member eligibility
        #
        # Ticket types are only available to members whose
        # membership plan matches one of the eligible plans.
        # --------------------------------------------------

        eligible_plan_ids = set(
            ticket_type.eligible_plans.values_list(
                "id",
                flat=True,
            )
        )

        if not eligible_plan_ids:
            raise ValueError(
                "このチケットには利用可能なプランが設定されていません。"
            )

        member_plan_ids = set(
            member.subscription_items
            .filter(
                deleted_at__isnull=True,
                subscription__status__in=[
                    "active",
                    "trialing",
                    "pending",
                ],
            )
            .values_list(
                "plan_id",
                flat=True,
            )
        )

        # The member already has every plan that this
        # ticket type covers, so the ticket is unnecessary.
        has_all_eligible_plans = eligible_plan_ids.issubset(
            member_plan_ids
        )

        if has_all_eligible_plans:
            raise ValueError(
                "現在加入している会員プランですべての対象プランを利用できるため、"
                "このチケットを購入することはできません。"
            )

        # --------------------------------------------------
        # Stripe configuration
        #
        # A 0 yen package is granted immediately and does
        # not need a connected Stripe account.
        # --------------------------------------------------

        charged_amount = normalize_paid_amount(
            package.price,
            allow_free=True,
        )

        method = resolve_payment_method(
            club=club,
            option=package.payment_options,
            requested=payment_method,
            amount=charged_amount,
            subject="チケット",
        )

        if method == "cash":
            return TicketPurchaseService._request_cash_purchase(
                package=package,
                member=member,
                amount=charged_amount,
            )

        if charged_amount > 0 and not club.stripe_account_id:
            raise ValueError(
                "このクラブではオンライン決済が設定されていません。"
            )

        if not member.owner:
            raise ValueError(
                "この会員には決済用アカウントが登録されていません。"
            )

        email = (
            member.owner.email or ""
        ).strip().lower()

        if not email:
            raise ValueError(
                "会員アカウントにメールアドレスが登録されていません。"
            )

        # --------------------------------------------------
        # Create local purchase first.
        #
        # The purchase itself is the idempotency anchor.
        # --------------------------------------------------

        with transaction.atomic():

            purchase = TicketPurchase.objects.create(
                member=member,
                package=package,
                quantity=package.quantity,
                amount=charged_amount,
                currency=package.currency,
                status=TicketPurchase.Status.PENDING,
            )

        if purchase.amount == 0:
            paid_at = timezone.now()
            with transaction.atomic():
                purchase.status = TicketPurchase.Status.PAID
                purchase.paid_at = paid_at
                purchase.save(update_fields=["status", "paid_at"])
                TicketGrant.objects.create(
                    member=member,
                    ticket_type=package.ticket_type,
                    source=TicketGrant.Source.PURCHASE,
                    package=package,
                    quantity=package.quantity,
                    expires_at=calculate_ticket_expiration(
                        package=package,
                        granted_at=paid_at,
                    ),
                )
            return {
                "purchase_id": purchase.id,
                "success": True,
                "paid": True,
                "requires_checkout": False,
            }

        # --------------------------------------------------
        # Stripe customer
        #
        # The owner is required above, so this always
        # attaches the purchase to the same customer
        # used by the other club payments.
        # --------------------------------------------------

        try:
            stripe_customer = get_or_create_stripe_customer(
                member.owner,
                club,
            )
        except Exception:
            purchase.delete()
            raise

        # --------------------------------------------------
        # Only use the saved Stripe payment method when
        # the member's account owner has an active Stripe
        # subscription for this club.
        #
        # A stale StripeCustomer from a previous Stripe
        # subscription must not be enough by itself.
        # The member themselves does not need a plan item.
        # --------------------------------------------------

        stripe_subscription = (
            Subscription.objects
            .filter(
                owner=member.owner,
                club=club,
                billing_method="stripe",
                status="active",
            )
            .first()
        )

        if (
            stripe_customer
            and stripe_subscription
        ):

            try:

                stripe_customer_obj = (
                    stripe.Customer.retrieve(
                        stripe_customer.stripe_customer_id,
                        expand=[
                            "invoice_settings.default_payment_method"
                        ],
                        stripe_account=(
                            club.stripe_account_id
                        ),
                    )
                )

                default_payment_method = (
                    stripe_customer_obj
                    .get("invoice_settings", {})
                    .get("default_payment_method")
                )

                if default_payment_method:

                    payment_method_id = (
                        default_payment_method["id"]
                        if isinstance(
                            default_payment_method,
                            dict,
                        )
                        else default_payment_method
                    )

                    payment_intent = (
                        stripe.PaymentIntent.create(
                            amount=purchase.amount,
                            currency=purchase.currency,
                            **platform_fee_kwargs(purchase.amount),
                            customer=(
                                stripe_customer
                                .stripe_customer_id
                            ),
                            payment_method=(
                                payment_method_id
                            ),
                            off_session=True,
                            confirm=True,
                            metadata={
                                "ticket_purchase_id":
                                    str(purchase.id),
                                "club_id":
                                    str(club.id),
                                "member_id":
                                    str(member.id),
                                "ticket_package_id":
                                    str(package.id),
                                "ticket_type_id":
                                    str(ticket_type.id),
                            },
                            stripe_account=(
                                club.stripe_account_id
                            ),
                            idempotency_key=(
                                f"ticket_purchase_"
                                f"{purchase.id}"
                            ),
                        )
                    )

                    if (
                        payment_intent.status
                        == "succeeded"
                    ):

                        with transaction.atomic():

                            locked_purchase = (
                                TicketPurchase.objects
                                .select_for_update()
                                .get(
                                    id=purchase.id
                                )
                            )

                            locked_purchase.status = (
                                TicketPurchase.Status.PAID
                            )

                            paid_at = timezone.now()

                            locked_purchase.paid_at = paid_at

                            locked_purchase.stripe_payment_intent_id = (
                                payment_intent.id
                            )

                            locked_purchase.save(
                                update_fields=[
                                    "status",
                                    "paid_at",
                                    "stripe_payment_intent_id",
                                ]
                            )

                            TicketGrant.objects.create(
                                member=member,
                                ticket_type=ticket_type,
                                source=(
                                    TicketGrant.Source.PURCHASE
                                ),
                                package=package,
                                quantity=package.quantity,
                                expires_at=calculate_ticket_expiration(
                                    package=package,
                                    granted_at=paid_at,
                                ),
                            )

                        return {
                            "purchase_id":
                                purchase.id,
                            "success": True,
                            "paid": True,
                            "requires_checkout": False,
                            "payment_intent_id":
                                payment_intent.id,
                        }

            except (
                stripe.error.CardError,
                stripe.error.InvalidRequestError,
            ):
                # Saved card failed → fall back to Checkout.
                pass

        # --------------------------------------------------
        # Stripe Checkout fallback
        # --------------------------------------------------

        try:

            session_kwargs = {
                "mode": "payment",

                "payment_method_types": [
                    "card",
                ],

                "expires_at": int(
                    (
                        timezone.now()
                        + timezone.timedelta(
                            minutes=
                            STRIPE_CHECKOUT_MINUTES
                        )
                    ).timestamp()
                ),

                "line_items": [
                    {
                        "price_data": {
                            "currency": purchase.currency,
                            "unit_amount": purchase.amount,
                            "product_data": {
                                "name": package.name or "チケット",
                            },
                        },
                        "quantity": 1,
                    }
                ],

                "metadata": {
                    "ticket_purchase_id":
                        str(purchase.id),
                    "club_id":
                        str(club.id),
                    "member_id":
                        str(member.id),
                    "ticket_package_id":
                        str(package.id),
                    "ticket_type_id":
                        str(ticket_type.id),
                },

                # Also put the metadata on the PaymentIntent.
                # This makes payment_intent.succeeded useful
                # for reconciliation if needed.
                "payment_intent_data": {
                    "metadata": {
                        "ticket_purchase_id":
                            str(purchase.id),
                        "club_id":
                            str(club.id),
                        "member_id":
                            str(member.id),
                        "ticket_package_id":
                            str(package.id),
                        "ticket_type_id":
                            str(ticket_type.id),
                    },
                    **platform_fee_kwargs(purchase.amount),
                },

                "success_url": (
                    f"https://"
                    f"{club.subdomain}"
                    f".kaibaru.jp/"
                    f"?ticket_purchase=success"
                    f"&purchase_id={purchase.id}"
                ),

                "cancel_url": (
                    f"https://"
                    f"{club.subdomain}"
                    f".kaibaru.jp/"
                    f"?ticket_purchase=cancel"
                    f"&purchase_id={purchase.id}"
                ),

                "stripe_account":
                    club.stripe_account_id,

                "idempotency_key": (
                    f"ticket_purchase_checkout_"
                    f"{purchase.id}"
                ),

                "customer": (
                    stripe_customer
                    .stripe_customer_id
                ),

                **saved_card_checkout_options(
                    stripe_customer.stripe_customer_id
                ),
            }

            session = (
                stripe.checkout.Session.create(
                    **session_kwargs
                )
            )

        except Exception:
            purchase.delete()
            raise

        purchase.stripe_checkout_session_id = (
            session.id
        )

        purchase.save(
            update_fields=[
                "stripe_checkout_session_id"
            ]
        )

        return {
            "purchase_id":
                purchase.id,
            "checkout_session_id":
                session.id,
            "checkout_url":
                session.url,
            "requires_checkout":
                True,
            "paid":
                False,
        }