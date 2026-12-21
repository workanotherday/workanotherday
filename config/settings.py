import base64
import binascii
import datetime
import os
from pathlib import Path

from django.core.exceptions import ImproperlyConfigured
from django.utils.csp import CSP

BASE_DIR = Path(__file__).resolve().parent.parent

DEBUG = os.environ.get("WAD_DEBUG", "0") == "1"


def _required(name: str, development_default: str) -> str:
    """Read a secret that only development is allowed to guess.

    Sessions are the whole of this app's authentication, so a deployment that reaches
    production without its own keys must refuse to start rather than fall back to
    something an attacker can guess in one try. Development keeps a fixed value so
    restarting the server does not invalidate everything issued before it.
    """
    value = os.environ.get(name, "")
    if value:
        return value

    if DEBUG:
        return development_default

    message = f"{name} must be set when WAD_DEBUG is not 1."
    raise ImproperlyConfigured(message)


SECRET_KEY = _required("WAD_SECRET_KEY", "insecure-development-secret-key")

ALLOWED_HOSTS = os.environ.get("WAD_ALLOWED_HOSTS", "").split(",") if not DEBUG else []

# An instance on this machine: development, or a test instance run without DEBUG, asked for with
# WAD_LOCAL=1 (so that a server error shows the error page rather than a traceback). It is
# served over plain HTTP, and may run the fakes, seed its well-known accounts and send mail to a
# local catcher. Asking is not enough: a test instance must also answer only to
# loopback host names. A deployment needs both of those mistakes to become one, and would then
# answer none of its users who name it.
LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "[::1]"}
LOCAL = DEBUG or os.environ.get("WAD_LOCAL", "0") == "1"
if LOCAL and not DEBUG and not set(ALLOWED_HOSTS) <= LOOPBACK_HOSTS:
    message = "WAD_LOCAL=1 needs WAD_ALLOWED_HOSTS naming only loopback hosts (localhost, 127.0.0.1, [::1])."
    raise ImproperlyConfigured(message)
# The port a local instance is served on, which the links it prints and mails name: 8080, where
# the image serves, or the one `make run` gives the application or the demo.
LOCAL_PORT = int(os.environ.get("WAD_LOCAL_PORT", "8080"))

CSRF_TRUSTED_ORIGINS = [f"https://{host}" for host in ALLOWED_HOSTS if host]

CANONICAL_HOST = os.environ.get("WAD_CANONICAL_HOST", "")

# The demo the application's pages link to (wad/templatetags/sites.py), an origin such as
# https://demo.example.com. Without one the link to it is left out.
DEMO_URL = os.environ.get("WAD_DEMO_URL", "").rstrip("/")
# The address a user writes to when something fails on the instance's side. Without one, the
# messages and the guide leave out whom to write to.
SUPPORT_EMAIL = os.environ.get("WAD_SUPPORT_EMAIL", "")

# The header the proxy in front puts the visitor's address in, which the limits counted by address
# read (wad/throttle.py). None is read unless it is named here: a header the proxy does not set is
# the visitor's to write.
CLIENT_IP_HEADER = os.environ.get("WAD_CLIENT_IP_HEADER", "").strip()

# A deployment terminates TLS at a proxy in front that sets this header, so it is
# what tells Django a request arrived over HTTPS. Without it the redirect below would
# loop, because every proxied request looks plaintext from here.
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")

# Sessions are kept by a hash of the cookie's value, so a copy of the database logs nobody in.
SESSION_ENGINE = "wad.sessions"

