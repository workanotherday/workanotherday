"""Letting an AI assistant connect to an account by logging in, rather than with an API token.

The assistant is an OAuth client, and allauth's identity provider (`allauth.idp.oidc`) the
authorization server: the assistant sends the user to the consent page, where they log in and choose
what it may do, and is given an access token for an hour at a time and a refresh token to ask for the
next with. `/mcp` takes the access token as it takes an API token. Only what that needs of the
provider is served: the consent page, the token endpoint and revoking a token. Nobody logs in to
another site with an account here, so there are no ID tokens, and no key to sign them with.

An assistant finds its way by two documents: `/mcp` answers a request without a token with the address
of the first (`protected_resource`), which names this server, and the second (`server_metadata`) says
where the consent page and the token endpoint are.

The assistants are those in ASSISTANTS alone, each named by the address of the document its maker
publishes about it (a Client ID Metadata Document), which says where the user is returned to. Anyone
could otherwise register under any name, such as Claude's, and have the consent page say it.
"""

from __future__ import annotations

import dataclasses
import datetime
import re
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import urlsplit

from allauth.core.exceptions import ReauthenticationRequired
from allauth.core.internal.httpkit import add_query_params
from allauth.idp.oidc import views as provider
from allauth.idp.oidc.adapter import DefaultOIDCAdapter, get_adapter
from allauth.idp.oidc.forms import AuthorizationForm
from allauth.idp.oidc.internal.clientkit import lookup_client
from allauth.idp.oidc.internal.oauthlib.utils import get_validator_context
from allauth.idp.oidc.models import Token
from django import forms
from django.conf import settings
from django.contrib.auth.decorators import login_not_required
from django.db import transaction
from django.http import HttpRequest, JsonResponse, QueryDict
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.csp import csp_override
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_http_methods, require_POST
from oauthlib.common import urldecode

from wad import accounts
from wad.calendar_utils import POLAND_TZ
from wad.mcp import protocol

if TYPE_CHECKING:
    from allauth.idp.oidc.models import TokenQuerySet
    from django.contrib.auth.models import User
    from django.http.response import HttpResponseBase

# What an assistant may be let do, as IDP_OIDC_SCOPE_CHOICES offers them: see the records, and change
# them too, which is granted only with the first.
READ = "read"
WRITE = "write"

# The assistants that can connect by logging in, by the address of the document each is described in.
# Claude on the web and ChatGPT call from their makers' servers, so they can't reach an instance on this
# machine. Claude Code and Codex can, so try logging in with those under `make run`.
ASSISTANTS = frozenset(
    {
        # Claude on the web, desktop and phone.
        "https://claude.ai/oauth/mcp-oauth-client-metadata",
        "https://claude.ai/oauth/claude-code-client-metadata",
        "https://chatgpt.com/oauth/client.json",
        "https://chatgpt.com/oauth/codex/client.json",
        "https://vscode.dev/oauth/client-metadata.json",
    }
)

# Where an assistant running on the user's own computer has them returned to.
LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
# Such an address with its port, which the assistant chooses each time it connects (RFC 8252).
LOOPBACK_PORT = re.compile(r"^(http://(?:localhost|127\.0\.0\.1|\[::1\])):[0-9]+(?=/)")

# The type a refresh token is kept under once it is exchanged for the next, beside allauth's own, so
# that one used again is known (`_end_if_reused`).
SPENT = "sp"
# How long after its exchange a refresh token may come again without ending the connection: two of an
# assistant's processes can ask with the same one at once.
REUSE_GRACE = datetime.timedelta(minutes=1)


class ProviderAdapter(DefaultOIDCAdapter):
    """Which assistants allauth's provider may read the document of."""

    def is_cimd_url_allowed(self, url: str) -> bool:
        return url in ASSISTANTS


def mcp_address(request: HttpRequest) -> str:
    """The address of `/mcp`, which names it among everything a token could be for."""
    return request.build_absolute_uri(reverse("mcp"))


def challenge(request: HttpRequest) -> str:
    """The `WWW-Authenticate` that `/mcp` answers a request without a working token with, which is how
    an assistant learns that it can ask the user to log in."""
    metadata = request.build_absolute_uri(reverse("oauth_protected_resource"))

    return f'Bearer realm="{request.get_host()}", resource_metadata="{metadata}", scope="{READ} {WRITE}"'


@login_not_required
@require_GET
def protected_resource(request: HttpRequest) -> JsonResponse:
    """What `/mcp` is and which server gives out tokens for it (RFC 9728)."""
    return _public_json(
        {
            "resource": mcp_address(request),
            "authorization_servers": [get_adapter().get_issuer()],
            "scopes_supported": [READ, WRITE],
            "bearer_methods_supported": ["header"],
            "resource_name": "Work Another Day",
        }
    )


