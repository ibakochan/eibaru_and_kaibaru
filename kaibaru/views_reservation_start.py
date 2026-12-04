from django.shortcuts import render
from django.views.decorators.http import require_http_methods

from .link_access import handle_start
from .service_reservation_start import (
    ReservationStartError,
    ReservationStartService,
)
from .shown import shown


@require_http_methods(["GET", "POST"])
def start_reservation(request, token):
    return handle_start(
        request,
        token,
        service=ReservationStartService,
        error_cls=ReservationStartError,
        render_page=_render,
        supports_card=True,
    )


def _render(request, context, status=200):
    if context.get("english") and context.get("message"):
        context = dict(context)
        context["message"] = shown(True, context["message"])
    response = render(
        request,
        "kaibaru/reservation_start.html",
        context,
        status=status,
    )
    # no-referrer makes the browser send Origin: null, which Django
    # rejects. strict-origin still hides the token path from Stripe.
    response["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response["X-Robots-Tag"] = "noindex, nofollow"
    return response
