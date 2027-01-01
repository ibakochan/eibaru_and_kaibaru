"""Shop stock, checkout, cash receipt, and refunds.

A sale holds quantity the same way a reservation holds a spot: an unpaid
card checkout counts for 31 minutes. Cash is taken out of stock when the
order is placed and marked received at the start of the next date.
"""

from __future__ import annotations

import logging
import secrets
from datetime import datetime, time, timedelta

import stripe
from django.conf import settings
from django.db import transaction
from django.db.models import Count, Q, Sum
from django.db.models.functions import ExtractMonth, ExtractYear
from django.utils import timezone

from .charge_amounts import normalize_paid_amount, persisted_charge_amount, platform_fee_kwargs
from .models import Member, MerchOrder, StockItem
from .reservation_checkout_recovery import may_still_appear, read_stripe_payment

logger = logging.getLogger(__name__)

HOLD_MINUTES = 31
CHECKOUT_MINUTES = 30

UNCONFIRMED_MESSAGE = (
    "決済の確認ができませんでした。"
    "購入履歴を確認してから、もう一度お試しください。"
)


class MerchError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.message = message
        self.status = status


def _picture_url(item):
    if not item.picture:
        return ""
    try:
        return item.picture.url
    except Exception:
        return ""


def effective_audience(item):
    return item.audience or item.club.merch_audience or "both"


def effective_payment(item):
    option = item.payment_options or item.club.merch_payment_options or "stripe"
    if not item.club.stripe_account_id and option != "cash":
        return "cash"
    return option


def effective_visitor_auth(item):
    return item.visitor_auth or item.club.merch_visitor_auth or "guest"


def clean_item_fields(*, quantity, quantity_for_sale, price, audience, payment_options, visitor_auth=""):
    if quantity < 0 or quantity_for_sale < 0:
        raise MerchError("数量は0以上にしてください。")
    if quantity_for_sale > quantity:
        raise MerchError("販売数は在庫数より多くできません。")
    if audience not in ("", "both", "members", "visitors"):
        raise MerchError("販売対象の設定が正しくありません。")
    if payment_options not in ("", "stripe", "cash", "both"):
        raise MerchError("支払い方法の設定が正しくありません。")
    if visitor_auth not in ("", "guest", "login_required"):
        raise MerchError("ログインの設定が正しくありません。")
    if quantity_for_sale == 0:
        return price if price not in ("", None) else None
    if price in ("", None):
        raise MerchError("販売するときは料金を入力してください。")
    try:
        price = int(price)
    except (TypeError, ValueError):
        raise MerchError("料金は0円、または50円以上にしてください。")
    if price != 0 and price < 50:
        raise MerchError("料金は0円、または50円以上にしてください。")
    if price < 0:
        raise MerchError("料金は0円、または50円以上にしてください。")
    return price


def _held_quantity(item, now):
    cutoff = now - timedelta(minutes=HOLD_MINUTES)
    held = MerchOrder.objects.filter(
        item=item,
        status=MerchOrder.Status.UNPAID,
        canceled=False,
        stock_taken=False,
        created_at__gte=cutoff,
    ).aggregate(total=Sum("quantity"))["total"]
    return int(held or 0)


def available_for_sale(item, now=None):
    now = now or timezone.now()
    return max(0, int(item.quantity_for_sale or 0) - _held_quantity(item, now))


def public_item(item, now=None):
    now = now or timezone.now()
    price = item.price
    listed = int(item.quantity_for_sale or 0) > 0 and price is not None
    return {
        "id": item.id,
        "name": item.name,
        "description": item.description,
        "picture": _picture_url(item),
        "category": item.category,
        "detail": item.detail,
        "price": price,
        "available": available_for_sale(item, now) if listed else 0,
        "audience": effective_audience(item),
        "payment_options": effective_payment(item),
        "visitor_auth": effective_visitor_auth(item),
        "for_sale": listed,
    }


def staff_item(item):
    payload = public_item(item)
    payload.update({
        "quantity": item.quantity,
        "quantity_for_sale": item.quantity_for_sale,
        "audience_override": item.audience,
        "payment_override": item.payment_options,
        "visitor_auth_override": item.visitor_auth,
        "for_sale": int(item.quantity_for_sale or 0) > 0 and item.price is not None,
        "held": _held_quantity(item, timezone.now()),
    })
    return payload