@login_not_required
@require_GET
def server_metadata(request: HttpRequest) -> JsonResponse:
    """Where an assistant asks for a token and how (RFC 8414).

    Every assistant is a public client, holding no secret, and proves with PKCE that it is the one the
    user came from.
    """
    return _public_json(
        {
            "issuer": get_adapter().get_issuer(),
            "authorization_endpoint": request.build_absolute_uri(reverse("idp:oidc:authorization")),
            "token_endpoint": request.build_absolute_uri(reverse("idp:oidc:token")),
            "revocation_endpoint": request.build_absolute_uri(reverse("idp:oidc:revoke")),
            "scopes_supported": [READ, WRITE],
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": ["none"],
            "revocation_endpoint_auth_methods_supported": ["none"],
            "client_id_metadata_document_supported": True,
            "authorization_response_iss_parameter_supported": True,
        }
    )


def _public_json(document: dict) -> JsonResponse:
    """A document that says nothing about anyone, readable by a page on any site."""
    response = JsonResponse(document)
    response["Access-Control-Allow-Origin"] = "*"

    return response


class ConsentForm(AuthorizationForm):
    """What the user lets the assistant do: `can_write`, as for an API token, in place of allauth's
    checkbox to each scope, and offered only to an assistant that asked for it."""

    can_write = forms.BooleanField(required=False)

    def __init__(self, *args: Any, **kwargs: Any) -> None:  # noqa: ANN401
        self.asks_to_write = WRITE in kwargs["requested_scopes"]
        super().__init__(*args, **kwargs)
        self.fields["scopes"].required = False

    def clean(self) -> dict[str, Any]:
        cleaned = super().clean() or {}
        can_write = self.asks_to_write and cleaned.get("can_write")

        return cleaned | {"scopes": [READ, WRITE] if can_write else [READ]}


class ConsentView(provider.AuthorizationView):
    """allauth's consent page, saying where the assistant takes the user back to."""

    form_class = ConsentForm

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:  # noqa: ANN401
        host = urlsplit(self._request_info["redirect_uri"]).hostname

        return super().get_context_data(**kwargs) | {"returns_to": host, "on_computer": host in LOOPBACK_HOSTS}


_consent = ConsentView.as_view()

# The consent page's Content-Security-Policy. Browsers hold the redirects after a form to `form-action`
# too, and the assistant's site may send the user on, such as into its own application.
CONSENT_CSP = {name: sources for name, sources in settings.SECURE_CSP.items() if name != "form-action"}


@login_not_required
@csrf_exempt
@require_http_methods(["GET", "POST"])
@never_cache
@csp_override(CONSENT_CSP)
def authorize(request: HttpRequest) -> HttpResponseBase:
    """The consent page, and the way back to the assistant from it.

    allauth's view sends a visitor who is not logged in to log in, and checks the CSRF token of the
    form itself. Each way back names this server (`iss`, RFC 9207), refusals included, so the
    assistant can tell that the answer is from the server it asked.

    A connection outlives the session it is made in, one that only reads too, so it takes the password
    or the second factor given in the last five minutes, a login included (`accounts.confirmed_recently`).
    It is asked for before the page is shown. Connect pressed later than that goes back to the page,
    by way of the same question: resumed in its place, the answer would lead from the page asking for
    the password to the assistant's site, which that page's `form-action` refuses.

    The user is asked every time. `prompt`, with which an assistant could ask for no page at all, is
    OpenID's, and is left out of what allauth's view reads. A token asked for without saying what for
    is for `/mcp`.
    """
    if request.method == "GET":
        if not _can_be_asked(request):
            return render(request, "idp/oidc/error.html", status=400)
        if request.user.is_authenticated and not accounts.confirmed_recently(request):
            raise ReauthenticationRequired

        asked = request.GET.copy()
        asked.pop("prompt", None)
        asked.setdefault("resource", mcp_address(request))
        request.GET = cast("Any", asked)
    elif request.POST.get("action") == "grant" and not accounts.confirmed_recently(request):
        return redirect(f"{request.path}?{request.POST.get('asked', '')}")

    response = _consent(request)
    back = response.get("Location", "")
    if urlsplit(back).scheme:
        response["Location"] = add_query_params(back, {"iss": get_adapter().get_issuer()})

    return response


def _can_be_asked(request: HttpRequest) -> bool:
    """Whether allauth's view can read the request, and there is an assistant known here to ask the user
    about, wanting a token for `/mcp` and to have them returned where its document says."""
    try:
        urldecode(request.META.get("QUERY_STRING", ""))
    except ValueError:
        return False

    return _known_assistant(request.GET) and _for_mcp(request, request.GET) and _returns_as_published(request.GET)


def _returns_as_published(asked: QueryDict) -> bool:
    """Whether the address the user is to be returned to is one the assistant's document gives, to the
    letter but for the port on the user's own computer. allauth takes one with more added to its query."""
    assistant = lookup_client(asked.get("client_id", ""))
    if assistant is None:
        return False

    published = {LOOPBACK_PORT.sub(r"\1", address) for address in assistant.get_redirect_uris()}

    return LOOPBACK_PORT.sub(r"\1", asked.get("redirect_uri", "")) in published


