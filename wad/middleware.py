from __future__ import annotations

import json
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from allauth.core.exceptions import ReauthenticationRequired
from django.conf import settings
from django.contrib.auth import REDIRECT_FIELD_NAME
from django.contrib.auth import middleware as auth
from django.contrib.auth.views import redirect_to_login
from django.contrib.messages import constants, get_messages
from django.http import HttpRequest, HttpResponse, HttpResponseRedirect
from django.shortcuts import resolve_url
from django.utils.http import url_has_allowed_host_and_scheme

from wad import keys

if TYPE_CHECKING:
    from collections.abc import Callable

    from django.contrib.auth.models import User
    from django.http.response import HttpResponseBase


class HtmxRedirectMiddleware:
    """Convert standard redirects to HX-Redirect for HTMX requests.

    When an HTMX request receives a 3xx redirect (e.g. from @login_required),
    the browser follows it transparently and HTMX swaps the full page HTML
    into the target element. HX-Redirect tells HTMX to do a full browser
    navigation instead.
    """

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        response = self.get_response(request)
        if request.headers.get("HX-Request") and 300 <= response.status_code < 400 and response.has_header("Location"):
            redirect_url = response["Location"]
            response = HttpResponse(status=204)
            response["HX-Redirect"] = redirect_url
        return response


class HtmxMessagesMiddleware:
    """Hand what an htmx answer said it did to the page that asked, as its toasts.

    An htmx answer is swapped into the page rather than replacing it, so a message left for the
    next page would wait for whatever page that turns out to be. Carried in HX-Trigger instead,
    for static/js/feedback.js to show. An answer that sends the browser on (HX-Redirect) leaves
    them for the page it goes to.
    """

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        response = self.get_response(request)
        if not request.headers.get("HX-Request") or response.has_header("HX-Redirect"):
            return response

        said = [
            {"kind": "error" if message.level == constants.ERROR else "done", "text": message.message}
            for message in get_messages(request)
        ]
        if said:
            response["HX-Trigger"] = json.dumps({"wad:messages": said})

        return response


class LoginRequiredMiddleware(auth.LoginRequiredMiddleware):
    """Send a visitor who is not logged in to log in, and afterwards back to the page they were on.

    Django's own returns to the address that was asked for. For anything but a GET that is an
    action - a day booked, a form submitted - rather than a page, and following it back after
    logging in is a GET the action refuses. An action htmx asked for returns to the page it was
    asked from, which htmx names in a header; any other returns to wherever logging in goes by
    default.
    """

    def handle_no_permission(
        self, request: HttpRequest, view_func: Callable[..., HttpResponseBase]
    ) -> HttpResponseRedirect:
        if request.method in {"GET", "HEAD"}:
            return super().handle_no_permission(request, view_func)

        return redirect_to_login_from(
            request,
            request.headers.get("HX-Current-URL", ""),
            login_url=self.get_login_url(view_func),
            redirect_field_name=self.get_redirect_field_name(view_func),
        )


class AuthenticatedHttpRequest(HttpRequest):
    """A request LoginRequiredMiddleware let through, so its user is logged in. Only an annotation:
    Django builds every request as an HttpRequest.

    The type holds until the view logs out (`django.contrib.auth.logout`, which `_log_in_again`
    in wad/views.py calls): from then on `request.user` is anonymous while the type still says
    User.
    """

    # Narrower than HttpRequest's own user, which is the point of the class. It holds while the
    # request is authenticated; logging out assigns the wider type, as the docstring says.
    user: User  # ty: ignore[incompatible-mutable-override]


def redirect_to_login_from(
    request: HttpRequest,
    page: str,
    *,
    login_url: str | None = None,
    redirect_field_name: str = REDIRECT_FIELD_NAME,
) -> HttpResponseRedirect:
    """Send to log in, and afterwards back to `page` where it is one of this site's own."""
    login_url = resolve_url(login_url or settings.LOGIN_URL)
    if not url_has_allowed_host_and_scheme(page, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
        return HttpResponseRedirect(login_url)

    address = urlsplit(page)
    path = f"{address.path}?{address.query}" if address.query else address.path

    return redirect_to_login(path, login_url, redirect_field_name)


class SuspendedRequestMiddleware:
    """Leave the cookies and the visitor's address out of what allauth keeps of a suspended request.

    A POST that needs the password or a code given again waits in the session until it is, with all
    the server knew of it (`ReauthenticationRequired`). That would put into the database what it never
    holds: the session's key (wad/sessions.py) and the browser's half of the data key (wad/keys.py).
    Of the request's headers only those in KEPT are stored.

    Django's own copy of the CSRF cookie stays: the form that waits gives it away too, it opens nothing
    without the session's cookie, and a new one would have the forms in other open tabs refused.

    Below allauth's middleware, which then suspends the request.
    """

    # What builds the site's own addresses, and has allauth tell a script from a page.
    KEPT = frozenset(
        {
            "HTTP_ACCEPT",
            "HTTP_HOST",
            "HTTP_X_FORWARDED_PROTO",
            "HTTP_X_REQUESTED_WITH",
        }
    )

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        return self.get_response(request)

    def process_exception(self, request: HttpRequest, exception: Exception) -> None:
        if not isinstance(exception, ReauthenticationRequired):
            return

        # Django reads them from META once: here, before it changes, for the middleware that answers htmx.
        _ = request.headers
        request.META = {
            name: value
            for name, value in request.META.items()
            if name in self.KEPT or not name.startswith(("HTTP_", "REMOTE_"))
        }


class KeyCookieMiddleware:
    """Set and clear the cookie that carries the browser's half of the data key (wad/keys.py).

    Set on the response to the request that logged in, where `keys.admit` left it. Cleared once
    the session no longer holds the other half - after logging out, or on a session that never
    held it - so the browser does not go on sending a half that opens nothing.

    The cookie lasts as long as the session cookie it was issued alongside.
    """

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        response = self.get_response(request)

        carried = getattr(request, "key_cookie", None)
        if carried is not None:
            response.set_cookie(
                keys.COOKIE_NAME,
                carried,
                max_age=None if request.session.get_expire_at_browser_close() else request.session.get_expiry_age(),
                secure=settings.SESSION_COOKIE_SECURE,
                httponly=True,
                samesite="Lax",
            )
        elif keys.COOKIE_NAME in request.COOKIES and keys.SESSION_FIELD not in request.session:
            response.delete_cookie(keys.COOKIE_NAME, samesite="Lax")

        return response