# A session cookie is a bearer token for the account. Sent once over plaintext it is
# captured, and the redirect to HTTPS comes too late to help, so the browser is told
# never to send it that way. Off on a local instance, which is served over http.
SESSION_COOKIE_SECURE = not LOCAL
CSRF_COOKIE_SECURE = not LOCAL
# The CSRF cookie ends with the browser rather than lasting Django's year, so that no cookie outlives
# the browser unless the account holder chose to stay logged in.
CSRF_COOKIE_AGE = None
SECURE_SSL_REDIRECT = not LOCAL
SECURE_HSTS_SECONDS = 0 if LOCAL else 31536000
# For every subdomain of the host too, and the browsers' own lists: asked for, as it makes a browser refuse plain
# HTTP on all of them for a year, whoever runs them.
SECURE_HSTS_INCLUDE_SUBDOMAINS = SECURE_HSTS_PRELOAD = not LOCAL and os.environ.get("WAD_HSTS_SUBDOMAINS", "0") == "1"

# These pages carry the MCP token when it is issued, a seller's identity and whole
# invoices, so one escaping mistake anywhere would be worth an account. Everything a page
# needs comes from this origin - htmx is vendored, the stylesheet is built into static, and
# the only outside address on any page is a link - so the policy is 'self' with each hole
# named. On in development too: a policy nothing exercises is one that breaks on deploy.
SECURE_CSP = {
    "default-src": [CSP.SELF],
    # The inline scripts carry a nonce, which an injected script cannot guess. Anything
    # a page wants to do on a click asks for it by attribute instead, so that no page needs
    # inline code and this can stay shut.
    "script-src": [CSP.SELF, CSP.NONCE],
    # Style attributes are how the calendar and the invoice show and hide their parts, and
    # CSP has no nonce for an attribute. Left open deliberately: injected style cannot
    # execute, and the alternative is a class for every combination of shown and hidden.
    "style-src": [CSP.SELF, CSP.UNSAFE_INLINE],
    # Nothing here is framed, submits anywhere else, or resolves a relative URL against
    # somebody else's base.
    "frame-ancestors": [CSP.NONE],
    "form-action": [CSP.SELF],
    "base-uri": [CSP.NONE],
    "object-src": [CSP.NONE],
}

# The add-ons this instance runs with (wad/addons.py), by the names of their apps, separated by
# commas. A name that is no app stops the process as it starts.
ADDONS = [name for name in os.environ.get("WAD_ADDONS", "").split(",") if name]

INSTALLED_APPS = [
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    # What the application says back once a page has moved on: something done, or refused
    # (wad/feedback.py). allauth says its own through it too.
    "django.contrib.messages",
    "django.contrib.staticfiles",
    # Before allauth, so that wad's templates under account/ and allauth/ replace allauth's own:
    # templates come only from app directories, searched in this order.
    "wad",
    "allauth",
    "allauth.account",
    "allauth.mfa",
    # What lets an AI assistant connect by logging in (wad/oauth.py).
    "allauth.idp.oidc",
    *ADDONS,
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    # Every view sends a visitor who is not logged in to LOGIN_URL, except the few marked
    # @login_not_required, so a view added later is private until somebody decides otherwise.
    "wad.middleware.LoginRequiredMiddleware",
    # The browser's half of the data key KSeF tokens are sealed under (wad/keys.py).
    "wad.middleware.KeyCookieMiddleware",
    "allauth.account.middleware.AccountMiddleware",
    "wad.middleware.SuspendedRequestMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "django.middleware.csp.ContentSecurityPolicyMiddleware",
    "wad.middleware.HtmxMessagesMiddleware",
    "wad.middleware.HtmxRedirectMiddleware",
]

ROOT_URLCONF = "config.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.template.context_processors.csp",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "wad.context_processors.feature_flags",
                "wad.context_processors.navigation",
                "wad.context_processors.admin",
            ],
        },
    },
]

WSGI_APPLICATION = "config.wsgi.application"

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": Path(os.environ.get("WAD_DB_PATH", BASE_DIR / "db.sqlite3")),
        "OPTIONS": {
            # WAL lets the calendar feed be read while days off are being booked. Writes
            # take the lock up front so two of them queue instead of one discovering
            # halfway through that it has to roll back, and a writer waits rather than
            # failing the request outright.
            "init_command": "PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL;",
            "transaction_mode": "IMMEDIATE",
            "timeout": 20,
        },
    }
}

