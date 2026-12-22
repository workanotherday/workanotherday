"""Which mailer a deployment gets, which is decided by what it was given rather than by DEBUG.

An instance that prints invoices to its log instead of sending them records every one of them
as delivered, so what picks between the two backends is worth holding to. The module is loaded
here under a name of its own rather than reloaded in place, so a test's environment cannot
leak into the settings the rest of the suite is running under.
"""

from __future__ import annotations

import base64
import datetime
import importlib.util
import os
import pathlib
import subprocess
import sys
from typing import TYPE_CHECKING
from unittest import mock

import pytest
from django.core.exceptions import ImproperlyConfigured
from django.test import SimpleTestCase

from wad.tests.deployment import DEPLOYED

if TYPE_CHECKING:
    from types import ModuleType

SETTINGS_PATH = pathlib.Path(__file__).resolve().parent.parent.parent / "config" / "settings.py"

CONSOLE = "django.core.mail.backends.console.EmailBackend"
SMTP = "django.core.mail.backends.smtp.EmailBackend"

# What a deployment has to name before it will start, each with what it can be.
ENVIRONMENTS = {
    "WAD_KSEF_ENVIRONMENT": ("TEST", "DEMO", "PRODUCTION"),
    "WAD_JPK_GATEWAY_ENVIRONMENT": ("TEST", "PRODUCTION"),
    "WAD_EDEKLARACJE_ENVIRONMENT": ("TEST", "PRODUCTION"),
}

SERVER = {
    "WAD_EMAIL_HOST": "smtp.example.com",
    "WAD_EMAIL_USER": "account-id",
    "WAD_EMAIL_PASSWORD": "s3cret",
    "WAD_DEFAULT_FROM_EMAIL": "invoices@example.com",
}


def _settings(*, without: str = "", **environment: str) -> ModuleType:
    """The settings module as it comes out under an environment of the test's choosing: a deployment's,
    `without` one of its variables, with those given."""
    spec = importlib.util.spec_from_file_location("settings_under_test", SETTINGS_PATH)
    assert spec is not None
    assert spec.loader is not None

    module = importlib.util.module_from_spec(spec)

    given = {name: value for name, value in {**DEPLOYED, **environment}.items() if name != without}
    with mock.patch.dict(os.environ, given, clear=True):
        spec.loader.exec_module(module)

    return module


def _mailer(**environment: str) -> dict:
    """The one mailer those settings configure."""
    return _settings(**environment).MAILERS["default"]


def _check_deploy(**environment: str) -> subprocess.CompletedProcess[str]:
    """`manage.py check --deploy` on an instance given this environment."""
    return subprocess.run(
        [sys.executable, "manage.py", "check", "--deploy"],
        cwd=SETTINGS_PATH.parent.parent,
        env={**DEPLOYED, **environment},
        check=False,
        capture_output=True,
        text=True,
    )


MAKEFILE = SETTINGS_PATH.parent.parent / "Makefile"
RUN_SH = SETTINGS_PATH.parent.parent / "run.sh"


class BackendChoiceTests(SimpleTestCase):
    def test_a_named_server_is_submitted_to(self) -> None:
        assert _mailer(**SERVER)["BACKEND"] == SMTP

    def test_an_instance_given_nothing_prints_instead(self) -> None:
        assert _mailer()["BACKEND"] == CONSOLE

    def test_a_deployment_in_development_still_submits(self) -> None:
        """The backend follows what the instance was given, DEBUG deciding nothing here."""
        assert _mailer(WAD_DEBUG="1", **SERVER)["BACKEND"] == SMTP

    def test_a_development_machine_given_nothing_prints(self) -> None:
        assert _mailer(WAD_DEBUG="1")["BACKEND"] == CONSOLE

    def test_half_a_configuration_is_no_configuration(self) -> None:
        """There is no submission to make without all four, so any one of them missing is the
        same answer as none of them: print it rather than open a connection that can only be
        refused, and say on the invoice that nothing was sent."""
        for missing in SERVER:
            given = {name: value for name, value in SERVER.items() if name != missing}

            with self.subTest(missing=missing):
                assert _mailer(**given)["BACKEND"] == CONSOLE

    def test_an_instance_given_some_of_the_four_is_half_set(self) -> None:
        """Somebody meant it to have a mail server, unlike an instance given none of them."""
        assert not _settings().MAIL_HALF_SET
        assert not _settings(**SERVER).MAIL_HALF_SET

        for name, value in SERVER.items():
            others = {other: each for other, each in SERVER.items() if other != name}

            with self.subTest(name=name):
                assert _settings(**{name: value}).MAIL_HALF_SET
                assert _settings(**others).MAIL_HALF_SET

    def test_the_credentials_are_passed_to_the_backend(self) -> None:
        options = _mailer(**SERVER)["OPTIONS"]

        assert options["host"] == "smtp.example.com"
        assert options["username"] == "account-id"
        assert options["password"] == "s3cret"

    def test_every_message_comes_from_the_address_given(self) -> None:
        """The sender is its own setting: the username is an account id at some providers."""
        assert _settings(**SERVER).DEFAULT_FROM_EMAIL == "invoices@example.com"

    def test_loading_them_leaves_the_suite_s_own_settings_alone(self) -> None:
        """A second copy of the module under the name Django knows would be found instead."""
        _settings(**SERVER)

        assert "settings_under_test" not in sys.modules


