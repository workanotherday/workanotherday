"""Writes out the XML a PDF invoice carries (Factur-X, ZUGFeRD or XRechnung), as a process of its own
that `wad.factur_x` starts: the PDF comes on stdin, and the XML goes to stdout, or nothing where
there is none. One that holds no file at all is told apart by the exit code (NO_FILES).

The PDF is anyone's, and what it takes to read is not bounded by its size, so this process takes limits
on its memory and time before it reads any of it, and fails alone where one is passed.
"""

import io
import resource
import sys

import pypdf

# The names the standards give the XML, compared in small letters.
NAMES = {"factur-x.xml", "zugferd-invoice.xml", "xrechnung.xml"}

# Reading an ordinary invoice takes about 80 MB of address space, Python's own included, also one of 120
# pages or of 5 MB, and a tenth of a second, or half of one for 5 MB.
MEMORY = 160 * 1024 * 1024
CPU_SECONDS = 5

# Hundreds of lines' worth: an invoice of five lines takes some 13 KB.
LARGEST = 1024 * 1024

# The exit code for a PDF that was read and holds no file: not one that Python ends with itself.
NO_FILES = 3


def main() -> None:
    resource.setrlimit(resource.RLIMIT_AS, (MEMORY, MEMORY))
    resource.setrlimit(resource.RLIMIT_CPU, (CPU_SECONDS, CPU_SECONDS))
    # A crash leaves no image of the memory, which holds the invoice.
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))

    reader = pypdf.PdfReader(io.BytesIO(sys.stdin.buffer.read()))
    attached = None
    for attached in reader.attachment_list:
        if NAMES.isdisjoint(str(name).lower() for name in (attached.name, attached.alternative_name)):
            continue

        content = attached.content
        if len(content) <= LARGEST:
            sys.stdout.buffer.write(content)

        return

    if attached is None and not _holds_files(reader):
        sys.exit(NO_FILES)


def _holds_files(reader: pypdf.PdfReader) -> bool:
    """Whether a PDF whose list of attachments is empty holds a file all the same: one that only the
    document, a page or a comment refers to. Raises where the list is empty because it is malformed."""
    if reader.root_object.get("/AF"):
        return True
    for page in reader.pages:
        if page.get("/AF"):
            return True
        for annotation in page.get("/Annots") or ():
            if annotation.get_object().get("/Subtype") == "/FileAttachment":
                return True

    # Read again, as pypdf otherwise skips what is malformed.
    reader.strict = True

    return any(True for _ in reader.attachment_list)


if __name__ == "__main__":
    main()