# In the memory of the one worker process, so a visitor's address is never written to disk, and a restart
# starts the counts again. `default` holds what allauth's limits have counted, on logging in among them, which a
# few hundred requests would push out of Django's own 300 entries. Full, it takes about 50 MB. `refused`
# holds the counts anyone can add to most cheaply (`throttle.count_refused`), so they never push out the
# others. Full, it takes about 3 MB.
CACHES = {
    "default": {
        "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
        "OPTIONS": {"MAX_ENTRIES": 100_000},
    },
    "refused": {
        "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
        "LOCATION": "refused",
        "OPTIONS": {"MAX_ENTRIES": 10_000},
    },
}

LANGUAGE_CODE = "en-us"
# Datetimes are stored in UTC, and templates print them in it. The first hour or two of a Polish day are
# still the day before in UTC, so one shown or compared as a day is first taken to Polish time with
# `astimezone(POLAND_TZ)`.
TIME_ZONE = "UTC"
USE_I18N = True
USE_TZ = True

STATIC_URL = "static/"
STATIC_ROOT = Path(os.environ.get("WAD_STATIC_ROOT", BASE_DIR / "staticfiles"))
STATICFILES_DIRS = [BASE_DIR / "static"]
# The apps' first, so an add-on can serve a file of its own in place of the application's, such as the stylesheet.
STATICFILES_FINDERS = [
    "django.contrib.staticfiles.finders.AppDirectoriesFinder",
    "django.contrib.staticfiles.finders.FileSystemFinder",
]

# A file uploaded is cut off once it passes the size the one upload takes (wad/uploads.py), ahead
# of Django's own handlers, which keep a small one in memory and spool a larger one to disk.
FILE_UPLOAD_HANDLERS = [
    "wad.uploads.LimitedUploadHandler",
    "django.core.files.uploadhandler.MemoryFileUploadHandler",
    "django.core.files.uploadhandler.TemporaryFileUploadHandler",
]

STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    # Hashes the contents into each filename, so a stylesheet change reaches browsers
    # that already hold the old one instead of waiting for their cache to expire.
    "staticfiles": {"BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage"},
}

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# Errors are the only signal a single-machine deployment gives that something is wrong.
# Django's own default routes them to mail_admins, which goes nowhere without ADMINS, so
# they are written to stderr, for the host to collect.
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {"plain": {"format": "{asctime} {levelname} {name} {message}", "style": "{"}},
    "handlers": {"stderr": {"class": "logging.StreamHandler", "formatter": "plain"}},
    "loggers": {
        "django": {"handlers": ["stderr"], "level": "INFO"},
        "django.request": {"handlers": ["stderr"], "level": "ERROR", "propagate": False},
        **{name: {"handlers": ["stderr"], "level": "INFO"} for name in ("wad", *ADDONS)},
        # Errors are how WeasyPrint reports a resource it could not load, which for an invoice
        # that may fetch nothing is a document gone out without something it asked for. Its
        # warnings are each piece of the stylesheet it does not understand, a hundred and
        # more per render, of which the document page restates the few it needs.
        "weasyprint": {"handlers": ["stderr"], "level": "ERROR"},
    },
}


def _environment_sent_to(name: str, possible: tuple[str, ...]) -> str:
    """Read which of the Ministry's environments documents are sent to: its test one or the real one.

    A deployment has to say. Falling back to a test environment, one that lost the setting would
    send real invoices and returns where they count for nothing, and say nothing of it. A local
    instance gets TEST without saying.

    Read as the process starts, so that a name the Ministry does not run - a typo, a lowercased one,
    "PROD" - stops it before it serves anything. Read lazily instead, the same typo surfaces as a
    KeyError while an invoice is being issued or its verification link drawn, which is the worst
    moment to discover how a machine was configured.
    """
    value = os.environ.get(name, "")
    if not value and LOCAL:
        return "TEST"

    if not value:
        message = f"{name} must be set on a deployed instance, to one of {', '.join(possible)}."
        raise ImproperlyConfigured(message)

    if value not in possible:
        message = f"{name} must be one of {', '.join(possible)}, not {value!r}."
        raise ImproperlyConfigured(message)

    return value