@login_not_required
@csrf_exempt
@require_POST
def token(request: HttpRequest) -> HttpResponseBase:
    """The token endpoint: a code from the consent page, or a refresh token, for an access token."""
    refusal = _refusal(request)
    if refusal is not None:
        return refusal

    # Looked up here, as reading the assistant's document again can take a second, and allauth would do
    # it holding the database's one write lock.
    assistant = request.POST["client_id"]
    get_validator_context().clients[assistant] = lookup_client(assistant)

    return _renew(request) if request.POST.get("grant_type") == "refresh_token" else provider.token(request)


@transaction.atomic
def _renew(request: HttpRequest) -> HttpResponseBase:
    """allauth's answer to a refresh token, which is kept as spent once it is replaced. The connection of
    one spent before is ended."""
    value = request.POST.get("refresh_token", "")
    held = _tokens().lookup(Token.Type.REFRESH_TOKEN, value)
    if held is None:
        _end_if_reused(value)

    response = provider.token(request)
    if held is not None and response.status_code == HTTPStatus.OK:
        grant = held.get_grant_id()
        Token.objects.create(type=SPENT, hash=held.hash, client=held.client, user=held.user, data={"grant_id": grant})
        # Every one the connection has spent is kept for as long as the connection can be used.
        Token.objects.filter(type=SPENT, user=held.user, data__grant_id=grant).update(
            expires_at=timezone.now() + datetime.timedelta(seconds=settings.IDP_OIDC_REFRESH_TOKEN_EXPIRES_IN)
        )

    return response


def _end_if_reused(value: str) -> None:
    """End the connection of a refresh token that was exchanged before. Two hold it then, the assistant
    and somebody who copied it, and which of them has the token that replaced it cannot be told
    (RFC 9700, section 4.14.2)."""
    spent = _tokens().select_related("user").filter(type=SPENT, created_at__lte=timezone.now() - REUSE_GRACE)
    found = spent.by_value(value).first()
    if found is not None and found.user is not None:
        disconnect(cast("User", found.user), found.get_grant_id() or "")


@login_not_required
@csrf_exempt
@require_POST
def revoke(request: HttpRequest) -> HttpResponseBase:
    """Ending a connection from the assistant's side."""
    return _refusal(request) or provider.revoke(request)


def _refusal(request: HttpRequest) -> JsonResponse | None:
    """The answer to a request allauth's views fail on: from an assistant not known here, for something
    other than `/mcp`, or with anything in the address, where OAuth has nothing go."""
    if request.META.get("QUERY_STRING"):
        return JsonResponse({"error": "invalid_request"}, status=400)
    if not _known_assistant(request.POST):
        return JsonResponse({"error": "invalid_client"}, status=400)
    if not _for_mcp(request, request.POST):
        return JsonResponse({"error": "invalid_target"}, status=400)

    return None


def _known_assistant(asked: QueryDict) -> bool:
    return asked.get("client_id") in ASSISTANTS


def _for_mcp(request: HttpRequest, asked: QueryDict) -> bool:
    """Whether a token is asked for `/mcp` alone, the one thing here that takes one."""
    return set(asked.getlist("resource")) <= {mcp_address(request)}


def caller(request: HttpRequest, value: str) -> protocol.Caller | None:
    """Who the access token `value` speaks for, or nothing where it is none of an active account's given
    out for `/mcp` at this address."""
    found = _tokens().select_related("user").lookup(Token.Type.ACCESS_TOKEN, value)
    if found is None or found.user is None or not found.is_valid():
        return None

    if set(found.get_resources()) != {mcp_address(request)}:
        return None

    return protocol.Caller(cast("User", found.user), can_write=WRITE in found.get_scopes(), logged_in=True)


@dataclasses.dataclass(frozen=True)
class Connection:
    """An assistant connected by logging in, known by the grant each of its tokens carries."""

    grant: str
    name: str
    can_write: bool
    last_active: datetime.date


def _tokens() -> TokenQuerySet:
    return Token.objects.all()


def connections(user: User) -> list[Connection]:
    """The assistants connected to an account, the latest active first.

    A connection lasts as long as its refresh token, which is replaced each time the assistant asks for
    an access token, so the day it was made is the day the assistant was last active.
    """
    held = _tokens().valid().filter(user=user, type=Token.Type.REFRESH_TOKEN).select_related("client", "user")

    return [
        Connection(
            grant=grant,
            name=each.client.name if each.client else "",
            can_write=WRITE in each.get_scopes(),
            last_active=each.created_at.astimezone(POLAND_TZ).date(),
        )
        for each in held.order_by("-created_at", "-pk")
        if (grant := each.get_grant_id()) and each.is_valid()
    ]


def disconnect(user: User, grant: str) -> bool:
    """Delete every token of one of an account's connections, and say whether there were any."""
    deleted, _ = Token.objects.filter(user=user, data__grant_id=grant).delete()

    return deleted > 0


def delete_expired() -> None:
    """Delete the tokens past their expiry: an access token an hour old, the refresh token of an
    assistant unused for as long as a connection is kept (IDP_OIDC_REFRESH_TOKEN_EXPIRES_IN), and those
    it spent."""
    _tokens().expired().delete()
