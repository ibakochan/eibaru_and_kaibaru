from django.shortcuts import render
from django.views.decorators.http import require_http_methods

from .link_access import handle_start
from .service_service_reservation import (
    ServiceReservationStartService,
    ServiceStartError,
)
from .shown import shown


@require_http_methods(["GET", "POST"])
def start_service_reservation(request, token):
    return handle_start(
        request,
        token,
        service=ServiceReservationStartService,
        error_cls=ServiceStartError,
        render_page=_render,
    )


def _render(request, context, status=200):
    if context.get("english") and context.get("message"):
        context = dict(context)
        context["message"] = shown(True, context["message"])
    response = render(
        request,
        "kaibaru/service_start.html",
        context,
        status=status,
    )
    response["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response["X-Robots-Tag"] = "noindex, nofollow"
    return response
