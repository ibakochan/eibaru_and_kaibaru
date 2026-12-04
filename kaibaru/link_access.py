"""Who may finish a booking from its emailed start link.

A booking made while logged in belongs to that account. Its link needs
the same account, both to open the payment step and to pay with the saved
card. A booking made as a guest has no account, so its link works for
anyone who holds it.
"""

from urllib.parse import quote

from django.conf import settings
from django.http import HttpResponseRedirect

from .stripe_service import default_saved_card

LOGIN = "login"
WRONG_ACCOUNT = "wrong_account"

BRAND_NAMES = {
    "visa": "Visa",
    "mastercard": "Mastercard",
    "amex": "American Express",
    "jcb": "JCB",
    "diners": "Diners Club",
    "discover": "Discover",
    "unionpay": "UnionPay",
}


def owner_gate(request, owner_id):
    """None when the opener may finish the booking, else why not."""
    if not owner_id:
        return None

    user = getattr(request, "user", None)
    if user is None or not user.is_authenticated:
        return LOGIN

    if user.id != owner_id:
        return WRONG_ACCOUNT

    return None


def _page_url(request):
    url = request.build_absolute_uri(request.path)
    if not settings.DEBUG and url.startswith("http://"):
        url = "https://" + url[len("http://"):]
    return url


def login_state(request, state, reason):
    """The page state that asks for a login instead of showing the button."""
    english = bool(state.get("english"))

    if reason == WRONG_ACCOUNT:
        message = (
            "You are not the user who made this reservation. "
            "Log in with the account you booked with."
            if english
            else "あなたはこの予約を作成したユーザーではありません。"
            "予約したアカウントでログインしてください。"
        )
    else:
        message = (
            "This booking was made while logged in. "
            "Log in to continue."
            if english
            else "この予約はログインした状態で作成されました。"
            "ログインして手続きを進めてください。"
        )

    return {
        **state,
        "mode": "login",
        "login_reason": reason,
        "login_message": message,
        "login_google_url": (
            "https://kaibaru.jp/start_google_login/?next="
            + quote(_page_url(request), safe="")
        ),
    }


def saved_card_state(user, club, english):
    """Text for the pay-now button when the booker has a default card."""
    card = default_saved_card(user, club)
    if not card:
        return None

    brand = card.get("brand") or ""
    name = f"{BRAND_NAMES.get(brand) or brand.capitalize()} •••• {card['last4']}".strip()

    if english:
        return {
            "label": f"Pay now with {name}",
            "notice": (
                f"This charges {name} right away. If the card is "
                "declined, you will go to a payment page to enter "
                "card details."
            ),
            "confirm": (
                f"This charges {name} right away. If the card is "
                "declined, you will go to a payment page.\n\nContinue?"
            ),
        }

    return {
        "label": f"{name}で今すぐ支払う",
        "notice": (
            f"登録済みの{name}で今すぐ決済されます。"
            "カードが使えない場合は、カード情報を入力する決済ページに進みます。"
        ),
        "confirm": (
            f"{name}で今すぐ決済します。"
            "カードが使えない場合は、決済ページに進みます。\n\n進めますか？"
        ),
    }


def _decorate(request, state, owner_id, club, supports_card):
    """Login prompt or saved-card button on a page that is ready to pay."""
    if state.get("mode") != "ready":
        return state

    reason = owner_gate(request, owner_id)
    if reason:
        return login_state(request, state, reason)

    if (
        supports_card
        and owner_id
        and club is not None
        and club.stripe_account_id
        and not state.get("is_free")
        and not state.get("is_cash")
    ):
        card = saved_card_state(
            request.user, club, bool(state.get("english"))
        )
        if card:
            return {**state, "saved_card": card}

    return state


def handle_start(
    request,
    token,
    *,
    service,
    error_cls,
    render_page,
    supports_card=False,
):
    """Shared GET and POST handling for the three start-link pages."""
    owner_id, club = service.booker(token)

    if request.method == "GET":
        state = _decorate(
            request, service.preview(token), owner_id, club, supports_card
        )
        return render_page(request, state)

    reason = owner_gate(request, owner_id)
    if reason:
        state = service.preview(token)
        if state.get("mode") == "ready":
            return render_page(
                request, login_state(request, state, reason), status=403
            )
        return render_page(request, state)

    charge_user = request.user if (supports_card and owner_id) else None

    try:
        if supports_card:
            result = service.begin(token, charge_user=charge_user)
        else:
            result = service.begin(token)
    except error_cls as exc:
        state = service.preview(token)
        state["message"] = exc.message

        if not (exc.retryable and state.get("mode") == "ready"):
            if state.get("mode") != "invalid":
                state["mode"] = "error"
        else:
            state = _decorate(request, state, owner_id, club, supports_card)

        return render_page(request, state, status=400)

    if result.get("redirect_url"):
        return HttpResponseRedirect(result["redirect_url"])

    if result.get("mode") == "done" and "club_name" not in result:
        # Paid with the saved card: show the booking as confirmed.
        state = service.preview(token)
        state["mode"] = "done"
        return render_page(request, state)

    return render_page(request, result)