# KSeF
# Who invoices are issued by, and the credential they are issued with, are set per seller.
# What stays here is which KSeF a deployment sends to, because a token only works against
# the environment it was created in. The verification host is derived from the same choice
# so the two cannot disagree.
KSEF_ENVIRONMENT = _environment_sent_to("WAD_KSEF_ENVIRONMENT", ("TEST", "DEMO", "PRODUCTION"))
# The seller `seed_dev` makes, where its invoices are to reach KSeF's test environment: its NIP and a token of it there.
KSEF_DEV_NIP = os.environ.get("WAD_KSEF_DEV_NIP", "")
KSEF_DEV_TOKEN = os.environ.get("WAD_KSEF_DEV_TOKEN", "")

# JPK gateway
# Where a JPK_EWP is filed, and the certificate its payload is sealed to. The two are chosen
# together, because the test gateway holds a different private key: a document sealed to the
# wrong certificate is accepted, stored and then rejected as improperly encrypted.
#
# Who files is not here. A file is authorised with the taxpayer's own dane autoryzujące, which
# are the seller's identity and one revenue figure typed in when it is sent.
JPK_GATEWAY_URLS = {
    "TEST": "https://test-e-dokumenty.mf.gov.pl",
    "PRODUCTION": "https://e-dokumenty.mf.gov.pl",
}
JPK_GATEWAY_ENVIRONMENT = _environment_sent_to("WAD_JPK_GATEWAY_ENVIRONMENT", tuple(JPK_GATEWAY_URLS))
JPK_GATEWAY_URL = JPK_GATEWAY_URLS[JPK_GATEWAY_ENVIRONMENT]

# The Ministry reissues these every two years and publishes them on the JPK downloads page.
# Both are in the tree; the path is a setting so a reissued certificate can be put in place
# without waiting for a release.
JPK_GATEWAY_CERTIFICATE = os.environ.get(
    "WAD_JPK_GATEWAY_CERTIFICATE",
    BASE_DIR / "wad" / "jpk_gateway" / "certificates" / f"{JPK_GATEWAY_ENVIRONMENT.lower()}.pem",
)

# e-Deklaracje
# Where a PIT-28 is sent: the Ministry's gateway for returns sent from software, a system of its
# own beside the JPK gateway. The addresses are the WSDL's, with their trailing slash. Nothing is
# encrypted to the Ministry, so there is no certificate; who files is the seller and one revenue
# figure typed in when the return is sent, as for a JPK_EWP.
EDEKLARACJE_URLS = {
    "TEST": "https://test-bramka.edeklaracje.gov.pl/uslugi/dokumenty/",
    "PRODUCTION": "https://bramka.e-deklaracje.mf.gov.pl/uslugi/dokumenty/",
}
EDEKLARACJE_ENVIRONMENT = _environment_sent_to("WAD_EDEKLARACJE_ENVIRONMENT", tuple(EDEKLARACJE_URLS))
EDEKLARACJE_URL = EDEKLARACJE_URLS[EDEKLARACJE_ENVIRONMENT]

# The demo: a deployed instance where visitors try the application from
# start to finish, with KSeF, the JPK gateway and e-Deklaracje behind the fakes. What would act on
# the whole instance is off: the business clock and /fake/, where one visitor would move the date or
# choose the next answer for everyone. Every page says it is the demo. An invoice carries no link to
# verify it, the Ministry's site never having seen it, but for one sent with a token KSeF generated,
# which goes to KSeF's test environment (`ksef.sending._to_real_ksef`). It needs every environment to
# be TEST, so production's configuration, which names PRODUCTION, cannot be made a demo by one stray
# variable. KSeF's DEMO is refused too: a rehearsal goes there, and the fake would take a send there of
# an invoice rehearsed and then edited as a duplicate of the rehearsed copy.
DEMO = os.environ.get("WAD_DEMO", "0") == "1"
if DEMO:
    for name, environment in (
        ("WAD_KSEF_ENVIRONMENT", KSEF_ENVIRONMENT),
        ("WAD_JPK_GATEWAY_ENVIRONMENT", JPK_GATEWAY_ENVIRONMENT),
        ("WAD_EDEKLARACJE_ENVIRONMENT", EDEKLARACJE_ENVIRONMENT),
    ):
        if environment != "TEST":
            message = f"WAD_DEMO=1 needs {name}=TEST, not {environment}."
            raise ImproperlyConfigured(message)

