import stripe
from django.conf import settings
from django.db import transaction

from .charge_amounts import platform_fee_kwargs, platform_fee_yen
from .models import StripeCustomer
import logging
logger = logging.getLogger(__name__)

stripe.api_key = settings.STRIPE_SECRET_KEY


def apply_platform_fee_to_draft_invoice(invoice, *, stripe_account):
    """Take 1% of a connected-account invoice before it is finalized.

    Stripe only accepts application_fee_amount on a draft invoice, and
    rejects an explicit fee of 0. A fee already copied onto a finalized
    invoice is left alone.
    """
    status = getattr(invoice, "status", None)
    if status != "draft":
        return invoice

    fee = platform_fee_yen(getattr(invoice, "amount_due", 0))
    if fee <= 0:
        return invoice

    return stripe.Invoice.modify(
        invoice.id,
        application_fee_amount=fee,
        stripe_account=stripe_account,
    )


def create_customer(name, metadata, *, stripe_account):
    return stripe.Customer.create(
        name=name,
        metadata=metadata,
        stripe_account=stripe_account,
    )


def _customer_has_subscription(customer_id, *, stripe_account):
    """True when the customer holds a subscription that is not canceled."""
    try:
        subscriptions = stripe.Subscription.list(
            customer=customer_id,
            limit=1,
            stripe_account=stripe_account,
        )
        return bool(subscriptions.data)
    except Exception:
        logger.warning(
            "[STRIPE CUSTOMER] Subscription check failed customer=%s",
            customer_id,
            exc_info=True,
        )
        return False


def find_stripe_customer_by_metadata(user, club):
    """Return the live customer already tied to this user and club, or None.

    Customers are created with user_id and club_id metadata, so a row
    that lost its id can be re-linked instead of duplicated. When
    several match, the oldest one holding a subscription wins, and
    without any subscription the oldest one wins. A failed search counts
    as "nothing found" and the caller creates a customer.
    """
    try:
        results = stripe.Customer.search(
            query=(
                f"metadata['user_id']:'{user.id}' "
                f"AND metadata['club_id']:'{club.id}'"
            ),
            limit=100,
            stripe_account=club.stripe_account_id,
        )
        customers = sorted(
            (c for c in results.data if not c.get("deleted", False)),
            key=lambda c: c.get("created") or 0,
        )
        if len(customers) <= 1:
            return customers[0] if customers else None

        for customer in customers:
            if _customer_has_subscription(
                customer.id,
                stripe_account=club.stripe_account_id,
            ):
                return customer
        return customers[0]
    except Exception:
        logger.warning(
            "[STRIPE CUSTOMER] Metadata lookup failed user=%s club=%s",
            user.id,
            club.id,
            exc_info=True,
        )
    return None


def get_or_create_stripe_customer(user, club):
    with transaction.atomic():
        obj, _ = (
            StripeCustomer.objects
            .select_for_update()
            .get_or_create(
                user=user,
                club=club,
            )
        )

        # ---------------------------------------------------------
        # Existing local customer ID
        # ---------------------------------------------------------

        replaced_customer_id = obj.stripe_customer_id

        if obj.stripe_customer_id:

            try:
                customer = stripe.Customer.retrieve(
                    obj.stripe_customer_id,
                    stripe_account=club.stripe_account_id,
                )

                # Stripe can return a deleted customer object.
                if not customer.get("deleted", False):
                    return obj

                logger.warning(
                    "[STRIPE CUSTOMER] Customer %s is deleted. "
                    "Creating replacement.",
                    obj.stripe_customer_id,
                )

            except stripe.error.InvalidRequestError as exc:

                # Stripe returns resource_missing for:
                # "No such customer: 'cus_...'"
                if getattr(exc, "code", None) != "resource_missing":
                    raise

                logger.warning(
                    "[STRIPE CUSTOMER] Customer %s no longer exists "
                    "in Stripe account %s. Creating replacement.",
                    obj.stripe_customer_id,
                    club.stripe_account_id,
                )

        # ---------------------------------------------------------
        # No valid Stripe customer → re-link one found by metadata
        # ---------------------------------------------------------

        customer = find_stripe_customer_by_metadata(user, club)

        # ---------------------------------------------------------
        # Nothing found → create one
        # ---------------------------------------------------------

        if customer is None:
            # A replacement gets its own key so Stripe cannot hand back
            # the customer it is replacing.
            idempotency_key = f"create_customer_{user.id}_{club.id}"
            if replaced_customer_id:
                idempotency_key += f"_after_{replaced_customer_id}"

            customer = stripe.Customer.create(
                email=user.email,
                metadata={
                    "user_id": user.id,
                    "club_id": club.id,
                },
                stripe_account=club.stripe_account_id,
                idempotency_key=idempotency_key[:255],
            )

        # ---------------------------------------------------------
        # Update existing local row OR populate newly-created row
        # ---------------------------------------------------------

        obj.stripe_customer_id = customer.id
        obj.save(update_fields=["stripe_customer_id"])

        return obj