class DeploymentCheckTests(SimpleTestCase):
    """What `manage.py check --deploy` says of an instance's mail."""

    def test_an_instance_without_a_mail_server_passes(self) -> None:
        checked = _check_deploy()

        assert checked.returncode == 0, checked.stderr
        assert "mail." not in checked.stderr

    def test_half_a_configuration_fails(self) -> None:
        checked = _check_deploy(**{**SERVER, "WAD_EMAIL_PASSWORD": ""})

        assert checked.returncode == 1
        assert "mail.E001" in checked.stderr


class TransportSecurityTests(SimpleTestCase):
    """How TLS starts is the port's to decide: offering the wrong one waits for a greeting
    that is not coming until the timeout runs out.
    """

    def test_the_submission_port_upgrades_with_starttls(self) -> None:
        options = _mailer(WAD_EMAIL_PORT="587", **SERVER)["OPTIONS"]

        assert options["port"] == 587
        assert options["use_tls"]
        assert not options["use_ssl"]

    def test_587_is_what_a_deployment_gets_without_saying(self) -> None:
        options = _mailer(**SERVER)["OPTIONS"]

        assert options["port"] == 587
        assert options["use_tls"]

    def test_465_is_encrypted_from_the_first_byte(self) -> None:
        options = _mailer(WAD_EMAIL_PORT="465", **SERVER)["OPTIONS"]

        assert options["port"] == 465
        assert options["use_ssl"]
        assert not options["use_tls"]

    def test_a_provider_on_another_port_is_taken_to_mean_starttls(self) -> None:
        options = _mailer(WAD_EMAIL_PORT="2525", **SERVER)["OPTIONS"]

        assert options["use_tls"]
        assert not options["use_ssl"]