# Sentry
# Errors are reported to the Sentry project WAD_SENTRY_DSN names, as well as written to stderr. What an
# error sends is in wad/error_reports.py. A demo reports under an environment of its own, so it can
# share a project; an instance given no DSN reports nothing.
SENTRY_DSN = os.environ.get("WAD_SENTRY_DSN", "")
if SENTRY_DSN:
    from wad import error_reports

    error_reports.start(SENTRY_DSN, environment="demo" if DEMO else "production")

# CEIDG
# The key to the register's data API (wad/ceidg.py), which the seller form's Find my business asks.
# Without it the button is not offered, but with the fakes on (the demo included), which answer
# from the fake whatever this says. A JWT carrying the name and PESEL of the person it was issued
# to, so a secret on two counts.
CEIDG_API_KEY = os.environ.get("WAD_CEIDG_API_KEY", "")

# Fakes
# An instance that submits nothing to anybody, for exploring the application end to end: KSeF, the
# JPK gateway and e-Deklaracje are fakes (wad/fakes/), whichever environment is named, a rehearsal's
# demo included, and so is CEIDG, whatever key is set; /fake/ shows what they received and sets
# what they answer next. Refused outside a
# local instance or the demo, so a deployment cannot issue its invoices or file its returns into a
# fake.
FAKE_SUBMISSIONS = DEMO or os.environ.get("WAD_FAKE_SUBMISSIONS", "0") == "1"
if FAKE_SUBMISSIONS and not LOCAL and not DEMO:
    message = "WAD_FAKE_SUBMISSIONS needs WAD_DEBUG=1 or WAD_LOCAL=1."
    raise ImproperlyConfigured(message)

# What the fakes received and will answer, in a directory of their own beside the application's
# database, so it goes wherever the instance's data goes and can never be another instance's
# database, and under the database's own name, so two instances sharing a directory keep apart:
# data/db.sqlite3 has data/fake-submissions/db.sqlite3.
FAKES_DB_PATH = DATABASES["default"]["NAME"].parent / "fake-submissions" / DATABASES["default"]["NAME"].name

# The business clock (wad/fakes/clock.py): with the fakes on, every date and time the application
# reads is moved on by an offset kept in its database, so an instance can be run on a day still
# to come and moved forward from /fake/. WAD_FAKE_TODAY, a date, is the day a database whose
# clock was never set starts on. The tests turn the clock on themselves where they name a day.
FAKE_CLOCK = FAKE_SUBMISSIONS and not DEMO
FAKE_TODAY = None
if os.environ.get("WAD_FAKE_TODAY"):
    if not FAKE_SUBMISSIONS:
        message = "WAD_FAKE_TODAY needs WAD_FAKE_SUBMISSIONS=1."
        raise ImproperlyConfigured(message)

    if DEMO:
        message = "WAD_FAKE_TODAY is refused with WAD_DEMO=1, which runs on the real clock."
        raise ImproperlyConfigured(message)

    try:
        FAKE_TODAY = datetime.date.fromisoformat(os.environ["WAD_FAKE_TODAY"])
    except ValueError as e:
        message = f"WAD_FAKE_TODAY must be a date such as 2027-01-15, not {os.environ['WAD_FAKE_TODAY']!r}."
        raise ImproperlyConfigured(message) from e

