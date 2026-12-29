from django.urls import path, register_converter
from django.urls.converters import IntConverter

from . import design, views
from .calendar_utils import FIRST_YEAR, LAST_YEAR
from .fakes import views as fakes


class YearConverter(IntConverter):
    """A year the pages work on; an address naming any other is not found."""

    def to_python(self, value: str) -> int:
        year = super().to_python(value)
        if not FIRST_YEAR <= year <= LAST_YEAR:
            raise ValueError(value)

        return year


register_converter(YearConverter, "year")

urlpatterns = [
    path("", views.index, name="index"),
    path("setup/", views.setup, name="setup"),
    path("setup/reliefs/", views.setup_reliefs, name="setup_reliefs"),
    path("health/", views.health, name="health"),
    path("guide/", views.guide_view, name="guide"),
    path("guide/<slug:name>/", views.guide_view, name="guide_chapter"),
    path("glossary/", views.glossary_view, name="glossary"),
    path("export-format/", views.export_format_view, name="export_format"),
    path("robots.txt", views.robots_txt, name="robots_txt"),
    path("sitemap.xml", views.sitemap_xml, name="sitemap_xml"),
    # Every component in every state, served only in development (docs/design.md).
    path("design/", design.design, name="design"),
    # What the fakes received and answer next, served only with them on and not on the demo (wad/fakes/).
    path("fake/", fakes.fakes, name="fakes"),
    path("fake/clock/advance/", fakes.clock_advance, name="fake_clock_advance"),
    path("fake/ceidg/next/", fakes.ceidg_next, name="fake_ceidg_next"),
    path("fake/elsewhere/register.xml", fakes.elsewhere_register, name="fake_elsewhere_register"),
    path("fake/elsewhere/dras.xml", fakes.elsewhere_dras, name="fake_elsewhere_dras"),
    path("fake/elsewhere/payments.xlsx", fakes.elsewhere_payments, name="fake_elsewhere_payments"),
    path("fake/ksef/next/", fakes.ksef_next, name="fake_ksef_next"),
    path("fake/ksef/invoices/<str:reference>/settle/", fakes.ksef_settle, name="fake_ksef_settle"),
    path("fake/ksef/invoices/<str:reference>.xml", fakes.ksef_xml, name="fake_ksef_xml"),
    path("fake/gateway/next/", fakes.gateway_next, name="fake_gateway_next"),
    path("fake/gateway/documents/<str:reference>/settle/", fakes.gateway_settle, name="fake_gateway_settle"),
    path("fake/gateway/documents/<str:reference>.xml", fakes.gateway_xml, name="fake_gateway_xml"),
    path("fake/edeklaracje/next/", fakes.edeklaracje_next, name="fake_edeklaracje_next"),
    path(
        "fake/edeklaracje/returns/<str:reference>/settle/",
        fakes.edeklaracje_settle,
        name="fake_edeklaracje_settle",
    ),
    path("fake/edeklaracje/returns/<str:reference>.xml", fakes.edeklaracje_xml, name="fake_edeklaracje_xml"),
    path("sellers/", views.seller_list, name="seller_list"),
    path("sellers/new/", views.seller_create, name="seller_create"),
    path("sellers/quick-add/", views.seller_quick_add, name="seller_quick_add"),
    path("sellers/lookup/", views.seller_lookup, name="seller_lookup"),
    path("address/place/", views.address_place, name="address_place"),
    path("address/<str:field>/", views.address_options, name="address_options"),
    path("sellers/<uuid:pk>/", views.seller_edit, name="seller_edit"),
    path("sellers/<uuid:pk>/delete/", views.seller_delete, name="seller_delete"),
    # A tax year is one page of tabs: its Overview, the register behind it, the PIT-28 produced
    # from the Overview's figures, the JPK_EWP produced from that register, and, for a seller
    # supplying services to EU businesses, the months' VAT-UE returns.
    path("taxes/", views.taxes, name="taxes"),
    path("sellers/<uuid:pk>/taxes/<year:year>/", views.obligations_view, name="obligations"),
    path("sellers/<uuid:pk>/taxes/<year:year>/register/", views.ewidencja_view, name="ewidencja"),
    # The register's entries kept elsewhere before the first month in Work Another Day.
    path("sellers/<uuid:pk>/taxes/entries/new/", views.register_entry_create, name="register_entry_create"),
    path("sellers/<uuid:pk>/taxes/entries/upload/", views.register_entries_upload, name="register_entries_upload"),
    path("sellers/<uuid:pk>/taxes/entries/import/", views.register_entries_import, name="register_entries_import"),
    # The DRAs of the months before the first month, from a KEDU file exported from ePłatnik.
    path("sellers/<uuid:pk>/taxes/declarations/import/", views.declarations_import, name="declarations_import"),
    path("register-entries/<uuid:pk>/", views.register_entry_edit, name="register_entry_edit"),
    path("register-entries/<uuid:pk>/delete/", views.register_entry_delete, name="register_entry_delete"),
    path("register-entries/<uuid:pk>/payment/", views.register_entry_payment, name="register_entry_payment"),
    path("sellers/<uuid:pk>/taxes/<year:year>/purchases/", views.purchase_list, name="purchase_list"),
    path("sellers/<uuid:pk>/taxes/<year:year>/purchases/import/", views.purchases_import, name="purchases_import"),
    path("sellers/<uuid:pk>/taxes/<year:year>/purchases/answer/", views.purchases_answer, name="purchases_answer"),
    path("sellers/<uuid:pk>/taxes/purchases/new/", views.purchase_create, name="purchase_create"),
    path("sellers/<uuid:pk>/taxes/purchases/read/", views.purchase_read, name="purchase_read"),
    path("purchases/<uuid:pk>/", views.purchase_edit, name="purchase_edit"),
    path("purchases/<uuid:pk>/delete/", views.purchase_delete, name="purchase_delete"),
    path("purchases/<uuid:pk>/pdf/", views.purchase_pdf, name="purchase_pdf"),
    path("sellers/<uuid:pk>/taxes/<year:year>/pit-28/", views.tax_return_list, name="tax_return_list"),
    path(
        "sellers/<uuid:pk>/taxes/<year:year>/pit-28/produce/",
        views.tax_return_create,
        name="tax_return_create",
    ),
    path(
        "sellers/<uuid:pk>/taxes/<year:year>/pit-28/record/",
        views.tax_return_record,
        name="tax_return_record",
    ),
    # What the year's filed PIT-28 leaves to pay, recorded as paid against the year.
    path(
        "sellers/<uuid:pk>/taxes/<year:year>/pit-28/payment/",
        views.return_payment_record,
        name="return_payment_record",
    ),
    path(
        "sellers/<uuid:pk>/taxes/<year:year>/pit-28/payment/remove/",
        views.return_payment_remove,
        name="return_payment_remove",
    ),
    path("returns/<uuid:pk>/download/", views.tax_return_download, name="tax_return_download"),
    path("returns/<uuid:pk>/delete/", views.tax_return_delete, name="tax_return_delete"),
    path("returns/<uuid:pk>/send/", views.tax_return_send, name="tax_return_send"),
    path("returns/<uuid:pk>/status/", views.tax_return_status, name="tax_return_status"),
    path("sellers/<uuid:pk>/taxes/<year:year>/jpk/", views.filing_list, name="filing_list"),
    path("sellers/<uuid:pk>/taxes/<year:year>/jpk/produce/", views.filing_create, name="filing_create"),
    path("filings/<uuid:pk>/download/", views.filing_download, name="filing_download"),
    path("filings/<uuid:pk>/send/", views.filing_send, name="filing_send"),
    path("filings/<uuid:pk>/status/", views.filing_status, name="filing_status"),
    path("filings/<uuid:pk>/record/", views.filing_record, name="filing_record"),
    path("filings/<uuid:pk>/delete/", views.filing_delete, name="filing_delete"),
    # The year's VAT-UE returns, a month to a page: each month with services to EU businesses owes
    # its own, and a correction is a VAT-UEK of that month.
    path("sellers/<uuid:pk>/taxes/<year:year>/vat-ue/", views.vat_ue_list, name="vat_ue_list"),
    path(
        "sellers/<uuid:pk>/taxes/<year:year>/vat-ue/<int:month>/",
        views.vat_ue_month,
        name="vat_ue_month",
    ),
    path(
        "sellers/<uuid:pk>/taxes/<year:year>/vat-ue/<int:month>/produce/",
        views.vat_ue_create,
        name="vat_ue_create",
    ),
    path(
        "sellers/<uuid:pk>/taxes/<year:year>/vat-ue/<int:month>/record/",
        views.vat_ue_record,
        name="vat_ue_record",
    ),
    path("vat-ue/<uuid:pk>/download/", views.vat_ue_download, name="vat_ue_download"),
    path("vat-ue/<uuid:pk>/delete/", views.vat_ue_delete, name="vat_ue_delete"),
    path("vat-ue/<uuid:pk>/send/", views.vat_ue_send, name="vat_ue_send"),
    path("vat-ue/<uuid:pk>/status/", views.vat_ue_status, name="vat_ue_status"),
    # The JPK_V7M of an active VAT payer, a month to a page.
    path("sellers/<uuid:pk>/taxes/<year:year>/vat/", views.vat_list, name="vat_list"),
    path("sellers/<uuid:pk>/taxes/<year:year>/vat/<int:month>/", views.vat_month, name="vat_month"),
    path("sellers/<uuid:pk>/taxes/<year:year>/vat/<int:month>/produce/", views.vat_create, name="vat_create"),
    path("sellers/<uuid:pk>/taxes/<year:year>/vat/<int:month>/carry/", views.vat_carry, name="vat_carry"),
    path("sellers/<uuid:pk>/taxes/<year:year>/vat/<int:month>/record/", views.vat_record, name="vat_record"),
    path(
        "sellers/<uuid:pk>/taxes/<year:year>/vat/<int:month>/payment/",
        views.vat_payment_record,
        name="vat_payment_record",
    ),
    path(
        "sellers/<uuid:pk>/taxes/<year:year>/vat/<int:month>/payment/remove/",
        views.vat_payment_remove,
        name="vat_payment_remove",
    ),
    path("vat-returns/<uuid:pk>/download/", views.vat_return_download, name="vat_return_download"),
    path("vat-returns/<uuid:pk>/delete/", views.vat_return_delete, name="vat_return_delete"),
    path("vat-returns/<uuid:pk>/send/", views.vat_return_send, name="vat_return_send"),
    path("vat-returns/<uuid:pk>/status/", views.vat_return_status, name="vat_return_status"),
    # The announced figures every taxpayer on the instance is worked out from. National data
    # rather than anybody's: every account with Taxes reads them, and whoever runs the instance enters them.
    path("bases/", views.bases, name="bases"),
    path("bases/<year:year>/", views.contribution_bases, name="contribution_bases"),
    path("bases/<year:year>/health/", views.health_bases_record, name="health_bases_record"),
    path("bases/<year:year>/health/remove/", views.health_bases_remove, name="health_bases_remove"),
    path("bases/<year:year>/social/", views.social_bases_record, name="social_bases_record"),
    path("bases/<year:year>/social/remove/", views.social_bases_remove, name="social_bases_remove"),
    # A month is the unit a taxpayer settles and has a page of its own. Its two transfers go to
    # two payees, ryczalt and skladki, and each is recorded and taken off again on its own.
    path(
        "sellers/<uuid:pk>/taxes/<year:year>/months/<int:month>/",
        views.month_view,
        name="month",
    ),
    path(
        "sellers/<uuid:pk>/taxes/<year:year>/months/<int:month>/payments/<str:kind>/",
        views.payments_record,
        name="payments_record",
    ),
    path(
        "sellers/<uuid:pk>/taxes/<year:year>/months/<int:month>/payments/<str:kind>/remove/",
        views.payments_remove,
        name="payments_remove",
    ),
    # The month's DRA, recorded as filed: it is sent in eZUS, so all that is kept is that it went.
    path(
        "sellers/<uuid:pk>/taxes/<year:year>/months/<int:month>/declaration/",
        views.declaration_record,
        name="declaration_record",
    ),
    # The health contribution the DRA of a month handled elsewhere declared, which the settlement
    # takes off.
    path(
        "sellers/<uuid:pk>/taxes/<year:year>/months/<int:month>/declaration/health/",
        views.declaration_health,
        name="declaration_health",
    ),
    path(
        "sellers/<uuid:pk>/taxes/<year:year>/months/<int:month>/declaration/remove/",
        views.declaration_remove,
        name="declaration_remove",
    ),
    path(
        "sellers/<uuid:pk>/taxes/<year:year>/months/<int:month>/declaration/file/",
        views.declaration_file,
        name="declaration_file",
    ),
    # Wakacje składkowe, recorded against the month claimed: one a year, and never a month
    # under ulga na start.
    path(
        "sellers/<uuid:pk>/taxes/<year:year>/months/<int:month>/holiday/",
        views.contribution_holiday_record,
        name="contribution_holiday_record",
    ),
    path(
        "sellers/<uuid:pk>/taxes/<year:year>/months/<int:month>/holiday/remove/",
        views.contribution_holiday_remove,
        name="contribution_holiday_remove",
    ),
    path(
        "sellers/<uuid:pk>/taxes/<year:year>/months/<int:month>/sick-leave/",
        views.sick_leave_save,
        name="sick_leave_save",
    ),
    # The annual health settlement, recorded against the year it settles: it recomputes every
    # insured month of that year, so it belongs to none of them.
    path(
        "sellers/<uuid:pk>/taxes/<year:year>/settlement/",
        views.settlement_record,
        name="settlement_record",
    ),
    path(
        "sellers/<uuid:pk>/taxes/<year:year>/settlement/remove/",
        views.settlement_remove,
        name="settlement_remove",
    ),
    # The ZUS forms a change of regime asks for, recorded as filed against the year the
    # old regime ends in: they are filed in eZUS, so all that is kept is that they went.
    path(
        "sellers/<uuid:pk>/taxes/<year:year>/registration/",
        views.registration_record,
        name="registration_record",
    ),
    path(
        "sellers/<uuid:pk>/taxes/<year:year>/registration/remove/",
        views.registration_remove,
        name="registration_remove",
    ),
    # December's składki of the year before the first month's year, which lists no months, paid in
    # the year after and deducted there.
    path(
        "sellers/<uuid:pk>/taxes/<year:year>/december/",
        views.december_record,
        name="december_record",
    ),
    path(
        "sellers/<uuid:pk>/taxes/<year:year>/december/remove/",
        views.december_remove,
        name="december_remove",
    ),
    # The joining mid-year wizard: a hub and a page per step, for a seller whose first month is after
    # the month its business started.
    path("sellers/<uuid:pk>/joining/", views.joining_hub, name="joining"),
    path("sellers/<uuid:pk>/joining/first-month/", views.joining_first_month, name="joining_first_month"),
    path("sellers/<uuid:pk>/joining/revenue/", views.joining_revenue, name="joining_revenue"),
    path("sellers/<uuid:pk>/joining/revenue/entries/", views.joining_revenue_entries, name="joining_revenue_entries"),
    path("sellers/<uuid:pk>/joining/revenue/upload/", views.joining_upload, name="joining_upload"),
    path("sellers/<uuid:pk>/joining/revenue/import/", views.joining_import, name="joining_import"),
    path("sellers/<uuid:pk>/joining/revenue/entry/", views.joining_entry, name="joining_entry"),
    path("sellers/<uuid:pk>/joining/revenue/token/", views.joining_token, name="joining_token"),
    path("sellers/<uuid:pk>/joining/revenue/check/", views.joining_revenue_check, name="joining_revenue_check"),
    path("sellers/<uuid:pk>/joining/year-before/", views.joining_year_before, name="joining_year_before"),
    path("sellers/<uuid:pk>/joining/zus/", views.joining_zus, name="joining_zus"),
    path("sellers/<uuid:pk>/joining/zus/<int:month>/", views.joining_zus_month, name="joining_zus_month"),
    path("sellers/<uuid:pk>/joining/dras/", views.joining_dras, name="joining_dras"),
    path("sellers/<uuid:pk>/joining/ryczalt/", views.joining_ryczalt, name="joining_ryczalt"),
    path("sellers/<uuid:pk>/joining/tax-office/", views.joining_tax_office, name="joining_tax_office"),
    path("sellers/<uuid:pk>/joining/done/", views.joining_done, name="joining_done"),
    path("buyers/", views.buyer_list, name="buyer_list"),
    path("buyers/new/", views.buyer_create, name="buyer_create"),
    path("buyers/quick-add/", views.buyer_quick_add, name="buyer_quick_add"),
    path("buyers/<uuid:pk>/", views.buyer_edit, name="buyer_edit"),
    path("buyers/<uuid:pk>/delete/", views.buyer_delete, name="buyer_delete"),
    path("contracts/", views.contract_list, name="contract_list"),
    path("contracts/new/", views.contract_create, name="contract_create"),
    path("contracts/read/", views.contract_read, name="contract_read"),
    path("contracts/<uuid:pk>/", views.calendar_view, name="calendar"),
    path("contracts/<uuid:pk>/settings/", views.contract_settings, name="contract_settings"),
    path("contracts/<uuid:pk>/delete/", views.contract_delete, name="contract_delete"),
    # HTMX endpoints
    path("contracts/<uuid:pk>/toggle/<str:date>/", views.toggle_day, name="toggle_day"),
    path("contracts/<uuid:pk>/toggle/<str:date>/<str:portion>/", views.toggle_day, name="toggle_day_portion"),
    path("contracts/<uuid:pk>/monthly-summary/", views.monthly_summary, name="monthly_summary"),
    path("contracts/<uuid:pk>/holiday-comparison/", views.holiday_comparison, name="holiday_comparison"),
    path("contracts/<uuid:pk>/bulk-book/", views.bulk_book, name="bulk_book"),
    path("contracts/<uuid:pk>/clear/", views.clear_time_off, name="clear_time_off"),
    path("contracts/<uuid:pk>/export/", views.export_calendar, name="export_calendar"),
    path("contracts/<uuid:pk>/hours/<str:date>/", views.log_hours, name="log_hours"),
    path("contracts/<uuid:pk>/hours/<year:year>/<int:month>/fill/", views.fill_hours, name="fill_hours"),
    path("contracts/<uuid:pk>/hours/<year:year>/<int:month>/clear/", views.clear_hours, name="clear_hours"),
    path("contracts/<uuid:pk>/invoice/<year:year>/<int:month>/", views.invoice_create, name="invoice_create"),
    path("contracts/<uuid:pk>/invoices/", views.invoice_list, name="invoice_list"),
    path("contracts/<uuid:pk>/records.pdf", views.contract_records, name="contract_records"),
    path("invoices/", views.invoices, name="invoices"),
    path("invoices/<uuid:pk>/", views.invoice_detail, name="invoice_detail"),
    path("invoices/<uuid:pk>/document.pdf", views.invoice_document, name="invoice_document"),
    path("invoices/<uuid:pk>/deliver/", views.invoice_deliver, name="invoice_deliver"),
    path("invoices/<uuid:pk>/remind/", views.invoice_remind, name="invoice_remind"),
    path("invoices/<uuid:pk>/send/", views.invoice_send_stored, name="invoice_send_stored"),
    path("invoices/<uuid:pk>/rehearse/", views.invoice_rehearse_stored, name="invoice_rehearse_stored"),
    path("invoices/<uuid:pk>/delete/", views.invoice_delete, name="invoice_delete"),
    path("invoices/<uuid:pk>/issue/", views.invoice_mark_issued, name="invoice_mark_issued"),
    path("invoices/<uuid:pk>/edit/", views.invoice_edit, name="invoice_edit"),
    path("invoices/<uuid:pk>/correct/", views.invoice_correct, name="invoice_correct"),
    path("corrections/<uuid:pk>/edit/", views.correction_edit, name="correction_edit"),
    path("invoices/<uuid:pk>/payment/", views.invoice_payment, name="invoice_payment"),
    path("invoices/<uuid:pk>/status/", views.invoice_status, name="invoice_status"),
    # One endpoint for the whole of the Model Context Protocol: every message is a POST to it,
    # and one of the account's API tokens, or the token of an assistant connected by logging in, is
    # what authorises the call.
    path("mcp", views.mcp_endpoint, name="mcp"),
    # The bell's list in the header, loaded after the page it is on.
    path("notifications/", views.notifications_view, name="notifications"),
    # Marks what the bell lists as seen, as it is first opened on a page.
    path("notifications/seen/", views.notifications_seen, name="notifications_seen"),
    # The account's own settings, where API tokens are created and removed and the calendar
    # subscription kept, and where the account is exported and deleted.
    path("settings/", views.settings_view, name="settings"),
    path("api-tokens/create/", views.api_token_create, name="api_token_create"),
    path("api-tokens/<int:pk>/delete/", views.api_token_delete, name="api_token_delete"),
    path("assistants/<str:grant>/disconnect/", views.assistant_disconnect, name="assistant_disconnect"),
    path("settings/export/", views.account_export, name="account_export"),
    path("settings/delete/", views.account_delete, name="account_delete"),
    path("settings/email-reminders/", views.save_email_reminders, name="save_email_reminders"),
    # What runs the instance rather than one account, for staff with two-factor authentication on.
    path("admin/", views.admin, name="admin"),
    path("admin/accounts/", views.admin_accounts, name="admin_accounts"),
    path("admin/accounts/<int:pk>/delete/", views.admin_account_delete, name="admin_account_delete"),
    path("admin/accounts/<int:pk>/mail-limit/", views.admin_account_mail_limit, name="admin_account_mail_limit"),
    path("admin/mail-limit/", views.admin_mail_default, name="admin_mail_default"),
    path("admin/invitations/", views.admin_invite, name="admin_invite"),
    path("admin/invitations/<int:pk>/resend/", views.admin_invitation_resend, name="admin_invitation_resend"),
    path("admin/invitations/<int:pk>/delete/", views.admin_invitation_delete, name="admin_invitation_delete"),
    # Calendar subscription
    path("calendar/<str:token>.ics", views.calendar_feed, name="calendar_feed"),
    path("calendar/contents/", views.save_calendar_contents, name="save_calendar_contents"),
    path("calendar/create-token/", views.create_calendar_token, name="create_calendar_token"),
    path("calendar/reset-token/", views.reset_calendar_token, name="reset_calendar_token"),
    path("calendar/remove-token/", views.remove_calendar_token, name="remove_calendar_token"),
]
