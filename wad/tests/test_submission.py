"""The states a document filed with the Ministry goes through, for a JPK_EWP, a PIT-28, a VAT-UE and
a JPK_V7M alike.

`wad.submission` moves each through them, so every rule here runs for all four: on a `Filing`, a
`TaxReturn`, a `VatUeReturn` and a `VatReturn`, each test class saying how to make one of its kind
and naming the period it is for.
"""

from __future__ import annotations

import datetime
import hashlib
import itertools
from typing import TYPE_CHECKING, ClassVar

import pytest
from django.utils import timezone

from wad import jpk, jpk_v7m, pit28, submission, vatue
from wad.calendar_utils import POLAND_TZ
from wad.models import Filing, TaxReturn, VatReturn, VatUeReturn
from wad.tests.taxpayer import YEAR, TaxpayerTestCase

if TYPE_CHECKING:
    from wad.models import TaxDocument

MINUTE = datetime.timedelta(minutes=1)


class SubmissionTests(TaxpayerTestCase):
    """Each rule of the state machine, on a document of the kind the subclass makes."""

    __test__ = False

    model: ClassVar[type[TaxDocument]]
    namespace: ClassVar[str]
    root: ClassVar[str]

    # The period every document here is for, as the fields that hold it, and as a sentence names it.
    period: ClassVar[dict[str, int]] = {"year": YEAR}
    period_name: ClassVar[str] = str(YEAR)

    _produced = itertools.count()

    def _document(self, purpose: str = "1", **fields: object) -> TaxDocument:
        """A document of the period produced as `purpose`, its bytes saying no more than that."""
        xml = self._xml(purpose)
        produced_at = timezone.now() - datetime.timedelta(hours=next(self._produced))

        return self.model.objects.create(
            seller=self.seller,
            xml=xml,
            xml_sha256=hashlib.sha256(xml).hexdigest(),
            produced_at=produced_at,
            **self.period,
            **self._figures(purpose),
            **fields,
        )

    def _xml(self, purpose: str) -> bytes:
        return (
            f'<{self.root} xmlns="{self.namespace}"><Naglowek><CelZlozenia>{purpose}</CelZlozenia>'
            f"</Naglowek></{self.root}>"
        ).encode()

    def _figures(self, purpose: str) -> dict[str, object]:  # noqa: ARG002
        return {}

    @property
    def title(self) -> str:
        return f"{self.model.FORM} for {self.period_name}"

    def _reload(self, record: TaxDocument) -> TaxDocument:
        return self.model.objects.get(pk=record.pk)

    def test_a_claim_puts_the_document_in_flight(self) -> None:
        record = self._document()

        submission.claim_for_sending(record)

        stored = self._reload(record)
        assert stored.is_in_flight
        assert stored.sent_at == record.sent_at
        assert stored.reference_number == ""

    def test_a_document_in_flight_is_not_claimed_again(self) -> None:
        record = self._document()
        submission.claim_for_sending(record)

        with pytest.raises(submission.FilingStateError) as refused:
            submission.claim_for_sending(self._reload(record))

        assert str(refused.value) == f"{self.title} is with the Ministry."

    def test_a_first_filing_is_not_claimed_once_another_is_filed(self) -> None:
        self._document(state=self.model.State.FILED, filed_on=datetime.date(YEAR + 1, 4, 1))
        record = self._document()

        with pytest.raises(submission.FilingStateError) as refused:
            submission.claim_for_sending(record)

        assert str(refused.value) == (
            f"{self.title} is already filed. Delete this {self.model.NOUN} and produce it again as a correction."
        )
        assert self._reload(record).is_sendable

    def test_a_correction_of_nothing_filed_is_not_claimed(self) -> None:
        record = self._document(purpose="2")

        with pytest.raises(submission.FilingStateError) as refused:
            submission.claim_for_sending(record)

        assert str(refused.value) == (
            f"This {self.model.NOUN} is a correction, and nothing is filed for {self.period_name}. "
            "Delete it and produce it again."
        )

    def test_a_correction_is_claimed_once_the_year_is_filed(self) -> None:
        self._document(state=self.model.State.FILED, filed_on=datetime.date(YEAR + 1, 4, 1))
        record = self._document(purpose="2")

        submission.claim_for_sending(record)

        assert self._reload(record).is_in_flight

    def test_nothing_is_claimed_while_another_document_of_the_year_is_in_flight(self) -> None:
        first = self._document()
        submission.claim_for_sending(first)
        second = self._document()

        with pytest.raises(submission.FilingStateError) as refused:
            submission.claim_for_sending(second)

        assert (
            str(refused.value) == f"The Ministry is still processing another {self.model.NOUN} for {self.period_name}."
        )

    def test_a_claim_that_got_no_reference_lapses(self) -> None:
        record = self._document()
        submission.claim_for_sending(record)
        self.model.objects.filter(pk=record.pk).update(sent_at=timezone.now() - submission.CLAIM_LAPSES - MINUTE)

        submission.release_lapsed_claims(self.model, self.seller.pk, **self.period)

        stored = self._reload(record)
        assert stored.is_sendable
        assert stored.sent_at is None
        assert stored.error == submission.lapsed(self.model)

    def test_a_claim_with_a_reference_does_not_lapse(self) -> None:
        record = self._document()
        submission.claim_for_sending(record)
        assert submission.record_reference(record, reference_number="ref-1")
        self.model.objects.filter(pk=record.pk).update(sent_at=timezone.now() - submission.CLAIM_LAPSES - MINUTE)

        submission.release_lapsed_claims(self.model, self.seller.pk, **self.period)

        assert self._reload(record).is_in_flight

    def test_a_reference_is_recorded_only_onto_its_own_send(self) -> None:
        """A send whose claim lapsed and was claimed again records nothing onto the later send."""
        record = self._document()
        submission.claim_for_sending(record)
        earlier = self._reload(record)
        self.model.objects.filter(pk=record.pk).update(sent_at=timezone.now() - submission.CLAIM_LAPSES - MINUTE)
        submission.release_lapsed_claims(self.model, self.seller.pk, **self.period)
        submission.claim_for_sending(self._reload(record))

        assert not submission.record_reference(earlier, reference_number="late")

        assert self._reload(record).reference_number == ""

    def test_acceptance_files_it_on_the_day_it_was_sent(self) -> None:
        record = self._document()
        submission.claim_for_sending(record)

        submission.record_acceptance(record, upo="<Potwierdzenie/>")

        stored = self._reload(record)
        assert stored.is_filed
        assert stored.upo == "<Potwierdzenie/>"
        assert stored.filed_on == record.sent_at.astimezone(POLAND_TZ).date()  # ty: ignore[missing-union-attribute]

    def test_a_refusal_leaves_it_sendable_with_the_reason(self) -> None:
        record = self._document()
        submission.claim_for_sending(record)

        submission.record_rejection(record, error="414: Błąd w danych autoryzujących")

        stored = self._reload(record)
        assert stored.state == self.model.State.REJECTED
        assert stored.is_sendable
        assert stored.error == "414: Błąd w danych autoryzujących"

    def test_a_document_settled_meanwhile_is_not_settled_again(self) -> None:
        record = self._document()
        submission.claim_for_sending(record)
        earlier = self._reload(record)
        submission.record_rejection(record, error="refused")

        with pytest.raises(submission.FilingStateError) as refused:
            submission.record_acceptance(earlier, upo="<Potwierdzenie/>")

        assert str(refused.value) == f"{self.title} was rejected."

    def test_a_send_that_never_reached_the_gateway_is_put_back(self) -> None:
        record = self._document()
        submission.claim_for_sending(record)

        submission.release_claim(record, error="Connection lost while sending. Send it again.")

        stored = self._reload(record)
        assert stored.is_sendable
        assert stored.error == "Connection lost while sending. Send it again."

    def test_a_failure_after_the_reference_leaves_it_in_flight(self) -> None:
        record = self._document()
        submission.claim_for_sending(record)
        submission.record_reference(record, reference_number="ref-1")

        submission.record_unresolved_failure(record, error="No answer.")

        stored = self._reload(record)
        assert stored.is_in_flight
        assert stored.error == "No answer."


