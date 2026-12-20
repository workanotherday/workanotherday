"""Files from anyone are read one at a time, as the memory the threads took at once would add up.

A request waits for its turn no longer than TURN seconds: it holds one of the few threads that answer
everyone, and the worst file takes longer than that to read.
"""

from __future__ import annotations

import concurrent.futures
import contextlib
import threading
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

TURN = 2

# Whose turn it is to have a document, XML or an XLSX, parsed. An ordinary one takes a fraction of a
# second.
DOCUMENT = threading.Lock()


class BusyError(Exception):
    """Raised where its turn doesn't come, saying so to the user."""

    def __init__(self) -> None:
        super().__init__("The site is busy. Try again in a minute.")


@contextlib.contextmanager
def turn(lock: threading.Lock, wait: float | None = None) -> Generator[None]:
    """Hold `lock`, or raise BusyError where others hold it for longer than `wait` seconds, TURN unless
    told otherwise."""
    if not lock.acquire(timeout=TURN if wait is None else wait):
        raise BusyError

    try:
        yield
    finally:
        lock.release()


def read[*Given, Read](reader: Callable[[*Given], Read], *args: *Given, wait: float | None = None) -> Read:
    """What `reader` makes of a document, read in its turn, in a thread that ends with it.

    libxml2 keeps every name a thread's documents use for as long as the thread lives, so the threads
    that answer requests would come to hold every name ever uploaded. `reader` must not use the
    database: the thread would open a connection of its own, which nothing closes.

    Raises BusyError where its turn doesn't come, within `wait` seconds where given (`turn`).
    """
    with turn(DOCUMENT, wait), concurrent.futures.ThreadPoolExecutor(max_workers=1) as own:
        return own.submit(reader, *args).result()