class MailCatcherTests(SimpleTestCase):
    """A local catcher such as Mailpit: in development, a host given without a username or a password."""

    def test_development_given_only_a_host_submits_to_it(self) -> None:
        loaded = _settings(WAD_DEBUG="1", WAD_EMAIL_HOST="mailpit", WAD_EMAIL_PORT="1025")
        mailer = loaded.MAILERS["default"]

        assert loaded.MAIL_CATCHER
        assert loaded.MAIL_CONFIGURED
        assert mailer["BACKEND"] == SMTP
        assert mailer["OPTIONS"]["host"] == "mailpit"
        assert mailer["OPTIONS"]["port"] == 1025

    def test_the_catcher_is_spoken_to_in_plain_smtp_without_a_login(self) -> None:
        """Django's STARTTLS verifies the certificate, which a catcher's self-signed one fails."""
        options = _mailer(WAD_DEBUG="1", WAD_EMAIL_HOST="mailpit", WAD_EMAIL_PORT="1025")["OPTIONS"]

        assert not options["use_tls"]
        assert not options["use_ssl"]
        assert "username" not in options
        assert "password" not in options

    def test_the_catcher_takes_the_sender_given(self) -> None:
        loaded = _settings(WAD_DEBUG="1", WAD_EMAIL_HOST="mailpit", WAD_DEFAULT_FROM_EMAIL="wad@example.com")

        assert loaded.MAIL_CATCHER
        assert loaded.DEFAULT_FROM_EMAIL == "wad@example.com"

    def test_a_deployment_given_only_a_host_still_prints(self) -> None:
        """Production is never pointed at a catcher: without credentials it has nothing to submit."""
        loaded = _settings(WAD_EMAIL_HOST="mailpit")

        assert not loaded.MAIL_CATCHER
        assert loaded.MAILERS["default"]["BACKEND"] == CONSOLE

    def test_development_given_one_credential_still_prints(self) -> None:
        """Half a login is half a configuration, as it is anywhere else."""
        for credential in ("WAD_EMAIL_USER", "WAD_EMAIL_PASSWORD"):
            given = {"WAD_DEBUG": "1", "WAD_EMAIL_HOST": "smtp.example.com", credential: SERVER[credential]}

            with self.subTest(credential=credential):
                assert not _settings(**given).MAIL_CATCHER
                assert _mailer(**given)["BACKEND"] == CONSOLE

    def test_development_given_a_provider_submits_to_it_as_a_deployment_does(self) -> None:
        loaded = _settings(WAD_DEBUG="1", **SERVER)

        assert not loaded.MAIL_CATCHER
        assert loaded.MAILERS["default"]["OPTIONS"]["use_tls"]
        assert loaded.MAILERS["default"]["OPTIONS"]["username"] == SERVER["WAD_EMAIL_USER"]


class EnvironmentTests(SimpleTestCase):
    """Which KSeF, JPK gateway and e-Deklaracje an instance sends to.

    Falling back to a test one would have a deployment that lost its setting send real invoices and
    returns where they count for nothing. Read lazily instead, a typo surfaces as a KeyError while an
    invoice is being issued or its verification link drawn, which is the worst moment to find out how
    a machine was configured.
    """

    def test_a_deployment_not_told_which_stops_the_process(self) -> None:
        """Naming the setting and what it can be. Set to nothing is not told."""
        for name, possible in ENVIRONMENTS.items():
            message = f"{name} must be set on a deployed instance, to one of {', '.join(possible)}."

            with self.subTest(name=name, given="nothing"), pytest.raises(ImproperlyConfigured, match=f"^{message}$"):
                _settings(without=name)

            with self.subTest(name=name, given="empty"), pytest.raises(ImproperlyConfigured, match=f"^{message}$"):
                _settings(**{name: ""})

    def test_the_demo_is_told_as_any_deployment_is(self) -> None:
        for name in ENVIRONMENTS:
            with self.subTest(name=name), pytest.raises(ImproperlyConfigured, match=f"{name} must be set"):
                _settings(**{"WAD_DEMO": "1", name: ""})

    def test_a_local_instance_gets_the_test_ones_without_saying(self) -> None:
        unsaid = dict.fromkeys(ENVIRONMENTS, "")

        for local in ({"WAD_DEBUG": "1"}, {"WAD_LOCAL": "1", "WAD_ALLOWED_HOSTS": "localhost"}):
            with self.subTest(local=local):
                loaded = _settings(**local, **unsaid)

                assert loaded.KSEF_ENVIRONMENT == "TEST"
                assert loaded.JPK_GATEWAY_URL == "https://test-e-dokumenty.mf.gov.pl"
                assert loaded.EDEKLARACJE_URL == "https://test-bramka.edeklaracje.gov.pl/uslugi/dokumenty/"

    def test_each_one_there_is_is_accepted(self) -> None:
        for name, possible in ENVIRONMENTS.items():
            for environment in possible:
                with self.subTest(name=name, environment=environment):
                    loaded = _settings(**{name: environment})

                    assert getattr(loaded, name.removeprefix("WAD_")) == environment

    def test_a_name_the_ministry_does_not_run_stops_the_process(self) -> None:
        """On a local instance too."""
        for name, possible in ENVIRONMENTS.items():
            for wrong in {"PROD", "production", "Test", "DEMO"} - set(possible):
                for debug in ("0", "1"):
                    with (
                        self.subTest(name=name, wrong=wrong, debug=debug),
                        pytest.raises(ImproperlyConfigured, match=f"{name} must be one of .*, not '{wrong}'"),
                    ):
                        _settings(**{"WAD_DEBUG": debug, name: wrong})


