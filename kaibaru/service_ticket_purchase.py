import logging
from datetime import timedelta

import stripe

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from .pricing import calculate_ticket_expiration
from .charge_amounts import normalize_paid_amount, platform_fee_kwargs
from .cash_reservations import resolve_payment_method
from .reservation_checkout_recovery import may_still_appear

from .models import (
    Member,
    TicketPackage,
    TicketPurchase,
    TicketGrant,
)
from .stripe_service import (
    charge_default_card,
    get_or_create_stripe_customer,
    saved_card_checkout_options,
)


logger = logging.getLogger(__name__)

STRIPE_CHECKOUT_MINUTES = 30
# Past the Checkout lifetime, so a pending purchase can be settled.
RECONCILE_AFTER_MINUTES = 31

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


def complete_card_purchase(*, purchase_id, payment_intent_id):
    """Mark a card purchase paid and grant its tickets, once."""
    with transaction.atomic():
        purchase = (
            TicketPurchase.objects
            .select_for_update()
            .get(id=purchase_id)
        )
        if purchase.status in (
            TicketPurchase.Status.PAID,
            TicketPurchase.Status.REFUNDED,
        ):
            return False

        paid_at = timezone.now()
        purchase.status = TicketPurchase.Status.PAID
        purchase.paid_at = paid_at
        if payment_intent_id:
            purchase.stripe_payment_intent_id = payment_intent_id
        purchase.save(
            update_fields=["status", "paid_at", "stripe_payment_intent_id"]
        )

        if purchase.member is None:
            logger.warning(
                "[TICKET PURCHASE] Paid, but the member was deleted. "
                "No tickets granted. purchase=%s",
                purchase.id,
            )
            return True

        package = purchase.package
        TicketGrant.objects.create(
            member=purchase.member,
            ticket_type=package.ticket_type,
            source=TicketGrant.Source.PURCHASE,
            package=package,
            quantity=purchase.quantity,
            expires_at=calculate_ticket_expiration(
                package=package,
                granted_at=paid_at,
            ),
        )
    return True


def _find_card_payment(purchase, stripe_account):
    """Ask Stripe what happened to a card purchase.

    Returns ("paid", payment_intent_id), ("unpaid", None) when the purchase
    can no longer be paid, or ("waiting", None).
    """
    if purchase.stripe_checkout_session_id:
        session = stripe.checkout.Session.retrieve(
            purchase.stripe_checkout_session_id,
            stripe_account=stripe_account,
        )
        if session.get("payment_status") == "paid":
            return "paid", session.get("payment_intent")
        if session.get("status") == "expired":
            return "unpaid", None
        return "waiting", None

    # No Checkout session: a saved card charge, which only Stripe may know
    # about if the app stopped before saving the result.
    intents = list(
        stripe.PaymentIntent.search(
            query=f"metadata['ticket_purchase_id']:'{purchase.id}'",
            limit=10,
            stripe_account=stripe_account,
        ).auto_paging_iter()
    )
    for intent in intents:
        if intent.status == "succeeded":
            return "paid", intent.id
    if any(i.status in ("processing", "requires_capture") for i in intents):
        return "waiting", None
    if may_still_appear(purchase.created_at):
        return "waiting", None
    return "unpaid", None


def reconcile_pending_ticket_purchases(now=None):
    """Settle card ticket purchases that are still pending.

    Covers a missed webhook or a crash after a saved card was charged.
    Pay-in-person requests are marked by the club, so they are left alone.
    """
    now = now or timezone.now()
    stripe.api_key = settings.STRIPE_SECRET_KEY
    purchases = (
        TicketPurchase.objects
        .filter(
            status=TicketPurchase.Status.PENDING,
            payment_method="stripe",
            created_at__lt=now - timedelta(minutes=RECONCILE_AFTER_MINUTES),
        )
        .select_related("package__club")
        .order_by("created_at", "id")
    )

    counts = {"checked": 0, "paid": 0, "canceled": 0, "waiting": 0, "failed": 0}
    for purchase in purchases:
        counts["checked"] += 1
        stripe_account = purchase.package.club.stripe_account_id
        if not stripe_account:
            counts["failed"] += 1
            continue

        try:
            result, payment_intent_id = _find_card_payment(
                purchase, stripe_account
            )
            if result == "paid":
                if complete_card_purchase(
                    purchase_id=purchase.id,
                    payment_intent_id=payment_intent_id,
                ):
                    counts["paid"] += 1
            elif result == "unpaid":
                counts["canceled"] += TicketPurchase.objects.filter(
                    id=purchase.id,
                    status=TicketPurchase.Status.PENDING,
                ).update(status=TicketPurchase.Status.CANCELED)
            else:
                counts["waiting"] += 1
        except Exception:
            # Left pending, so the next run tries again.
            counts["failed"] += 1
            logger.exception(
                "[TICKET PURCHASE RECONCILE] Could not check purchase=%s",
                purchase.id,
            )

    return counts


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
        user=None,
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

        # The buyer pays, so the card charged is the one the button named.
        payer = user or member.owner

        try:
            stripe_customer = get_or_create_stripe_customer(
                payer,
                club,
            )
        except Exception:
            purchase.delete()
            raise

        # --------------------------------------------------
        # Pay with the buyer's default card when they have one,
        # the same as a shop order. A declined card or one that
        # needs extra authentication falls through to Checkout
        # below.
        # --------------------------------------------------

        payment_intent = charge_default_card(
            payer,
            club,
            amount=purchase.amount,
            currency=purchase.currency,
            metadata={
                "ticket_purchase_id": str(purchase.id),
                "club_id": str(club.id),
                "member_id": str(member.id),
                "ticket_package_id": str(package.id),
                "ticket_type_id": str(ticket_type.id),
            },
            idempotency_key=f"ticket_purchase_{purchase.id}",
        )

        if payment_intent is not None:
            complete_card_purchase(
                purchase_id=purchase.id,
                payment_intent_id=payment_intent.id,
            )

            return {
                "purchase_id": purchase.id,
                "success": True,
                "paid": True,
                "requires_checkout": False,
                "payment_intent_id": payment_intent.id,
            }

        # --------------------------------------------------
        # Stripe Checkout fallback
        # --------------------------------------------------

        logger.warning(
            "[TICKET PURCHASE] No saved card charge, opening Checkout. "
            "purchase=%s payer=%s member_owner=%s",
            purchase.id,
            payer.id,
            member.owner_id,
        )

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