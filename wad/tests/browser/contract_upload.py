"""The upload of a contract's PDF (wad/_contract_upload.html), on whichever form has it."""

from __future__ import annotations

from typing import TYPE_CHECKING

from playwright.sync_api import expect

from wad.contract_reading import Found
from wad.tests.invoice_pdfs import pdf

if TYPE_CHECKING:
    from playwright.sync_api import Page

    from wad.contract_reading import Contract
    from wad.tests.contract_pdfs import ReadsContracts

FILLED = "Filled in from the PDF. Check the details."


class Upload:
    """The upload on `page`, and the add-on that reads what is chosen there."""

    def __init__(self, page: Page, addon: ReadsContracts) -> None:
        self.page = page
        self.addon = addon
        self.notice = page.locator("#pdf-notice")

    def read(self, stated: Contract | None, sources: dict[str, str] | None = None, notes: tuple[str, ...] = ()) -> None:
        """Choose a PDF that says `stated`, and wait for the answer to be in the form."""
        self.addon.found = Found(stated, sources or {}, list(notes))
        self.choose_pdf()
        expect(self.notice).to_be_visible()
        expect(self.notice).not_to_have_text("Reading the PDF.")

    def choose_pdf(self) -> None:
        self.page.locator("#file").set_input_files(
            {"name": "contract.pdf", "mimeType": "application/pdf", "buffer": pdf()}
        )

    def clear(self) -> None:
        self.page.locator("#file").set_input_files([])
        expect(self.notice).to_be_hidden()