class FakeSubmissionsTests(SimpleTestCase):
    """The switch that puts fakes in the place of KSeF and the JPK gateway, which only development may turn on."""

    def test_an_instance_submits_for_real_without_saying(self) -> None:
        assert not _settings().FAKE_SUBMISSIONS

    def test_development_may_turn_it_on(self) -> None:
        assert _settings(WAD_DEBUG="1", WAD_FAKE_SUBMISSIONS="1").FAKE_SUBMISSIONS

    def test_a_deployment_that_asks_for_it_stops_the_process(self) -> None:
        """A deployment issuing its invoices into a fake would record them as sent."""
        for hosts in ("", "wad.example.com", "localhost,127.0.0.1"):
            with self.subTest(hosts=hosts), pytest.raises(ImproperlyConfigured, match="WAD_FAKE_SUBMISSIONS"):
                _settings(WAD_FAKE_SUBMISSIONS="1", WAD_ALLOWED_HOSTS=hosts)

    def test_a_local_instance_may_turn_it_on_without_debug(self) -> None:
        """A test instance, which shows an error page rather than a traceback."""
        loaded = _settings(WAD_FAKE_SUBMISSIONS="1", WAD_LOCAL="1", WAD_ALLOWED_HOSTS="localhost,127.0.0.1")

        assert loaded.FAKE_SUBMISSIONS
        assert not loaded.DEBUG

    def test_the_fakes_keep_their_state_beside_the_database(self) -> None:
        """So it goes wherever the instance's data goes."""
        loaded = _settings(WAD_DB_PATH="/app/data/db.sqlite3")

        assert pathlib.Path("/app/data/fake-submissions/db.sqlite3") == loaded.FAKES_DB_PATH

    def test_two_databases_in_one_directory_have_fakes_of_their_own(self) -> None:
        """Otherwise one instance's /fake/ would show the other's invoices and take its next answer.
        And none is ever another instance's database, whatever the databases are called."""
        databases = [pathlib.Path(f"/srv/{name}") for name in ("db.sqlite3", "db.db", "db.fakes.db", "db")]
        fakes = [_settings(WAD_DB_PATH=str(database)).FAKES_DB_PATH for database in databases]

        assert len(set(fakes)) == len(fakes), fakes
        assert not set(fakes) & set(databases)
        assert all(path.parent == pathlib.Path("/srv/fake-submissions") for path in fakes)


class DemoTests(SimpleTestCase):
    """The switch that makes a deployed instance the demo: the fakes without the business clock."""

    def test_an_instance_is_not_the_demo_without_saying(self) -> None:
        assert not _settings().DEMO

    def test_a_deployment_may_be_the_demo(self) -> None:
        """With the fakes on, and the clock off, as one visitor moving it would move it for all."""
        loaded = _settings(WAD_DEMO="1", WAD_ALLOWED_HOSTS="demo.example.com")

        assert loaded.DEMO
        assert not loaded.LOCAL
        assert loaded.FAKE_SUBMISSIONS
        assert not loaded.FAKE_CLOCK

    def test_development_may_be_the_demo_too(self) -> None:
        """Asking for the fakes as well changes nothing: the clock stays off."""
        loaded = _settings(WAD_DEBUG="1", WAD_DEMO="1", WAD_FAKE_SUBMISSIONS="1")

        assert loaded.FAKE_SUBMISSIONS
        assert not loaded.FAKE_CLOCK

    def test_a_production_environment_stops_the_process(self) -> None:
        """So production's configuration cannot be made the demo by one stray variable."""
        for name in ENVIRONMENTS:
            with (
                self.subTest(name=name),
                pytest.raises(ImproperlyConfigured, match=f"WAD_DEMO=1 needs {name}=TEST, not PRODUCTION"),
            ):
                _settings(WAD_DEMO="1", **{name: "PRODUCTION"})

    def test_sending_where_a_rehearsal_goes_stops_the_process(self) -> None:
        """A rehearsal goes to KSeF demo, where the fake would take a send of the same invoice, edited since, as a
        duplicate of the rehearsed copy, and record the send accepted under the rehearsal's KSeF number."""
        with pytest.raises(ImproperlyConfigured, match="WAD_DEMO=1 needs WAD_KSEF_ENVIRONMENT=TEST, not DEMO"):
            _settings(WAD_DEMO="1", WAD_KSEF_ENVIRONMENT="DEMO")

    def test_signing_up_and_the_emails_about_an_account_are_limited_by_the_day(self) -> None:
        """Three sign-ups from one IP address, each mailing the address typed, and on the demo seeding a
        year; five reset links and five confirmations to one email address. allauth merges these over its
        own limits action by action, so those it has for resets and confirmations are repeated."""
        limits = {
            "signup": "3/d/ip",
            "reset_password": "20/m/ip,5/d/key",
            "confirm_email": "1/3m/key,5/d/key",
        }

        assert limits == _settings(WAD_DEMO="1").ACCOUNT_RATE_LIMITS
        assert limits == _settings().ACCOUNT_RATE_LIMITS

    def test_a_day_to_start_on_stops_the_process(self) -> None:
        """The demo runs on the real clock, so the day would quietly be ignored."""
        with pytest.raises(ImproperlyConfigured, match="WAD_FAKE_TODAY is refused with WAD_DEMO=1"):
            _settings(WAD_DEMO="1", WAD_FAKE_SUBMISSIONS="1", WAD_FAKE_TODAY="2027-01-15")