def _order_kind_q(kind):
    if kind == "paid":
        return Q(
            status=MerchOrder.Status.PAID,
            canceled=False,
            refunded_at__isnull=True,
            paid_at__isnull=False,
        )
    if kind == "unpaid":
        return Q(
            status=MerchOrder.Status.PAID,
            payment_method="cash",
            amount__gt=0,
            canceled=False,
            refunded_at__isnull=True,
            paid_at__isnull=True,
        )
    if kind == "closed":
        return Q(canceled=True) | Q(refunded_at__isnull=False)
    return None


def merch_order_months(club, kind):
    kind_q = _order_kind_q(kind)
    if kind_q is None:
        raise MerchError("注文の種類を指定してください。")
    rows = (
        MerchOrder.objects.filter(club=club, is_deleted=False)
        .filter(kind_q)
        .annotate(year=ExtractYear("created_at"), month=ExtractMonth("created_at"))
        .values("year", "month")
        .annotate(count=Count("id"))
        .order_by("-year", "-month")
    )
    return {
        "months": [
            {"year": row["year"], "month": row["month"], "count": row["count"]}
            for row in rows
            if row["year"] and row["month"]
        ]
    }


def _buyer_order_state(order, now):
    if order.refunded_at:
        return "refunded"
    if order.canceled:
        return "canceled"
    if order.status == MerchOrder.Status.UNPAID:
        cutoff = now - timedelta(minutes=HOLD_MINUTES)
        if order.created_at and order.created_at >= cutoff:
            return "holding"
        return "unpaid"
    if order.payment_method == "cash" and order.paid_at is None and order.amount > 0:
        return "cash"
    return "paid"


def my_merch_orders(club, user, now=None):
    if not user or not getattr(user, "is_authenticated", False):
        raise MerchError("ログインしてください。", 401)
    now = now or timezone.now()
    orders = (
        MerchOrder.objects.filter(club=club, user=user, is_deleted=False)
        .filter(Q(canceled=False) | Q(refunded_at__isnull=False))
        .order_by("-created_at", "-id")
    )
    return {
        "orders": [
            {
                "id": order.id,
                "item_id": order.item_id,
                "item_name": order.item_name,
                "quantity": order.quantity,
                "amount": order.amount,
                "payment_method": order.payment_method,
                "created_at": order.created_at.isoformat() if order.created_at else None,
                "state": _buyer_order_state(order, now),
            }
            for order in orders
        ]
    }


def merch_orders_month(club, kind, year, month, user=None):
    kind_q = _order_kind_q(kind)
    if kind_q is None:
        raise MerchError("注文の種類を指定してください。")
    try:
        year = int(year)
        month = int(month)
    except (TypeError, ValueError):
        raise MerchError("月を指定してください。")
    if month < 1 or month > 12:
        raise MerchError("月を指定してください。")
    orders = (
        MerchOrder.objects.filter(club=club, is_deleted=False)
        .filter(kind_q)
        .filter(created_at__year=year, created_at__month=month)
        .order_by("-created_at", "-id")
    )
    return {"orders": [_order_payload(order, user) for order in orders]}


def _buyer_member(user, club):
    if not user or not user.is_authenticated:
        return None
    return (
        Member.objects.filter(club=club, is_worker=False)
        .filter(models_q(user))
        .order_by("id")
        .first()
    )


def models_q(user):
    from django.db.models import Q

    return Q(user=user) | Q(owner=user)


def _audience_ok(item, member):
    audience = effective_audience(item)
    if audience == "both":
        return True
    if audience == "members":
        return member is not None
    return member is None


def _payment_ok(item, method):
    option = effective_payment(item)
    if option == "both":
        return method in ("stripe", "cash")
    return method == option


def _take_stock(order):
    if order.stock_taken or order.item_id is None:
        return
    item = StockItem.objects.select_for_update().get(id=order.item_id)
    if item.quantity < order.quantity or item.quantity_for_sale < order.quantity:
        raise MerchError("在庫が足りなくなりました。")
    item.quantity -= order.quantity
    item.quantity_for_sale -= order.quantity
    item.save(update_fields=["quantity", "quantity_for_sale"])
    order.stock_taken = True


