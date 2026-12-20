from __future__ import annotations

from wad import schema

# The copy of what the Ministry of Finance publishes as FA(3). It imports three documents,
# whose copies are kept beside it.
SCHEMA = "schemat.xsd"

WHAT = "FA(3)"


def validate(xml: bytes) -> None:
    """Check invoice XML against the FA(3) schema the Ministry of Finance publishes.

    KSeF rejects a malformed invoice with little explanation, and a rejected invoice is
    not an issued one, so it is worth finding the problem here instead.

    Raises SchemaValidationError describing every violation found.
    """
    schema.validate(xml, name=SCHEMA, what=WHAT)