class ErrorReportingTests(SimpleTestCase):
    """Which process reports errors to Sentry, and under which environment. What an error sends is
    test_error_reports.py's."""

    DSN = "https://public@o1.ingest.de.sentry.io/1"

    def _reports_as(self, start: str, **environment: str) -> str:
        """The environment a process started by `start` reports under, or nothing where it reports none."""
        code = f"{start}\nimport sentry_sdk; client = sentry_sdk.get_client(); "
        code += "print(client.options['environment'] if client.is_active() else '')"
        done = subprocess.run(
            [sys.executable, "-c", code],
            cwd=SETTINGS_PATH.parent.parent,
            env={
                "PATH": os.environ["PATH"],
                "DJANGO_SETTINGS_MODULE": "config.settings",
                "SENTRY_AGENT_HINTS": "0",
                **DEPLOYED,
                **environment,
            },
            capture_output=True,
            text=True,
            check=True,
        )

        return done.stdout.splitlines()[-1]

    def test_the_site_reports_as_production_and_the_demo_as_the_demo(self) -> None:
        """To the same project, where they are told apart."""
        assert self._reports_as("import config.wsgi", WAD_SENTRY_DSN=self.DSN) == "production"
        assert self._reports_as("import config.wsgi", WAD_SENTRY_DSN=self.DSN, WAD_DEMO="1") == "demo"

    def test_the_site_given_no_project_reports_nothing(self) -> None:
        """Nor to the one in SENTRY_DSN, which the SDK reads when it is started without any."""
        assert not self._reports_as("import config.wsgi", SENTRY_DSN=self.DSN)

    def test_a_command_reports_but_not_the_shell(self) -> None:
        """A command can run with nobody watching, as the migrations do when the container starts.
        Whoever types in the shell sees the error, whose text can name a person."""
        for command, reports_as in (("migrate", "production"), ("shell", "")):
            with self.subTest(command=command):
                start = f"import sys, manage; sys.argv = ['manage.py', '{command}', '--help']\n"
                start += "try: manage.main()\nexcept SystemExit: pass"

                assert self._reports_as(start, WAD_SENTRY_DSN=self.DSN) == reports_as

    def test_a_script_reports_nothing(self) -> None:
        """Whoever runs it sees its error."""
        assert not self._reports_as("import django; django.setup()", WAD_SENTRY_DSN=self.DSN)

    def test_settings_that_stop_the_process_are_reported(self) -> None:
        start = "from django.core.exceptions import ImproperlyConfigured\n"
        start += "import sys, manage; sys.argv = ['manage.py', 'migrate']\n"
        start += "try: manage.main()\nexcept ImproperlyConfigured: pass"

        assert self._reports_as(start, WAD_SENTRY_DSN=self.DSN, WAD_KSEF_ENVIRONMENT="") == "production"