# Mail
# Every message comes from the instance's own address, DEFAULT_FROM_EMAIL below, on a domain
# whose SPF and DKIM records name this provider, which is what makes it pass DMARC at the
# buyer's end. An invoice carries its seller's address as Reply-To, so the buyer's reply goes
# to the seller. Sending as the seller's own address would fail DMARC for any domain that is
# not set up for this provider, and would let an account send as any address it typed in.
#
# Delivery goes through a provider's submission port rather than straight to the buyer's MX, as
# many hosts block outbound port 25. The port decides how TLS starts: 465 is encrypted
# from the first byte, and everything else is plaintext upgraded by STARTTLS. A client that
# offers the wrong one of the two waits for a greeting the server is not going to send until
# the timeout below runs out.
#
# An instance that has not been given a server to submit through prints the message instead,
# which is what a development machine does: a mistyped covering note costs nothing and no
# address has to exist. All four of the host, the username, the password and the sender's
# address are needed for there to be a submission to make, so any of them missing is the same
# answer as none of them. The username is not taken for the sender: at some providers it is
# an account id rather than an address.
#
# On a local instance, a host given without a username or a password is a local catcher such as
# Mailpit, which keeps every message to be read rather than delivering it. It is spoken to in
# plain SMTP with no login: Django's STARTTLS verifies the certificate, which a catcher's
# self-signed one fails. The sender may be left out there, as the catcher takes any.
# The configurations are written out separately because MAILERS passes OPTIONS straight to
# the backend, and a backend given a setting it has no use for refuses to start rather than
# ignoring it.
mail_host = os.environ.get("WAD_EMAIL_HOST", "")
mail_port = int(os.environ.get("WAD_EMAIL_PORT", "587"))
mail_user = os.environ.get("WAD_EMAIL_USER", "")
mail_password = os.environ.get("WAD_EMAIL_PASSWORD", "")
mail_sender = os.environ.get("WAD_DEFAULT_FROM_EMAIL", "")

MAIL_CATCHER = LOCAL and bool(mail_host) and not mail_user and not mail_password

# Carried as a setting of its own because the answer is wanted on the invoice page, and the
# alternative there is to read it back off the backend's dotted path - which any other
# non-sending backend would defeat while looking like a configured one.
MAIL_CONFIGURED = MAIL_CATCHER or bool(mail_host and mail_user and mail_password and mail_sender)

# Whether some of the four are given but not all: a mistake, which is reported, where an instance
# given none of them runs without mail.
MAIL_HALF_SET = not MAIL_CONFIGURED and any((mail_host, mail_user, mail_password, mail_sender))

if MAIL_CATCHER:
    MAILERS = {
        "default": {
            "BACKEND": "django.core.mail.backends.smtp.EmailBackend",
            "OPTIONS": {"host": mail_host, "port": mail_port, "use_ssl": False, "use_tls": False, "timeout": 30},
        }
    }
elif MAIL_CONFIGURED:
    MAILERS = {
        "default": {
            "BACKEND": "django.core.mail.backends.smtp.EmailBackend",
            "OPTIONS": {
                "host": mail_host,
                "port": mail_port,
                "username": mail_user,
                "password": mail_password,
                "use_ssl": mail_port == 465,
                "use_tls": mail_port != 465,
                # A send happens inside a request, so a provider that stops answering must
                # not hold one of the worker's threads indefinitely.
                "timeout": 30,
            },
        }
    }
else:
    MAILERS = {"default": {"BACKEND": "django.core.mail.backends.console.EmailBackend"}}
    if not MAIL_HALF_SET:
        # `check --deploy` takes printing the mail for a development setting left on.
        SILENCED_SYSTEM_CHECKS = ["mail.E001"]

# Who every message comes from: invoices, invitations, address confirmations and password
# resets. The submission account has to be allowed to send as it.
DEFAULT_FROM_EMAIL = mail_sender or "webmaster@localhost"

