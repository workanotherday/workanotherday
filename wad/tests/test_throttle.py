"""Bounds on how much work one caller can make a single-worker deployment do."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from django.core.cache import caches
from django.test import Client, RequestFactory, TestCase, override_settings
from django.urls import reverse

from wad import throttle
from wad.tests.test_keys import EMAIL, PASSWORD, _owner


@override_settings(CLIENT_IP_HEADER="Fly-Client-IP")
class ClientIpTests(TestCase):
    """Behind a proxy that sets a header of its own, which its operator named."""

    def test_the_proxys_view_of_the_client_is_used(self) -> None:
        """Another header, such as an X-Forwarded-For the proxy leaves as it came, is not read."""
        request = MagicMock()
        request.headers = {"Fly-Client-IP": "1.2.3.4", "X-Forwarded-For": "6.6.6.6, 1.2.3.4, 9.9.9.9"}

        assert throttle.client_ip(request) == "1.2.3.4"

    def test_two_visitors_through_one_proxy_are_counted_apart(self) -> None:
        first, second = MagicMock(), MagicMock()
        first.headers = {"Fly-Client-IP": "1.2.3.4", "X-Forwarded-For": "1.2.3.4, 9.9.9.9"}
        second.headers = {"Fly-Client-IP": "5.6.7.8", "X-Forwarded-For": "5.6.7.8, 9.9.9.9"}

        assert not throttle.exceeded(first, "test", 1)
        assert not throttle.exceeded(second, "test", 1)
        assert throttle.exceeded(first, "test", 1)

    def test_one_ipv6_network_is_counted_as_one_visitor(self) -> None:
        """A visitor is commonly given a whole /64, so each of its addresses is not a visitor of its own."""
        first, second, elsewhere = MagicMock(), MagicMock(), MagicMock()
        first.headers = {"Fly-Client-IP": "2001:db8:1:2::1"}
        second.headers = {"Fly-Client-IP": "2001:db8:1:2:ffff::9"}
        elsewhere.headers = {"Fly-Client-IP": "2001:db8:1:3::1"}

        assert not throttle.exceeded(first, "test", 1)
        assert throttle.exceeded(second, "test", 1)
        assert not throttle.exceeded(elsewhere, "test", 1)


@override_settings(CLIENT_IP_HEADER="X-Forwarded-For")
class AddedToHeaderTests(TestCase):
    """Behind a proxy that adds the visitor's address to what the visitor sent in the header."""

    def _client_ip(self, *stated: str) -> str:
        """The address of a request through the proxy at 172.18.0.5, the header sent on the lines given."""
        sent = {"X-Forwarded-For": ",".join(stated)} if stated else {}

        return throttle.client_ip(RequestFactory().get("/", headers=sent, REMOTE_ADDR="172.18.0.5"))

    def test_only_the_address_the_proxy_added_counts(self) -> None:
        """Whatever the visitor wrote before it, on the same line or one of its own, which the server joins."""
        assert self._client_ip("203.0.113.1") == "203.0.113.1"
        assert self._client_ip("6.6.6.6, 127.0.0.1, 203.0.113.1") == "203.0.113.1"
        assert self._client_ip("6.6.6.6", "203.0.113.1") == "203.0.113.1"
        assert self._client_ip("nonsense", "203.0.113.1") == "203.0.113.1"

    def test_a_header_with_no_address_last_counts_as_the_connection(self) -> None:
        """Nothing before it is taken instead: that is the visitor's to write."""
        assert self._client_ip() == "172.18.0.5"
        for stated in ("", " ", "6.6.6.6,", "6.6.6.6, unknown", "6.6.6.6, 203.0.113.1:4711", "[2001:db8::1]"):
            with self.subTest(stated=stated):
                assert self._client_ip(stated) == "172.18.0.5"

    def test_an_ipv4_address_written_as_ipv6_is_the_ipv4_address(self) -> None:
        assert self._client_ip("::ffff:203.0.113.1") == "203.0.113.1"


