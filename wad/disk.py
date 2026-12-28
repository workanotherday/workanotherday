"""How much room is left for the database. A full disk stops every account's writes, so what can take
up much of it, a purchase's PDF, is refused while little is left (`wad.purchases`), and the daily run
reports it before that (`wad.daily_run`).
"""

from __future__ import annotations

import shutil
from pathlib import Path

from django.conf import settings
from django.db import connection

# The room, in bytes, kept free of PDFs for everything else: years of invoices and entries, at some
# kilobytes each.
RESERVED = 200 * 1024 * 1024

# The room below which the daily run reports it: more than RESERVED, so there is time to act before a
# PDF is refused.
LOW = 300 * 1024 * 1024


def free() -> int:
    """The bytes free on the database's disk, which is all SQLite's log can grow into."""
    return shutil.disk_usage(Path(settings.DATABASES["default"]["NAME"]).parent).free


def room() -> int:
    """The bytes the database can still take: those free on its disk, and its own pages that hold
    nothing. What is deleted leaves such pages, which SQLite fills again and never gives back."""
    with connection.cursor() as cursor:
        [pages] = cursor.execute("PRAGMA freelist_count").fetchone()
        [size] = cursor.execute("PRAGMA page_size").fetchone()

    return free() + pages * size