class FilingSubmissionTests(SubmissionTests):
    __test__ = True

    model = Filing
    namespace = jpk.NAMESPACE
    root = "JPK"

    def _figures(self, purpose: str) -> dict[str, object]:  # noqa: ARG002
        return {"revenue": 0, "entry_count": 0}


class TaxReturnSubmissionTests(SubmissionTests):
    __test__ = True

    model = TaxReturn
    namespace = pit28.FORMS[2026].namespace
    root = "Deklaracja"

    def test_a_return_recorded_by_hand_counts_as_filed(self) -> None:
        """A return filed in e-Urząd Skarbowy and recorded here is the year's first return, so one
        produced here is a correction from then on."""
        TaxReturn.objects.create(
            seller=self.seller, year=YEAR, state=TaxReturn.State.FILED, filed_on=datetime.date(YEAR + 1, 3, 1)
        )
        first = self._document()
        correction = self._document(purpose="2")

        with pytest.raises(submission.FilingStateError, match="is already filed"):
            submission.claim_for_sending(first)
        submission.claim_for_sending(correction)

        assert self._reload(correction).is_in_flight

    def test_a_return_recorded_by_hand_is_not_claimed(self) -> None:
        recorded = TaxReturn.objects.create(
            seller=self.seller, year=YEAR, state=TaxReturn.State.FILED, filed_on=datetime.date(YEAR + 1, 3, 1)
        )

        with pytest.raises(submission.FilingStateError) as refused:
            submission.claim_for_sending(recorded)

        assert str(refused.value) == f"PIT-28 for {YEAR} is already filed."
        assert not submission.is_correction(recorded)


