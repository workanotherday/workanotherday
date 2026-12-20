"""Writes out the XML a PDF invoice carries (Factur-X, ZUGFeRD or XRechnung), as a process of its own
that `wad.factur_x` starts: the PDF comes on stdin, and the XML goes to stdout, or nothing where
there is none.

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


def main() -> None:
    resource.setrlimit(resource.RLIMIT_AS, (MEMORY, MEMORY))
    resource.setrlimit(resource.RLIMIT_CPU, (CPU_SECONDS, CPU_SECONDS))
    # A crash leaves no image of the memory, which holds the invoice.
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))

    reader = pypdf.PdfReader(io.BytesIO(sys.stdin.buffer.read()))
    for attached in reader.attachment_list:
        if NAMES.isdisjoint(str(name).lower() for name in (attached.name, attached.alternative_name)):
            continue

        content = attached.content
        if len(content) <= LARGEST:
            sys.stdout.buffer.write(content)

        return


if __name__ == "__main__":
    main()
