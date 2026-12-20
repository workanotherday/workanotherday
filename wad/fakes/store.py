"""Where the fakes keep what they received and what they answer next: a SQLite file of its own.

A file rather than memory, so a restarted worker still knows the documents it accepted, and a
process other than the worker, such as the seed, sees the same documents it does. Of its own
rather than tables in the application's database, so the fakes need no migrations and nothing
the application reads can see them.

The worker's threads share it. Every operation is one connection and one transaction that takes
the write lock up front, so two threads queue rather than interleave, and it is committed before
the fake answers: a fake that answered first could be stopped between the two and forget a
document the application was told it had.
"""

from __future__ import annotations

import contextlib
import sqlite3
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Generator, Sequence
    from pathlib import Path

# How long a thread waits for another's transaction before giving up, in seconds; the
# application's own database waits as long.
TIMEOUT = 20


@contextlib.contextmanager
def transaction(path: Path, schema: Sequence[str]) -> Generator[sqlite3.Connection]:
    """One transaction on the fakes' database, committed when the block ends and rolled back if it raises.

    The schema is a fake's own tables, created if they are missing, so each fake brings its own
    and a new file needs nothing run first.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path, timeout=TIMEOUT, isolation_level=None)
    connection.row_factory = sqlite3.Row

    try:
        connection.execute("BEGIN IMMEDIATE")

        try:
            for statement in schema:
                connection.execute(statement)

            yield connection
        except BaseException:
            connection.execute("ROLLBACK")
            raise

        connection.execute("COMMIT")
    finally:
        connection.close()
