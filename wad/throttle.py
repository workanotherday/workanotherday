from __future__ import annotations

import contextlib
import ipaddress
import time
from typing import TYPE_CHECKING

from django.conf import settings
from django.core.cache import cache, caches
from django.db.models import F
from django.utils import timezone

from wad.calendar_utils import POLAND_TZ
from wad.models import WrongCodes

if TYPE_CHECKING:
    import datetime

    from django.contrib.auth.base_user import AbstractBaseUser
    from django.contrib.auth.models import User
    from django.http import HttpRequest

# Deliberately loose. This is not the security boundary - an MCP token carries 30 random
# characters, so guessing one is not a thing a rate limit needs to prevent - but a bound on how
# much work one caller can make a single-worker deployment do. A model works in bursts: listing
# the tools, then calling several to answer one question. Set well above a conversation's worth
# so that using the thing is never what trips it, and far below what would keep the single
# worker busy for an hour.
TOOL_CALLS = 600

# How many requests to /mcp whose token does not work one address may make in an hour before its next
# are refused without looking their tokens up. An assistant on the web calls from its maker's servers,
# whose addresses all its users share, so it is set well above what they send by connecting and by an
# expired token, and each request costs two lookups by an index.
REFUSED_CALLS = 6000

# How many wrong two-factor codes an account can be given in a day, in Poland, before every code is
# refused until the next. allauth lets through five in five minutes, which a mistyping person meets
# first, but which makes 1,440 a day: a year of them finds a six-digit code two times in five. At this
# many, a year finds one in 0.7% of cases.
WRONG_CODES_PER_DAY = 20

WINDOW_SECONDS = 60 * 60

# The network one IPv6 visitor is counted by.
IPV6 = 6
IPV6_PREFIX = 64


def client_ip(request: HttpRequest) -> str:
    """The address to count against: the visitor's.

    Behind a proxy, the one in the header its operator named (`settings.CLIENT_IP_HEADER`): the last
    address there, as a proxy that adds to what the visitor sent adds at the end, and everything
    before it is the visitor's to write. With no header named, or no address last in it, the
    connection's own address: the visitor's where nothing stands in front, as under `make run`, and
    behind a proxy the proxy's, so all visitors are counted as one.

    An IPv4 address that reached a dual-stack socket as IPv6 (`::ffff:203.0.113.1`) is given as
    the IPv4 address it is.
    """
    if settings.CLIENT_IP_HEADER:
        *_, last = request.headers.get(settings.CLIENT_IP_HEADER, "").split(",")
        stated = _address(last.strip())
        if stated:
            return stated

    return _address(request.META.get("REMOTE_ADDR", ""))


def _address(written: str) -> str:
    """The IP address written, an IPv4-mapped IPv6 one as the IPv4 address it carries, or nothing
    where it is none."""
    try:
        parsed = ipaddress.ip_address(written)
    except ValueError:
        return ""

    if isinstance(parsed, ipaddress.IPv6Address) and parsed.ipv4_mapped is not None:
        return str(parsed.ipv4_mapped)

    return written


def _counted_as(address: str) -> str:
    """What one visitor is counted as: its address, or for IPv6 the /64 network it is in, which
    a single visitor is commonly given whole, as allauth counts its own limits."""
    try:
        parsed = ipaddress.ip_address(address)
    except ValueError:
        return address

    if parsed.version == IPV6:
        return str(ipaddress.IPv6Network(f"{parsed}/{IPV6_PREFIX}", strict=False).network_address)

    return address


def exceeded(request: HttpRequest, action: str, limit: int, *, user: User | None = None) -> bool:
    """Count this attempt, and say whether the caller has now had too many this hour of the clock
    (`_hour`): the account the request is known to come from (`user`), or the visitor at its address.

    Backed by the default local-memory cache, which is per process: with one worker that
    is the whole instance, and with more it becomes a per-worker limit rather than no
    limit. Counting reads and then writes, so two of a caller's requests on different
    threads, or in different processes, can both read the same count and slip a few past -
    acceptable for something whose job is to stop a flood, not to be exact.
    """
    caller = f"user:{user.pk}" if user is not None else _counted_as(client_ip(request))
    key = f"throttle:{action}:{_hour()}:{caller}"
    attempts = cache.get(key, 0) + 1
    cache.set(key, attempts, WINDOW_SECONDS)

    return attempts > limit


def refused_too_often(request: HttpRequest) -> bool:
    """Whether the address this came from has made REFUSED_CALLS requests this hour whose token did
    not work (`count_refused`). Counts nothing."""
    return caches["refused"].get(_refused_key(request), 0) >= REFUSED_CALLS


def count_refused(request: HttpRequest) -> None:
    """Count a request whose token does not work against the address it came from.

    In a cache of its own: anyone can have an entry made from each network they can send from, at two
    lookups apiece, and in the other cache enough of them would push out the limits on logging in."""
    key = _refused_key(request)
    if not caches["refused"].add(key, 1, WINDOW_SECONDS):
        # The cache can have dropped the count since, to make room.
        with contextlib.suppress(ValueError):
            caches["refused"].incr(key)


def _refused_key(request: HttpRequest) -> str:
    """The count for this address and this hour of the clock (`_hour`)."""
    return f"throttle:refused:{_hour()}:{_counted_as(client_ip(request))}"


def _hour() -> int:
    """The hour of the clock, which a count is for. Each hour starts from nothing, where a count kept
    going by every request would stay used up for as long as the caller kept asking, and fill up over
    days on an address many users share."""
    return int(time.time()) // WINDOW_SECONDS


def too_many_wrong_codes(user: AbstractBaseUser) -> bool:
    """Whether the account was given WRONG_CODES_PER_DAY wrong two-factor codes today."""
    return WrongCodes.objects.filter(user=user, day=_day(), count__gte=WRONG_CODES_PER_DAY).exists()


def count_wrong_code(user: AbstractBaseUser) -> WrongCodes:
    """Count a wrong two-factor code against the account, and delete every account's count of an
    earlier day. Gives the account's count, this one included."""
    today = _day()
    WrongCodes.objects.exclude(day=today).delete()
    WrongCodes.objects.get_or_create(user=user, defaults={"day": today})
    WrongCodes.objects.filter(user=user).update(count=F("count") + 1)

    return WrongCodes.objects.get(user=user)


def forgive_wrong_codes(user: AbstractBaseUser) -> None:
    """Start the account's count again, as its password was reset: whoever used it up had the old one.

    Once a day, as someone who reads the account's mail could otherwise reset the password for as
    many more codes as they like."""
    WrongCodes.objects.filter(user=user, forgiven=False).update(count=0, forgiven=True)


def _day() -> datetime.date:
    """The day in Poland by the real clock, which logins keep (wad/fakes/clock.py)."""
    return timezone.localdate(timezone=POLAND_TZ)
