"""The TLS context every outbound request verifies the server with."""

from __future__ import annotations

import functools
from typing import TYPE_CHECKING

import httpx

if TYPE_CHECKING:
    import ssl


@functools.cache
def context() -> ssl.SSLContext:
    """One context for every request, built on the first: building one reads and parses the whole
    CA bundle, about 6ms each time. A context is safe to share between threads.

    Built when first asked for, so a CA bundle that cannot be read fails the requests that need it
    and nothing else.
    """
    return httpx.create_ssl_context()
