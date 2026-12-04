from django.shortcuts import render
from django.views.decorators.http import require_http_methods

from .link_access import handle_start
from .service_event import EventStartError, EventStartService
from .shown import shown


@require_http_methods(["GET", "POST"])
def start_event_reservation(request, token):
    return handle_start(
        request,
        token,
        service=EventStartService,
        error_cls=EventStartError,
        render_page=_render,
        supports_card=True,
    )


def _render(request, context, status=200):
    if context.get("english") and context.get("message"):
        context = dict(context)
        context["message"] = shown(True, context["message"])
    response = render(
        request,
        "kaibaru/event_start.html",
        context,
        status=status,
    )
    response["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response["X-Robots-Tag"] = "noindex, nofollow"
    return response