def _restore_stock(order):
    if not order.stock_taken or order.item_id is None:
        order.stock_taken = False
        return
    item = StockItem.objects.select_for_update().get(id=order.item_id)
    item.quantity += order.quantity
    item.quantity_for_sale += order.quantity
    item.save(update_fields=["quantity", "quantity_for_sale"])
    order.stock_taken = False


def _return_origin(club, origin):
    allowed = {f"https://{club.subdomain}.kaibaru.jp"}
    if club.custom_domain:
        allowed.add(f"https://{club.custom_domain}")
    if origin in allowed:
        return origin
    return f"https://{club.subdomain}.kaibaru.jp"


def place_order(*, club, item_id, quantity, method, user, full_name, email, origin):
    if not club.show_merch:
        raise MerchError("いまは物販を受け付けていません。")
    if user and getattr(user, "is_authenticated", False) and club.owner_id == user.id:
        raise MerchError("クラブのオーナーは自分の在庫から購入できません。", 403)
    try:
        quantity = int(quantity)
    except (TypeError, ValueError):
        quantity = 0
    if quantity < 1:
        raise MerchError("数量を選んでください。")
    member = _buyer_member(user, club)
    if method == "stripe" and user and getattr(user, "is_authenticated", False):
        resumed = _resume_unsettled_order(
            club=club,
            item_id=item_id,
            quantity=quantity,
            user=user,
            origin=origin,
        )
        if resumed is not None:
            return resumed
    now = timezone.now()
    with transaction.atomic():
        item = (
            StockItem.objects.select_for_update()
            .filter(id=item_id, club=club)
            .first()
        )
        if item is None or item.price is None or item.quantity_for_sale <= 0:
            raise MerchError("この商品は販売していません。", 404)
        if not _audience_ok(item, member):
            if effective_audience(item) == "members":
                raise MerchError("この商品は会員だけが購入できます。")
            raise MerchError("この商品は会員以外だけが購入できます。")
        if (
            member is None
            and effective_visitor_auth(item) == "login_required"
            and not (user and getattr(user, "is_authenticated", False))
        ):
            raise MerchError("この商品の購入には、Kaibaruアカウントへのログインが必要です。")
        if not _payment_ok(item, method):
            raise MerchError("この支払い方法は選べません。")
        if available_for_sale(item, now) < quantity:
            raise MerchError("販売中の数が足りません。")
        unit = int(item.price)
        amount = normalize_paid_amount(unit, allow_free=True) * quantity
        order = MerchOrder.objects.create(
            item=item,
            club=club,
            member=member,
            user=user if user and user.is_authenticated else None,
            item_name=item.name,
            quantity=quantity,
            unit_price=unit,
            amount=amount,
            full_name=(full_name or (member.full_name if member else "") or "")[:200],
            email=(
                (getattr(user, "email", "") or "")
                if user and user.is_authenticated
                else (email or "")
            ),
            buyer_kind="member" if member else "visitor",
            payment_method="cash" if amount == 0 else method,
            status=MerchOrder.Status.UNPAID,
        )
        if amount == 0 or method == "cash":
            _take_stock(order)
            order.status = MerchOrder.Status.PAID
            if amount == 0:
                order.paid_at = now
                order.payment_method = "cash"
            order.save()
            _queue_merch_confirmation(order.id)
            return {"order": _order_payload(order, user), "paid": True}

    return _pay_by_card(order, origin)


def _pay_by_card(order, origin):
    charged = _charge_saved_card(order)
    if charged:
        return charged
    try:
        session = _start_checkout(order, origin)
    except Exception:
        cancel_open_order(order.id)
        raise MerchError("カード決済を開始できませんでした。")
    return {
        "order": _order_payload(order, order.user),
        "checkout_url": session.url,
        "paid": False,
    }