class NoProxyClientIpTests(TestCase):
    """Where no header is named, as under `make run`: the connection's own address."""

    def test_headers_the_caller_sent_are_ignored(self) -> None:
        """No proxy is known to set either, so both are the caller's to write."""
        request = MagicMock()
        request.headers = {"Fly-Client-IP": "6.6.6.6", "X-Forwarded-For": "1.2.3.4"}
        request.META = {"REMOTE_ADDR": "93.184.216.34"}

        assert throttle.client_ip(request) == "93.184.216.34"

    def test_headers_from_a_private_address_are_ignored_too(self) -> None:
        """A proxy on this machine or its network is trusted only once its header is named."""
        for peer in ("127.0.0.1", "172.18.0.5"):
            request = MagicMock()
            request.headers = {"Fly-Client-IP": "6.6.6.6", "X-Forwarded-For": "1.2.3.4, 9.9.9.9"}
            request.META = {"REMOTE_ADDR": peer}

            assert throttle.client_ip(request) == peer

    def test_two_ipv4_peers_on_a_dual_stack_socket_are_counted_apart(self) -> None:
        """gunicorn listens on [::], so an IPv4 connection arrives as ::ffff:a.b.c.d, which is not
        an IPv6 visitor's /64."""
        first, second = MagicMock(), MagicMock()
        first.headers, second.headers = {}, {}
        first.META = {"REMOTE_ADDR": "::ffff:203.0.113.1"}
        second.META = {"REMOTE_ADDR": "::ffff:203.0.113.2"}

        assert throttle.client_ip(first) == "203.0.113.1"
        assert not throttle.exceeded(first, "test", 1)
        assert not throttle.exceeded(second, "test", 1)
        assert throttle.exceeded(first, "test", 1)

    def test_it_falls_back_to_the_peer_address(self) -> None:
        request = MagicMock()
        request.headers = {}
        request.META = {"REMOTE_ADDR": "5.6.7.8"}

        assert throttle.client_ip(request) == "5.6.7.8"


class WindowTests(TestCase):
    """Attempts are counted by the hour of the clock."""

    def _exceeded_at(self, seconds: int) -> bool:
        request = RequestFactory().get("/", REMOTE_ADDR="1.1.1.1")
        with patch("wad.throttle.time.time", return_value=seconds):
            return throttle.exceeded(request, "test", 2)

    def test_refused_attempts_do_not_put_off_the_next_hour(self) -> None:
        """A caller that goes on asking while refused is answered again once the hour is over."""
        hour = 1_000 * throttle.WINDOW_SECONDS

        assert [self._exceeded_at(hour + minute * 60) for minute in (0, 1, 2, 30, 59)] == [
            False,
            False,
            True,
            True,
            True,
        ]
        assert not self._exceeded_at(hour + throttle.WINDOW_SECONDS)


@override_settings(CLIENT_IP_HEADER="Fly-Client-IP")
class FloodTests(TestCase):
    """A used-up limit on logging in stays used up however many networks others ask from."""

    # More than the entries Django's own default cache holds.
    NETWORKS = 400

    def setUp(self) -> None:
        _owner()
        for _ in range(5):
            self._log_in("wrong")

        self.assertContains(self._log_in(PASSWORD), "Too many tries.")

    def _log_in(self, password: str):  # noqa: ANN202
        return Client().post(
            reverse("account_login"),
            {"login": EMAIL, "password": password},
            headers={"Fly-Client-IP": "203.0.113.1"},
        )

    def test_tokens_that_do_not_work_do_not_push_it_out(self) -> None:
        """Cheap to send, so they are counted in a cache of their own: the other is kept as small as
        Django's here, and loses nothing to them."""
        with patch.object(caches["default"], "_max_entries", 300):
            for network in range(self.NETWORKS):
                refused = self.client.post(
                    reverse("mcp"),
                    headers={"Authorization": "Bearer rubbish", "Fly-Client-IP": f"2001:db8:0:{network:x}::1"},
                )
                assert refused.status_code == 401

            self.assertContains(self._log_in(PASSWORD), "Too many tries.")

    def test_reset_links_asked_for_do_not_push_it_out(self) -> None:
        for network in range(self.NETWORKS):
            self.client.post(
                reverse("account_reset_password"),
                {"email": f"nobody{network}@example.com"},
                headers={"Fly-Client-IP": f"2001:db8:0:{network:x}::1"},
            )

        self.assertContains(self._log_in(PASSWORD), "Too many tries.")
