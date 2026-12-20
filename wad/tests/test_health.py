"""The health page, as a platform's check asks for it through a proxy that ends HTTPS."""

from __future__ import annotations

from typing import ClassVar

from django.test import TestCase, override_settings
from django.urls import reverse


class HealthCheckTests(TestCase):
    """A check sent as a proxy forwards a request."""

    hosts = "wad.example.com"
    path = "/health/"
    headers: ClassVar = {"Host": "wad.example.com", "X-Forwarded-Proto": "https"}

    def setUp(self) -> None:
        # As a deployment runs: plain HTTP redirected to HTTPS, and only the hosts its configuration names served.
        deployed = override_settings(SECURE_SSL_REDIRECT=True, ALLOWED_HOSTS=self.hosts.split(","))
        deployed.enable()
        self.addCleanup(deployed.disable)

    def test_the_check_passes(self) -> None:
        """The proxy ends HTTPS, so the check's headers are what keep it from being redirected,
        as a plain request is."""
        response = self.client.get(self.path, headers=self.headers)

        assert response.status_code == 200
        assert response.content == b"ok"

    def test_a_request_without_the_proxy_s_headers_is_redirected(self) -> None:
        response = self.client.get(self.path, headers={"Host": self.headers["Host"]})

        assert response.status_code == 301
        assert response["Location"] == f"https://{self.headers['Host']}{self.path}"

    def test_it_is_the_page_the_check_names(self) -> None:
        assert reverse("health") == self.path
