"""One document from anyone is parsed at a time (`wad.turns`), whichever upload or import it came by."""

import threading
from unittest import mock

import pytest
from django.test import SimpleTestCase
from lxml import etree

from wad import dra_import, entries, factur_x, ppe_import, turns
from wad.fakes import ppe
from wad.ksef import reading
from wad.models import Seller


class TurnTests(SimpleTestCase):
    def test_each_document_is_parsed_in_its_turn(self) -> None:
        """In a thread that ends with it, so what libxml2 keeps for the thread goes too. Also a refused
        one gives its turn back."""
        parse = etree.fromstring
        held = []
        threads = []

        def parsing(*args: object) -> etree._Element:
            held.append(turns.DOCUMENT.locked())
            threads.append(threading.current_thread())
            return parse(*args)  # ty: ignore[no-matching-overload]

        xml = b"<other/>"
        with (
            mock.patch.object(etree, "fromstring", parsing),
            mock.patch.object(factur_x, "_attached", return_value=xml),
        ):
            with pytest.raises(entries.UploadError):
                entries.upload(Seller(), xml)
            with pytest.raises(dra_import.ImportRefusedError):
                dra_import.import_dras(Seller(), xml)
            with pytest.raises(ppe_import.ImportRefusedError):
                ppe_import.read(ppe.archive({"xl/worksheets/sheet1.xml": "<other/>"}))
            assert factur_x.read(b"") is None
            assert list(reading._read_all(reading.read, [("1", xml)])) == ["1"]

        assert held == [True] * 5
        assert not turns.DOCUMENT.locked()
        assert not any(thread.is_alive() for thread in threads)

    def test_a_document_whose_turn_does_not_come_is_refused(self) -> None:
        """Rather than waited for: the request holds one of the threads that answer everyone."""
        busy = "The site is busy. Try again in a minute."
        with mock.patch.object(turns, "TURN", 0), mock.patch.object(reading, "WAIT", 0), turns.DOCUMENT:
            with self.assertRaisesMessage(entries.UploadError, busy):
                entries.upload(Seller(), b"<other/>")
            with self.assertRaisesMessage(dra_import.ImportRefusedError, busy):
                dra_import.import_dras(Seller(), b"<other/>")
            with self.assertRaisesMessage(ppe_import.ImportRefusedError, busy):
                ppe_import.read(b"")
            with self.assertRaisesMessage(reading.UnavailableError, busy), reading._read_errors(Seller()):
                reading._read_all(reading.read, [("1", b"<other/>")])

    def test_an_export_s_invoices_are_read_in_one_turn_waited_for_longer(self) -> None:
        """KSeF took a while to prepare the export, and would have to again."""
        with mock.patch.object(turns, "DOCUMENT") as document:
            reading._read_all(reading.read, [("1", b"<other/>"), ("2", b"<other/>")])

        document.acquire.assert_called_once_with(timeout=reading.WAIT)
