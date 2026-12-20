import httpx
from django.core.management.base import BaseCommand, CommandError

from wad import schema

# A publisher that drops the connection is waited on this long per document, and the
# Ministry's hosts drop every connection from outside Poland.
TIMEOUT = 10


class Command(BaseCommand):
    help = (
        "Compare every stored schema document, imports included, with what its publisher serves "
        "now, and fail on any that differs or could not be fetched. The Ministry of Finance serves "
        "its schemas to Polish addresses alone, so run this from one."
    )

    def handle(self, *args: str, **options: str | None) -> None:  # noqa: ARG002
        differing = []
        unfetched = []

        with httpx.Client(timeout=TIMEOUT, follow_redirects=True) as client:
            for name, url in schema.PUBLISHED.items():
                try:
                    response = client.get(_secure(url))
                    response.raise_for_status()
                except httpx.HTTPError as error:
                    unfetched.append(name)
                    self.stdout.write(f"Not fetched  {name}: {type(error).__name__}: {error}")
                    continue

                if response.content == (schema.STORED / name).read_bytes():
                    self.stdout.write(f"Same         {name}")
                else:
                    differing.append(name)
                    self.stdout.write(f"Differs      {name}, from {url}")

        if differing or unfetched:
            message = (
                f"Of {len(schema.PUBLISHED)} stored schema documents, {len(differing)} differ from what is "
                f"published and {len(unfetched)} could not be fetched."
            )
            raise CommandError(message)

        self.stdout.write(f"All {len(schema.PUBLISHED)} stored schema documents match the published ones.")


def _secure(url: str) -> str:
    """The publisher's own address for a document a schema names over plain HTTP.

    Imports are written into these schemas as http:// URLs. Fetched as written, the document
    a copy is compared with would arrive over a channel anything on the path can rewrite.
    """
    return "https://" + url.removeprefix("http://") if url.startswith("http://") else url
