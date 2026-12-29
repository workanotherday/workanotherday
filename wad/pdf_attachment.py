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
from pypdf.generic import ArrayObject, DictionaryObject, IndirectObject, StreamObject

# The names the standards give the XML, compared in small letters.
NAMES = {"factur-x.xml", "zugferd-invoice.xml", "xrechnung.xml"}

# Reading an ordinary invoice takes about 80 MB of address space, Python's own included, also one of 120
# pages or of 5 MB, and a tenth of a second, or half of one for 5 MB.
MEMORY = 160 * 1024 * 1024
CPU_SECONDS = 5

# Hundreds of lines' worth: an invoice of five lines takes some 13 KB.
LARGEST = 1024 * 1024

# The keys of the entry (/EF) by which anything that refers to a file names its content.
CONTENTS = {"/F", "/UF", "/DOS", "/Mac", "/Unix"}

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
    """Whether a PDF whose list of attachments is empty holds a file all the same: one that something else
    refers to, such as the document, a page or a comment, or nothing does. Raises where the list is empty
    because it is malformed, and where any object can't be read, used or not, as it may be a file."""
    numbers = [(number, generation) for generation, entries in reader.xref.items() for number in entries]
    numbers += [(number, 0) for number in reader.xref_objStm]
    for number, generation in numbers:
        parts = [reader.get_object(IndirectObject(number, generation, reader))]
        while parts:
            part = parts.pop()
            if isinstance(part, DictionaryObject):
                # Looked up by [], as get() gives a reference as it is.
                if ("/Type" in part and part["/Type"] == "/EmbeddedFile") or _names_content(part):
                    return True
                parts.extend(part.values())
            elif isinstance(part, ArrayObject):
                parts.extend(part)

    # Read again, as pypdf otherwise skips what is malformed.
    reader.strict = True

    return any(True for _ in reader.attachment_list)


def _names_content(part: DictionaryObject) -> bool:
    """Whether a dictionary is what refers to a file, its content there or not. Another may have the same
    key for a font, which has none of a file's."""
    if "/EF" not in part:
        return False

    named = part["/EF"]
    a_font = isinstance(named, DictionaryObject) and not isinstance(named, StreamObject) and CONTENTS.isdisjoint(named)

    return not a_font


if __name__ == "__main__":
    main()