def default_saved_card(user, club):
    """The logged-in user's default card at this club, or None.

    One rule for the "pay now with the saved card" label and for the
    charge itself. Only reads: it never creates a customer, so a user
    with no customer row has no card. Returns a dict with customer_id,
    payment_method_id, brand and last4.
    """
    if (
        user is None
        or not getattr(user, "is_authenticated", False)
        or not club.stripe_account_id
    ):
        return None

    row = (
        StripeCustomer.objects
        .filter(user=user, club=club)
        .exclude(stripe_customer_id="")
        .first()
    )
    if row is None:
        return None

    try:
        customer = stripe.Customer.retrieve(
            row.stripe_customer_id,
            expand=["invoice_settings.default_payment_method"],
            stripe_account=club.stripe_account_id,
        )
        if customer.get("deleted", False):
            return None

        payment_method = (
            customer.get("invoice_settings") or {}
        ).get("default_payment_method")
        if isinstance(payment_method, str):
            payment_method = stripe.PaymentMethod.retrieve(
                payment_method,
                stripe_account=club.stripe_account_id,
            )
    except stripe.error.StripeError:
        logger.warning(
            "[SAVED CARD] Lookup failed user=%s club=%s",
            user.id,
            club.id,
            exc_info=True,
        )
        return None

    card = (payment_method or {}).get("card")
    if not card:
        return None

    return {
        "customer_id": row.stripe_customer_id,
        "payment_method_id": payment_method["id"],
        "brand": card.get("brand") or "",
        "last4": card.get("last4") or "",
    }


def charge_default_card(
    user,
    club,
    *,
    amount,
    metadata,
    idempotency_key,
    currency="jpy",
):
    """Charge the user's default card without Checkout.

    Returns the succeeded PaymentIntent. A declined card or one that
    needs extra authentication returns None so the caller can open
    Checkout instead. Other Stripe errors raise, because the charge may
    have gone through and a second payment must not follow.
    """
    card = default_saved_card(user, club)
    if card is None:
        return None

    try:
        intent = stripe.PaymentIntent.create(
            amount=amount,
            currency=currency,
            **platform_fee_kwargs(amount),
            customer=card["customer_id"],
            payment_method=card["payment_method_id"],
            off_session=True,
            confirm=True,
            metadata=metadata,
            stripe_account=club.stripe_account_id,
            idempotency_key=idempotency_key,
        )
    except (stripe.error.CardError, stripe.error.InvalidRequestError):
        # Warning level, so the reason reaches the server log.
        logger.warning(
            "[SAVED CARD] Charge declined user=%s club=%s",
            user.id,
            club.id,
            exc_info=True,
        )
        return None

    if intent.status != "succeeded":
        logger.warning(
            "[SAVED CARD] Charge not completed status=%s user=%s club=%s",
            intent.status,
            user.id,
            club.id,
        )
        return None
    return intent


def saved_card_checkout_options(stripe_customer_id):
    """Checkout kwargs that show Stripe's optional "save my card" checkbox.

    The checkbox needs a Stripe customer to save the card on, so guest
    checkouts get nothing. Payments in subscription mode save the card
    on their own and do not use this.
    """
    if not stripe_customer_id:
        return {}
    return {
        "saved_payment_method_options": {
            "payment_method_save": "enabled",
        },
    }


def save_default_card_from_checkout(session, *, stripe_account):
    """Make the card used in a completed Checkout the customer's default.

    Subscription checkouts always save their card, so it becomes the
    default. One-off payments only change it when the buyer ticked the
    save checkbox, which leaves the card attached to the customer with
    allow_redisplay "always".

    Returns the payment method id that became the default, or None.
    """
    customer_id = session.get("customer")
    if not customer_id:
        return None

    mode = session.get("mode")
    payment_method_id = None

    if mode == "subscription":
        subscription_id = session.get("subscription")
        if not subscription_id:
            return None

        subscription = stripe.Subscription.retrieve(
            subscription_id,
            stripe_account=stripe_account,
        )
        payment_method_id = subscription.get("default_payment_method")

        if not payment_method_id:
            saved = stripe.PaymentMethod.list(
                customer=customer_id,
                type="card",
                limit=1,
                stripe_account=stripe_account,
            )
            if saved.data:
                payment_method_id = saved.data[0].id

    elif mode == "payment":
        payment_intent_id = session.get("payment_intent")
        if session.get("payment_status") != "paid" or not payment_intent_id:
            return None

        payment_intent = stripe.PaymentIntent.retrieve(
            payment_intent_id,
            expand=["payment_method"],
            stripe_account=stripe_account,
        )
        payment_method = payment_intent.get("payment_method")
        if not payment_method:
            return None

        if (
            payment_method.get("customer") != customer_id
            or payment_method.get("allow_redisplay") != "always"
        ):
            return None
        payment_method_id = payment_method.id

    if not payment_method_id:
        return None

    stripe.Customer.modify(
        customer_id,
        invoice_settings={"default_payment_method": payment_method_id},
        stripe_account=stripe_account,
    )
    return payment_method_id