class ClientIpHeaderTests(SimpleTestCase):
    def test_no_header_is_trusted_unless_the_settings_name_it(self) -> None:
        assert not _settings().CLIENT_IP_HEADER
        assert _settings(WAD_CLIENT_IP_HEADER="X-Forwarded-For").CLIENT_IP_HEADER == "X-Forwarded-For"


class SignupAndEmailLimitTests(SimpleTestCase):
    """Open sign-up and the daily email limit are off unless the settings turn them on."""

    def test_an_instance_given_nothing_is_closed_to_sign_up_and_has_no_email_limit(self) -> None:
        loaded = _settings()

        assert not loaded.OPEN_SIGNUP
        assert loaded.EMAILS_PER_DAY is None

    def test_the_email_limit_is_the_number_given(self) -> None:
        assert _settings(WAD_EMAILS_PER_DAY="25").EMAILS_PER_DAY == 25

    def test_an_email_limit_that_is_not_a_whole_number_staff_could_set_is_refused(self) -> None:
        for typed in ("ten", "-1", "2.5", "\N{SUPERSCRIPT TWO}", "1001"):
            with self.subTest(typed=typed), pytest.raises(ImproperlyConfigured, match="WAD_EMAILS_PER_DAY"):
                _settings(WAD_EMAILS_PER_DAY=typed)


class SubdomainHstsTests(SimpleTestCase):
    """Whether HTTPS is asked of the host's subdomains too (WAD_HSTS_SUBDOMAINS), which may be somebody else's."""

    def test_only_the_host_itself_unless_asked_for(self) -> None:
        loaded = _settings()

        assert loaded.SECURE_HSTS_SECONDS
        assert not loaded.SECURE_HSTS_INCLUDE_SUBDOMAINS
        assert not loaded.SECURE_HSTS_PRELOAD

    def test_never_on_a_local_instance(self) -> None:
        loaded = _settings(WAD_LOCAL="1", WAD_ALLOWED_HOSTS="localhost", WAD_HSTS_SUBDOMAINS="1")

        assert not loaded.SECURE_HSTS_INCLUDE_SUBDOMAINS
        assert not loaded.SECURE_HSTS_PRELOAD


class SiteAddressTests(SimpleTestCase):
    """The demo the application's pages link to and the address its users write to
    (wad/templatetags/sites.py), which the settings give."""

    def test_an_instance_given_none_links_to_none(self) -> None:
        loaded = _settings()

        assert (loaded.DEMO_URL, loaded.SUPPORT_EMAIL) == ("", "")

    def test_the_demo_is_an_origin_without_a_slash_at_the_end(self) -> None:
        """Which a link adds its path to."""
        assert _settings(WAD_DEMO_URL="https://demo.example.com/").DEMO_URL == "https://demo.example.com"

    def test_a_local_instance_s_links_name_the_port_make_serves_it_on(self) -> None:
        """The image's by default, and each target tells its instance its own."""
        makefile = MAKEFILE.read_text()

        assert f"--bind [::]:{_settings(WAD_DEBUG='1').LOCAL_PORT} " in RUN_SH.read_text()
        assert "APP := WAD_LOCAL_PORT=$(APP_PORT) $(MANAGE)" in makefile
        assert makefile.count("$(APP) seed_dev") == 2
        assert "$(APP) runserver 127.0.0.1:$(APP_PORT)" in makefile
        assert "WAD_LOCAL_PORT=$(DEMO_PORT) " in makefile


