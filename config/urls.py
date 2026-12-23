from allauth.account import urls as allauth_urls
from allauth.mfa.base import views as mfa_views
from allauth.mfa.recovery_codes import views as recovery_codes_views
from allauth.mfa.totp import views as totp_views
from allauth.mfa.webauthn import views as webauthn_views
from django.contrib.auth.decorators import login_not_required
from django.urls import include, path
from django.views.generic import RedirectView

from wad import addons, oauth
from wad.accounts import (
    AddKeyView,
    ChangePasswordView,
    InviteSignupView,
    ReauthenticateWithKeyView,
    RecoveryCodesView,
    RemoveAppView,
    RemoveKeyView,
    ReplaceAppView,
    ResetLinkSentView,
    ResetLinkView,
    code_required,
    same_password_required,
)

# allauth's pages, but for its page for an account's addresses, which adds one and makes one the
# primary: the address an account logs in with cannot be changed. With no other address to be
# had, a confirmation link can only confirm the one the account already logs in with.
account_urls = [pattern for pattern in allauth_urls.urlpatterns if pattern.name != "account_email"]

# What an AI assistant connects through by logging in (wad/oauth.py), under the names allauth's views
# look one another up by. Of allauth's identity provider only these are served.
provider_urls = [
    path("authorize", oauth.authorize, name="authorization"),
    path("token", oauth.token, name="token"),
    path("revoke", oauth.revoke, name="revoke"),
]
oauth_urls = [path("", include((provider_urls, "oidc")))]

urlpatterns = [
    path("", include("wad.urls")),
    *(path("", include(addon.urls)) for addon in addons.installed() if addon.urls),
    path("oauth/", include((oauth_urls, "idp"))),
    # Where an assistant given only the address of /mcp looks for the server that lets it in. The first
    # is also looked for with the path of /mcp after it.
    path(".well-known/oauth-protected-resource", oauth.protected_resource, name="oauth_protected_resource"),
    path(".well-known/oauth-protected-resource/mcp", oauth.protected_resource),
    path(".well-known/oauth-authorization-server", oauth.server_metadata, name="oauth_server_metadata"),
    # Ahead of allauth's own, which they stand in for: signing up takes an invitation or
    # open sign-up, the page changing a password says when another change got there first, and the page
    # saying a reset link was sent names the address it was asked for.
    path("accounts/signup/", InviteSignupView.as_view(), name="account_signup"),
    path("accounts/password/change/", ChangePasswordView.as_view(), name="account_change_password"),
    path("accounts/password/reset/", ResetLinkView.as_view(), name="account_reset_password"),
    path("accounts/password/reset/done/", ResetLinkSentView.as_view(), name="account_reset_password_done"),
    # A password set from a reset link goes on to log in with it, where the page says it was set.
    path(
        "accounts/password/reset/key/done/",
        login_not_required(RedirectView.as_view(pattern_name="account_login")),
        name="account_reset_password_from_key_done",
    ),
    path("accounts/", include(account_urls)),
    # Two-factor authentication is set up, replaced and removed from Settings, which stands in for
    # allauth's own overview of it and its list of security keys; the codes page asks for them to
    # be saved when they were just made. For an account with the app or a key, each page changing
    # them or showing the codes takes a second factor given again, never the password.
    path("accounts/2fa/", RedirectView.as_view(pattern_name="settings"), name="mfa_index"),
    path("accounts/2fa/totp/activate/", code_required(totp_views.activate_totp), name="mfa_activate_totp"),
    path("accounts/2fa/totp/replace/", ReplaceAppView.as_view(), name="mfa_replace_totp"),
    path("accounts/2fa/totp/deactivate/", code_required(RemoveAppView.as_view()), name="mfa_deactivate_totp"),
    path("accounts/2fa/webauthn/", RedirectView.as_view(pattern_name="settings"), name="mfa_list_webauthn"),
    path("accounts/2fa/webauthn/add/", code_required(AddKeyView.as_view()), name="mfa_add_webauthn"),
    path(
        "accounts/2fa/webauthn/reauthenticate/",
        ReauthenticateWithKeyView.as_view(),
        name="mfa_reauthenticate_webauthn",
    ),
    path(
        "accounts/2fa/webauthn/keys/<int:pk>/remove/",
        code_required(RemoveKeyView.as_view()),
        name="mfa_remove_webauthn",
    ),
    path(
        "accounts/2fa/webauthn/keys/<int:pk>/edit/",
        code_required(webauthn_views.edit_webauthn),
        name="mfa_edit_webauthn",
    ),
    path("accounts/2fa/recovery-codes/", code_required(RecoveryCodesView.as_view()), name="mfa_view_recovery_codes"),
    path(
        "accounts/2fa/recovery-codes/generate/",
        code_required(recovery_codes_views.generate_recovery_codes),
        name="mfa_generate_recovery_codes",
    ),
    path(
        "accounts/2fa/recovery-codes/download/",
        code_required(recovery_codes_views.download_recovery_codes),
        name="mfa_download_recovery_codes",
    ),
    path("accounts/2fa/authenticate/", same_password_required(mfa_views.authenticate), name="mfa_authenticate"),
    # The code or the key asked for again.
    path("accounts/2fa/", include("allauth.mfa.urls")),
]