def _resume_unsettled_order(*, club, item_id, quantity, user, origin):
    """Finish an earlier attempt at the same purchase rather than charge twice.

    Returns None when a new order should be made.
    """
    order = (
        MerchOrder.objects.filter(
            club=club,
            item_id=item_id,
            user=user,
            quantity=quantity,
            payment_method="stripe",
            status=MerchOrder.Status.UNPAID,
            canceled=False,
            created_at__gte=timezone.now() - timedelta(minutes=CHECKOUT_MINUTES),
        )
        .select_related("club", "item", "user")
        .order_by("-id")
        .first()
    )
    if order is None or order.item is None or order.item.price != order.unit_price:
        return None

    view = _stripe_payment(order)
    if view.paid:
        _mark_stripe_paid(
            order.id,
            view.payment_intent_id or "",
            view.session_id or "",
        )
        order.refresh_from_db()
        return {"order": _order_payload(order, user), "paid": True}
    if view.open_url:
        return {
            "order": _order_payload(order, user),
            "checkout_url": view.open_url,
            "paid": False,
        }
    if not view.confirmed_unpaid:
        raise MerchError(UNCONFIRMED_MESSAGE)
    if view.session_id:
        cancel_open_order(order.id)
        return None
    # Same order, so the same Stripe key: a charge that did go through
    # is returned again instead of being made twice.
    return _pay_by_card(order, origin)


def _charge_saved_card(order):
    """Pay a logged-in buyer's order with their default card, or None."""
    club = order.club
    if order.user_id is None or not club.stripe_account_id:
        return None

    from .stripe_service import charge_default_card

    stripe.api_key = settings.STRIPE_SECRET_KEY
    try:
        intent = charge_default_card(
            order.user,
            club,
            amount=persisted_charge_amount(order),
            currency="jpy",
            metadata={
                "merch_order_id": str(order.id),
                "club_id": str(club.id),
                "kind": "merch",
            },
            idempotency_key=f"merch_order_{order.id}",
        )
    except stripe.error.StripeError:
        # The card may have been charged, so Checkout must not open. The
        # order stays unpaid until the periodic check finds out.
        logger.exception("[MERCH] Saved card charge unknown order=%s", order.id)
        raise MerchError(UNCONFIRMED_MESSAGE)
    if intent is None:
        return None
    _mark_stripe_paid(order.id, intent.id, "")
    order.refresh_from_db()
    return {"order": _order_payload(order, order.user), "paid": True}


def _start_checkout(order, origin):
    stripe.api_key = settings.STRIPE_SECRET_KEY
    club = order.club
    base = _return_origin(club, origin)
    charge_amount = persisted_charge_amount(order)
    kwargs = {
        "mode": "payment",
        "payment_method_types": ["card"],
        "expires_at": int((timezone.now() + timedelta(minutes=CHECKOUT_MINUTES)).timestamp()),
        "line_items": [{
            "price_data": {
                "currency": "jpy",
                "product_data": {"name": order.item_name[:250]},
                "unit_amount": order.unit_price if order.quantity else charge_amount,
            },
            "quantity": order.quantity,
        }],
        "metadata": {
            "merch_order_id": str(order.id),
            "club_id": str(club.id),
            "kind": "merch",
        },
        "success_url": f"{base}/?merch_order=success&merch_order_id={order.id}",
        "cancel_url": f"{base}/?merch_order=cancel&merch_order_id={order.id}",
        "stripe_account": club.stripe_account_id,
        "idempotency_key": f"merch_checkout_{order.id}_{secrets.token_hex(4)}",
    }
    # Metadata on the PaymentIntent too, so the payment can be searched for.
    kwargs["payment_intent_data"] = {
        "metadata": kwargs["metadata"],
        **platform_fee_kwargs(charge_amount),
    }
    if order.user_id:
        from .stripe_service import (
            get_or_create_stripe_customer,
            saved_card_checkout_options,
        )

        customer = get_or_create_stripe_customer(order.user, club)
        kwargs["customer"] = customer.stripe_customer_id
        kwargs.update(
            saved_card_checkout_options(customer.stripe_customer_id)
        )
    elif order.email:
        kwargs["customer_email"] = order.email
    session = stripe.checkout.Session.create(**kwargs)
    order.stripe_checkout_session_id = session.id
    order.save(update_fields=["stripe_checkout_session_id"])
    return session