# Auth
# Accounts are django-allauth's: an email address and a password, no username on any form, and
# signing up open to anyone, or through an invitation staff send (wad/accounts.py). An address is
# confirmed before the account can log in, which an invitation does by being followed.
LOGIN_URL = "account_login"
LOGIN_REDIRECT_URL = "index"

AUTHENTICATION_BACKENDS = ["allauth.account.auth_backends.AuthenticationBackend"]

ACCOUNT_LOGIN_METHODS = {"email"}
# One password field, which can show what was typed, in place of typing it twice.
ACCOUNT_SIGNUP_FIELDS = ["email*", "password1*"]
ACCOUNT_EMAIL_VERIFICATION = "mandatory"
ACCOUNT_ADAPTER = "wad.accounts.AccountAdapter"
# Every form that sees a password also keeps the data key KSeF tokens are sealed under, and every
# form is worded as the rest of the application.
ACCOUNT_FORMS = {
    "signup": "wad.accounts.SignupForm",
    "login": "wad.accounts.LoginForm",
    "change_password": "wad.accounts.ChangePasswordForm",
    "reset_password": "wad.accounts.ResetPasswordForm",
    "reset_password_from_key": "wad.accounts.ResetPasswordKeyForm",
    "reauthenticate": "wad.accounts.ReauthenticateForm",
}
# A login lasts until the browser is closed, or Django's two weeks with Stay logged in ticked: a cookie
# that outlives the browser is one the account holder chose. Every other
# session, such as one signing up, ends with the browser too.
ACCOUNT_SESSION_REMEMBER = None
SESSION_EXPIRE_AT_BROWSER_CLOSE = True
# The account holder is emailed when the password or two-factor authentication changes.
ACCOUNT_EMAIL_NOTIFICATIONS = True
ACCOUNT_EMAIL_SUBJECT_PREFIX = ""
# A password reset asked for an address with no account mails nothing. Otherwise anyone could
# have the account that delivers invoices write to any address they typed in.
ACCOUNT_EMAIL_UNKNOWN_ACCOUNTS = False
# Whether anyone may sign up, rather than only someone invited (`AccountAdapter.is_open_for_signup`).
# An instance one person runs for themselves needs no sign-up.
OPEN_SIGNUP = os.environ.get("WAD_OPEN_SIGNUP", "0") == "1"
# Each sign-up mails a confirmation to the address typed, and on the demo seeds a year of history,
# so one IP address signs up at most three times a day, enough for two typos. One email address is
# mailed at most five reset links a day, each valid for three days, and five confirmations, the email
# saying it already has an account among them. A password set from a reset link confirms the address
# too, so those five links are enough to log in. allauth merges these over its own limits, action by
# action: 20 resets a minute from one IP address and three minutes between two confirmations are its
# own.
ACCOUNT_RATE_LIMITS = {
    "signup": "3/d/ip",
    "reset_password": "20/m/ip,5/d/key",
    "confirm_email": "1/3m/key,5/d/key",
}

# How many invoice and reminder emails an account sends its buyers in a Polish day, until staff set
# another default or the account's own (wad/mail.py). Without it, there is no limit. At most
# MOST_EMAILS_PER_DAY, the most staff can set, so they can always set an account back to it.
MOST_EMAILS_PER_DAY = 1000
EMAILS_PER_DAY = None
if typed_limit := os.environ.get("WAD_EMAILS_PER_DAY"):
    if not (typed_limit.isascii() and typed_limit.isdigit() and int(typed_limit) <= MOST_EMAILS_PER_DAY):
        message = f"WAD_EMAILS_PER_DAY must be a whole number from 0 to {MOST_EMAILS_PER_DAY}, not {typed_limit!r}."
        raise ImproperlyConfigured(message)

    EMAILS_PER_DAY = int(typed_limit)

