"""Fakes of the services the application submits to, so an instance can submit to nobody.

Each stands in at the seam its service is reached through: KSeF at the client
`wad.ksef.sending.open_client` opens (`ksef.py`), the JPK gateway as the transport of the `httpx`
client `wad.jpk_gateway.sending` opens (`gateway.py`), and e-Deklaracje as the transport of the one
`wad.edeklaracje.sending` opens (`edeklaracje.py`). An instance runs against them with
`WAD_FAKE_SUBMISSIONS=1`, and the tests install the same fakes with `mock.patch`, so each
service has one fake.

They answer as the real services do unless told otherwise, and /fake/ (`views.py`) shows what
they received and sets what they answer next. What they hold is kept in a database of their
own (`store.py`).

Beside them, with the same switch: the business clock (`clock.py`), which moves the day the
instance runs on forward, and a fake NBP (`nbp.py`) for the days the clock has reached and the
real NBP has not published for. And a fake VIES (`vies.py`), which a buyer's VAT number is checked
in, so an instance sends no buyer's number to the European Commission; the tests check against it
too, through their stand-in (`wad/tests/http.py`).

And one that is not a submission, with the same switch, whatever key is set: a fake CEIDG
(`ceidg.py`), which the seller form's and the setup wizard's Find my business ask, so the demo
sends no visitor's NIP out under its key and an instance with no key can still find a business.

And the documents a user brings from elsewhere, as their sources write them: invoices another tool
issued and sent to KSeF (`fa3.py`), DRAs exported from ePłatnik (`eplatnik.py`) and the tax
account exported from e-Urząd Skarbowy (`ppe.py`). The tests build theirs with these.

And the businesses the seeded joining accounts ran elsewhere before they join (`elsewhere.py`):
each account's history, kept beside the fakes' state, shown on /fake/ as of the business clock's
today with those documents to download, its invoices sent into the fake KSeF, and its NIP found
by the fake CEIDG.
"""