def _mark_stripe_paid(order_id, payment_intent_id, session_id):
    with transaction.atomic():
        order = (
            MerchOrder.objects.select_for_update()
            .select_related("item")
            .filter(id=order_id, is_deleted=False)
            .first()
        )
        if order is None or order.refunded_at:
            return None
        if order.canceled:
            # A paid, canceled order was voided by the club. An unpaid one
            # was given up on before Stripe showed the payment.
            if order.status == MerchOrder.Status.PAID:
                return None
            order.canceled = False
        if order.status != MerchOrder.Status.PAID:
            try:
                _take_stock(order)
            except MerchError:
                # The money is taken, so the order is still recorded.
                logger.warning("[MERCH] Paid without enough stock order=%s", order.id)
            order.status = MerchOrder.Status.PAID
            order.paid_at = timezone.now()
        if payment_intent_id:
            order.stripe_payment_intent_id = payment_intent_id
        if session_id:
            order.stripe_checkout_session_id = session_id
        order.payment_method = "stripe"
        order.save()
    from .service_member_income import persist_reservation_net

    order.refresh_from_db()
    persist_reservation_net(order)
    _queue_merch_confirmation(order.id)
    return order


def _queue_merch_confirmation(order_id):
    from .tasks_emails import send_merch_order_confirmation_email

    def send(order_id=order_id):
        send_merch_order_confirmation_email.delay(order_id)

    transaction.on_commit(send)


def complete_paid_merch_checkout(*, order_id, session_id, payment_intent_id, account_id):
    order = MerchOrder.objects.select_related("club").filter(id=order_id).first()
    if order is None or order.club.stripe_account_id != account_id:
        logger.error(
            "[MERCH CHECKOUT] No order for this account order=%s account=%s",
            order_id,
            account_id,
        )
        return None
    return _mark_stripe_paid(order_id, payment_intent_id or "", session_id or "")


def cancel_open_order(order_id):
    with transaction.atomic():
        order = MerchOrder.objects.select_for_update().filter(id=order_id).first()
        if order is None or order.status == MerchOrder.Status.PAID or order.stock_taken:
            return
        order.canceled = True
        order.save(update_fields=["canceled"])


def _stripe_payment(order):
    stripe.api_key = settings.STRIPE_SECRET_KEY
    return read_stripe_payment(
        order,
        order.club.stripe_account_id,
        metadata_key="merch_order_id",
    )


def reconcile_open_merch_orders(now=None):
    """Settle unpaid card orders with the same rules as reservations.

    A Stripe error or a Checkout that is still open leaves the order alone.
    """
    now = now or timezone.now()
    cutoff = now - timedelta(minutes=HOLD_MINUTES)
    orders = MerchOrder.objects.filter(
        status=MerchOrder.Status.UNPAID,
        canceled=False,
        payment_method="stripe",
        created_at__lt=cutoff,
    ).select_related("club")
    completed = 0
    for order in orders:
        try:
            view = _stripe_payment(order)
            if not view.paid:
                if not view.confirmed_unpaid:
                    continue
                if not view.session_id and may_still_appear(order.created_at):
                    continue
                cancel_open_order(order.id)
                # Look again, in case it was paid while being given up on.
                view = _stripe_payment(order)
                if not view.paid:
                    continue
            if _mark_stripe_paid(
                order.id,
                view.payment_intent_id or "",
                view.session_id or "",
            ):
                completed += 1
        except Exception:
            logger.exception("[MERCH RECONCILE] Could not check order=%s", order.id)
    return completed


def receive_cash_order(*, order_id, user):
    """Record that the club has the cash. paid_at is the money date."""
    with transaction.atomic():
        order = (
            MerchOrder.objects.select_for_update()
            .select_related("club")
            .filter(id=order_id, is_deleted=False)
            .first()
        )
        if order is None:
            raise MerchError("注文が見つかりません。", 404)
        _assert_staff(order, user)
        if (
            order.payment_method != "cash"
            or order.canceled
            or order.refunded_at
            or order.amount <= 0
        ):
            raise MerchError("現地払いの未受領の注文だけ受領済みにできます。")
        if order.paid_at is None:
            order.paid_at = timezone.now()
            order.status = MerchOrder.Status.PAID
            order.save(update_fields=["paid_at", "status"])
    return _order_payload(order, user)


def mark_cash_merch_paid(now=None):
    """Mark pay-in-person merch received at the start of the next date.

    Not called from the daily task. Kept so it can be run by hand.
    """
    now = now or timezone.now()
    if timezone.is_naive(now):
        now = timezone.make_aware(now, timezone.get_current_timezone())
    today = timezone.localtime(now).date()
    start = timezone.make_aware(
        datetime.combine(today, time.min),
        timezone.get_current_timezone(),
    )
    return MerchOrder.objects.filter(
        payment_method="cash",
        status=MerchOrder.Status.PAID,
        canceled=False,
        is_deleted=False,
        paid_at__isnull=True,
        refunded_at__isnull=True,
        amount__gt=0,
        created_at__lt=start,
    ).update(paid_at=now)