class VatUeSubmissionTests(SubmissionTests):
    """The same rules for a month's VAT-UE, a correction being a VAT-UEK, which names the filed
    document it was produced against."""

    __test__ = True

    model = VatUeReturn
    root = "Deklaracja"
    period: ClassVar[dict[str, int]] = {"year": YEAR, "month": 11}
    period_name: ClassVar[str] = f"November {YEAR}"

    def _xml(self, purpose: str) -> bytes:
        return f'<{self.root} xmlns="{vatue.FORMS[purpose].namespace}"/>'.encode()

    def _figures(self, purpose: str) -> dict[str, object]:
        if purpose == vatue.Purpose.FIRST:
            return {}

        filed = VatUeReturn.objects.filter(seller=self.seller, state=VatUeReturn.State.FILED, **self.period)

        return {"based_on": filed.order_by(*VatUeReturn.LATEST_FILED).first()}

    def test_a_correction_is_not_claimed_once_another_is_filed_since_it_was_made(self) -> None:
        """Its "Było" is the document it was produced against, which no longer stands."""
        self._document(state=VatUeReturn.State.FILED, filed_on=datetime.date(YEAR, 12, 10))
        correction = self._document(purpose=vatue.Purpose.CORRECTION)
        VatUeReturn.objects.create(
            seller=self.seller, state=VatUeReturn.State.FILED, filed_on=datetime.date(YEAR, 12, 12), **self.period
        )

        with pytest.raises(submission.FilingStateError) as refused:
            submission.claim_for_sending(correction)

        assert str(refused.value) == (
            f"Another VAT-UE for November {YEAR} was filed after this correction was produced. "
            "Delete the correction and produce it again."
        )
        assert self._reload(correction).is_sendable

    def test_another_month_does_not_hold_this_one(self) -> None:
        other = VatUeReturn.objects.create(
            seller=self.seller, year=YEAR, month=10, xml=self._xml(vatue.Purpose.FIRST), produced_at=timezone.now()
        )
        submission.claim_for_sending(other)
        record = self._document()

        submission.claim_for_sending(record)

        assert self._reload(record).is_in_flight

    def test_a_claim_that_lapsed_may_have_reached_the_ministry(self) -> None:
        record = self._document()
        submission.claim_for_sending(record)
        VatUeReturn.objects.filter(pk=record.pk).update(sent_at=timezone.now() - submission.CLAIM_LAPSES - MINUTE)

        submission.release_lapsed_claims(VatUeReturn, self.seller.pk, **self.period)

        assert VatUeReturn.objects.get(pk=record.pk).may_have_arrived


class VatReturnSubmissionTests(SubmissionTests):
    """The same rules for a month's JPK_V7M, here the one the registration took effect in, which
    carries no VAT in. What the VAT carried from month to month adds is in test_vat.py."""

    __test__ = True

    model = VatReturn
    namespace = jpk_v7m.NAMESPACE
    root = "JPK"
    period: ClassVar[dict[str, int]] = {"year": YEAR + 1, "month": 11}
    period_name: ClassVar[str] = f"November {YEAR + 1}"

    def setUp(self) -> None:
        super().setUp()

        self.seller.vat_registered_from = datetime.date(YEAR + 1, 11, 1)
        self.seller.save()

    def _figures(self, purpose: str) -> dict[str, object]:
        figures: dict[str, object] = {"to_pay": 0, "carried_over": 0, "carried_in": 0}
        if purpose == jpk_v7m.Purpose.CORRECTION:
            figures["based_on"] = VatReturn.latest_filed(self.seller, **self.period).first()

        return figures
