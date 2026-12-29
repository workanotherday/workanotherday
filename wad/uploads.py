"""How much of a file uploaded is taken: a JPK_EWP or a KEDU file from the tool kept before the first
month in Work Another Day (`wad.entries.upload`, `wad.dra_import`), or the PDF of a purchase or a
contract.

Django reads a multipart body, and stores its files, before any view can look at them, and the
CSRF check reads it before the login does, so a limit in the view comes after the storage it is
meant to spare. This handler runs ahead of Django's own: it passes on the one file the upload
takes, under the field named `FIELD`, until it passes `LARGEST`, then skips the rest of it and
marks the request (`TOO_LARGE`), so no more than that is ever stored for a request and the view
can say why the file is missing. Any other file is stored as nothing and marks the request too
(`MORE_THAN_ONE`): skipping it would close the file already taken.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from django.core.files.uploadhandler import FileUploadHandler, SkipFile

if TYPE_CHECKING:
    from django.http import HttpRequest

# An invoice's PDF is seldom more than a megabyte. A contract's is held to the same size.
LARGEST = 5 * 1024 * 1024

# How much of a file of records is taken: a JPK_EWP, a KEDU or an XLSX. A year of 5,000 documents, each
# with every column filled in, comes to 2 MB as a JPK_EWP, and the other two are a few dozen kB.
# Parsed, XML can take 100 times its size, so one is read at a time (`wad.turns`).
LARGEST_RECORDS = 2 * 1024 * 1024

# The request's attribute marking a file skipped for its size.
TOO_LARGE = "upload_too_large"

# The request's attribute marking a file beside the one taken.
MORE_THAN_ONE = "upload_more_than_one"

# The field the one file taken comes in.
FIELD = "file"


class LimitedUploadHandler(FileUploadHandler):
    """Passes the request's one file on to the next handler until it passes `LARGEST`, and skips it
    then. Made afresh for each request, so what it counts is the request's."""

    received = 0
    taken = False
    extra = False

    def new_file(self, field_name: str, *args: object, **kwargs: object) -> None:
        super().new_file(field_name, *args, **kwargs)  # ty: ignore[invalid-argument-type]
        self.extra = field_name != FIELD or self.taken
        if self.extra:
            setattr(self.request, MORE_THAN_ONE, True)
        self.taken = True

    def receive_data_chunk(self, raw_data: bytes, start: int) -> bytes | None:  # noqa: ARG002
        # Passing nothing on: the handlers after this one store nothing of it.
        if self.extra:
            return None

        self.received += len(raw_data)
        if self.received > LARGEST:
            setattr(self.request, TOO_LARGE, True)
            raise SkipFile

        return raw_data

    def file_complete(self, file_size: int) -> None:  # noqa: ARG002
        return None


def refusal(request: HttpRequest, largest: int = LARGEST) -> str:
    """Why the request's file is not taken: it passes `largest`, skipped where it passed `LARGEST`, or
    came with another beside it, stored as nothing. Empty where neither holds."""
    chosen = request.FILES.get(FIELD)
    if getattr(request, TOO_LARGE, False) or (chosen is not None and (chosen.size or 0) > largest):
        return f"Choose a file under {largest // (1024 * 1024)} MB."

    if getattr(request, MORE_THAN_ONE, False):
        return "Choose one file."

    return ""