def void_cash_order(*, order_id, user):
    with transaction.atomic():
        order = (
            MerchOrder.objects.select_for_update()
            .select_related("club")
            .filter(id=order_id, is_deleted=False)
            .first()
        )
        if order is None:
            raise MerchError("注文が見つかりません。", 404)
        _assert_staff(order, user)
        if order.payment_method != "cash" or order.refunded_at or order.canceled:
            raise MerchError("現地払いの未処理の注文だけ取り消せます。")
        if order.platform_fee_applied:
            raise MerchError("利用料の計算が終わった注文は取り消せません。")
        _restore_stock(order)
        order.canceled = True
        order.paid_at = None
        order.save(update_fields=["canceled", "paid_at", "stock_taken"])
    return _order_payload(order, user)


def refund_merch_order(*, order_id, user):
    with transaction.atomic():
        order = (
            MerchOrder.objects.select_for_update()
            .select_related("club", "item")
            .filter(id=order_id, is_deleted=False)
            .first()
        )
        if order is None:
            raise MerchError("注文が見つかりません。", 404)
        _assert_staff(order, user)
        if order.club.owner_id != getattr(user, "id", None):
            raise MerchError("許可なし", 403)
        if order.refunded_at:
            return _order_payload(order, user)
        if (
            order.payment_method != "stripe"
            or order.status != MerchOrder.Status.PAID
            or not order.stripe_payment_intent_id
            or not order.club.stripe_account_id
            or order.amount <= 0
        ):
            raise MerchError("Stripeで支払われた注文だけ返金できます。")
        order.refund_started_at = timezone.now()
        order.save(update_fields=["refund_started_at"])

    stripe.api_key = settings.STRIPE_SECRET_KEY
    try:
        refund = stripe.Refund.create(
            payment_intent=order.stripe_payment_intent_id,
            amount=order.amount,
            metadata={"merch_order_id": str(order.id)},
            stripe_account=order.club.stripe_account_id,
            idempotency_key=f"merch_refund_{order.id}",
        )
    except stripe.error.StripeError:
        raise MerchError("Stripeでの返金に失敗しました。")
    refund_id = refund.id if hasattr(refund, "id") else refund.get("id")

    with transaction.atomic():
        order = MerchOrder.objects.select_for_update().select_related("item").get(id=order_id)
        if not order.refunded_at:
            _restore_stock(order)
            order.refunded_at = timezone.now()
            order.stripe_refund_id = refund_id or ""
            order.canceled = True
            order.save(update_fields=["refunded_at", "stripe_refund_id", "canceled", "stock_taken"])
    order.refresh_from_db()
    return _order_payload(order, user)


def _assert_staff(order, user):
    from .manager_permissions import has_permission

    if not user or not user.is_authenticated:
        raise MerchError("許可なし", 403)
    if order.club.owner_id == user.id or has_permission(user, order.club, "stock"):
        return
    raise MerchError("許可なし", 403)


def _order_payload(order, user=None):
    is_owner = bool(user and getattr(user, "id", None) == order.club.owner_id)
    return {
        "id": order.id,
        "item_id": order.item_id,
        "item_name": order.item_name,
        "quantity": order.quantity,
        "amount": order.amount,
        "full_name": order.full_name,
        "payment_method": order.payment_method,
        "status": order.status,
        "canceled": order.canceled,
        "paid_at": order.paid_at.isoformat() if order.paid_at else None,
        "refunded_at": order.refunded_at.isoformat() if order.refunded_at else None,
        "created_at": order.created_at.isoformat() if order.created_at else None,
        "can_refund": (
            is_owner
            and order.payment_method == "stripe"
            and order.status == MerchOrder.Status.PAID
            and not order.refunded_at
            and not order.canceled
            and bool(order.stripe_payment_intent_id)
        ),
        "can_receive": (
            order.payment_method == "cash"
            and not order.canceled
            and not order.refunded_at
            and order.paid_at is None
            and order.amount > 0
        ),
        "can_void": (
            order.payment_method == "cash"
            and not order.canceled
            and not order.platform_fee_applied
            and order.amount > 0
        ),
    }