# Two-factor authentication: a code from an authenticator app or a security key, and recovery
# codes for when those are lost. Asked for after the password; only once it is given does the
# session hold the data key (wad/keys.py). A key stands beside the password and never in its
# place: allauth's passkey login stays off, as the data key is opened by the password.
MFA_SUPPORTED_TYPES = ["totp", "webauthn", "recovery_codes"]
MFA_ADAPTER = "wad.accounts.TwoFactorAdapter"
# The key the authenticator app's secret and the recovery codes' seed are encrypted under in the
# database (wad/keys.py), kept outside it so that a copy of the database alone cannot make an
# account's codes: 32 random bytes in base64, such as `openssl rand -base64 32` prints.
two_factor_key = _required("WAD_TWO_FACTOR_KEY", "aW5zZWN1cmUtZGV2ZWxvcG1lbnQtMmZhLWtleS0zMmI=")
try:
    TWO_FACTOR_KEY = base64.b64decode(two_factor_key, validate=True)
except binascii.Error:
    TWO_FACTOR_KEY = b""
if len(TWO_FACTOR_KEY) != 32:
    message = "WAD_TWO_FACTOR_KEY must be 32 random bytes in base64, such as `openssl rand -base64 32` prints."
    raise ImproperlyConfigured(message)
MFA_FORMS = {
    "authenticate": "wad.accounts.AuthenticateForm",
    "reauthenticate": "wad.accounts.ReauthenticateWithCodeForm",
    "activate_totp": "wad.accounts.ActivateTOTPForm",
    "deactivate_totp": "wad.accounts.RemoveAppForm",
    "add_webauthn": "wad.accounts.AddKeyForm",
    "edit_webauthn": "wad.accounts.RenameKeyForm",
    "authenticate_webauthn": "wad.accounts.AuthenticateWithKeyForm",
    "reauthenticate_webauthn": "wad.accounts.ReauthenticateWithKeyForm",
}
# The name the authenticator app shows the account under.
MFA_TOTP_ISSUER = "Work Another Day"
# A security key is touched, not asked for its PIN, as it is a second factor. Keys are bound to
# the host they were added on. A local
# instance takes them at http://localhost, which browsers count as secure; an IP address such as
# 127.0.0.1 cannot hold a key.
MFA_WEBAUTHN_USER_VERIFICATION = "discouraged"
# What allauth asks for again before the way an account logs in is changed: the password, or the
# second factor, which is all an account with an authenticator app or a security key is asked for
# (wad.accounts.code_required). A code mailed to the address would let whoever reads the mailbox
# from a session left open remove the second factor.
ACCOUNT_REAUTHENTICATION_METHODS = ["password", "mfa"]

# AI assistants that connect by logging in (wad/oauth.py): allauth's identity provider gives them
# tokens for /mcp, for what the user lets them do. An assistant is known by the document its maker
# publishes, so none registers itself, and holds no secret.
IDP_OIDC_ADAPTER = "wad.oauth.ProviderAdapter"
IDP_OIDC_CIMD_ENABLED = True
IDP_OIDC_AUTH_METHODS = ["none"]
IDP_OIDC_SCOPE_CHOICES = [("read", "Read"), ("write", "Read and change")]
IDP_OIDC_DEFAULT_SCOPES = ["read", "write"]
# An assistant stays connected until it goes this long unused, in seconds: 90 days.
IDP_OIDC_REFRESH_TOKEN_EXPIRES_IN = 90 * 24 * 60 * 60

# Passwords are hashed with Argon2id at the data key's cost (wad/passwords.py). PBKDF2, Django's
# default, checks the hashes made with it, each made again with Argon2id at its owner's next login.
PASSWORD_HASHERS = ["wad.passwords.Argon2PasswordHasher", "django.contrib.auth.hashers.PBKDF2PasswordHasher"]

# Django's four, each refusing in the application's words (wad/passwords.py).
AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "wad.passwords.UserAttributeSimilarityValidator"},
    {"NAME": "wad.passwords.MinimumLengthValidator"},
    {"NAME": "wad.passwords.CommonPasswordValidator"},
    {"NAME": "wad.passwords.NumericPasswordValidator"},
]