class LocalInstanceTests(SimpleTestCase):
    """An instance on this machine, served over plain HTTP: development, or one asked for with WAD_LOCAL=1."""

    def test_development_is_local(self) -> None:
        assert _settings(WAD_DEBUG="1").LOCAL

    def test_a_local_instance_answering_only_on_loopback_is_plain_http(self) -> None:
        loaded = _settings(WAD_LOCAL="1", WAD_ALLOWED_HOSTS="localhost,127.0.0.1,[::1]")

        assert loaded.LOCAL
        assert not loaded.SECURE_SSL_REDIRECT
        assert not loaded.SESSION_COOKIE_SECURE
        assert not loaded.CSRF_COOKIE_SECURE
        assert loaded.SECURE_HSTS_SECONDS == 0

    def test_naming_only_loopback_hosts_does_not_make_a_deployment_local(self) -> None:
        """A proxy that passes Host: 127.0.0.1 lets a deployment answer with only loopback hosts named, so a
        misconfiguration there must not switch off HTTPS or let the seed in."""
        loaded = _settings(WAD_ALLOWED_HOSTS="127.0.0.1")

        assert not loaded.LOCAL
        assert loaded.SECURE_SSL_REDIRECT
        assert loaded.SESSION_COOKIE_SECURE

    def test_asking_for_a_local_instance_that_answers_other_hosts_stops_the_process(self) -> None:
        for hosts in ("", "wad.example.com", "localhost,wad.example.com", "localhost,"):
            with self.subTest(hosts=hosts), pytest.raises(ImproperlyConfigured, match="WAD_LOCAL=1 needs"):
                _settings(WAD_LOCAL="1", WAD_ALLOWED_HOSTS=hosts)

    def test_a_local_instance_mails_a_local_catcher(self) -> None:
        loaded = _settings(
            WAD_LOCAL="1", WAD_ALLOWED_HOSTS="localhost", WAD_EMAIL_HOST="mailpit", WAD_EMAIL_PORT="1025"
        )

        assert loaded.MAIL_CATCHER
        assert loaded.MAILERS["default"]["OPTIONS"]["host"] == "mailpit"


class FakeClockTests(SimpleTestCase):
    """The business clock, which comes with the fakes, and the day it starts on."""

    def test_the_clock_moves_only_with_the_fakes_on(self) -> None:
        assert not _settings().FAKE_CLOCK
        assert _settings(WAD_DEBUG="1", WAD_FAKE_SUBMISSIONS="1").FAKE_CLOCK

    def test_a_day_to_start_on_is_read_as_a_date(self) -> None:
        loaded = _settings(WAD_DEBUG="1", WAD_FAKE_SUBMISSIONS="1", WAD_FAKE_TODAY="2027-01-15")

        assert datetime.date(2027, 1, 15) == loaded.FAKE_TODAY
        assert _settings(WAD_DEBUG="1", WAD_FAKE_SUBMISSIONS="1").FAKE_TODAY is None

    def test_a_day_to_start_on_without_the_fakes_stops_the_process(self) -> None:
        """Without them the clock is the real one, and the day would quietly be ignored."""
        with pytest.raises(ImproperlyConfigured, match="WAD_FAKE_TODAY needs WAD_FAKE_SUBMISSIONS"):
            _settings(WAD_DEBUG="1", WAD_FAKE_TODAY="2027-01-15")

    def test_a_day_that_is_not_a_date_stops_the_process(self) -> None:
        for wrong in ("15.01.2027", "2027-02-30", "tomorrow"):
            with self.subTest(wrong=wrong), pytest.raises(ImproperlyConfigured, match="WAD_FAKE_TODAY must be"):
                _settings(WAD_DEBUG="1", WAD_FAKE_SUBMISSIONS="1", WAD_FAKE_TODAY=wrong)


class TwoFactorKeyTests(SimpleTestCase):
    """The key the two-factor secrets are sealed under, which only development may go without."""

    def test_the_key_is_read_as_its_32_bytes(self) -> None:
        assert _settings().TWO_FACTOR_KEY == b"deployment-two-factor-key-32-byt"

    def test_a_deployment_without_it_stops_the_process(self) -> None:
        with pytest.raises(ImproperlyConfigured, match="WAD_TWO_FACTOR_KEY must be set"):
            _settings(WAD_TWO_FACTOR_KEY="")

    def test_development_has_a_key_of_its_own(self) -> None:
        assert len(_settings(WAD_DEBUG="1", WAD_TWO_FACTOR_KEY="").TWO_FACTOR_KEY) == 32

    def test_a_key_that_is_not_32_bytes_in_base64_stops_the_process(self) -> None:
        for wrong in ("not base64!", base64.b64encode(b"sixteen byte key").decode(), "a" * 43):
            with self.subTest(wrong=wrong), pytest.raises(ImproperlyConfigured, match="must be 32 random bytes"):
                _settings(WAD_TWO_FACTOR_KEY=wrong)
