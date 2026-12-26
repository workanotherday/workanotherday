// A purchase's form (wad/purchase_form.html): what the supplier's country, the currency, Deduct VAT and
// the dates ask for, and the months the VAT of an invoice from Poland can be deducted in.
//
// Each field shown only sometimes names when in data-asked. One hidden is still sent, and the server
// ignores what doesn't apply. The months are those wad/purchases.py takes (`vat_months`), the usual one
// as Purchase.usual_vat_month works it out. It is sent empty, so it follows the dates, unless its
// JPK_V7M is filed (data-filed): the first month after it that isn't is then chosen, but for a purchase
// already in it (data-in). A correction lowering the VAT can go in the month of the invoice it names
// (data-corrected-in), however much later.
(() => {
    const select = document.getElementById('deducted_in');
    if (!select) return;

    const form = select.form;
    // Puts back the period's end an imported invoice states.
    const stated = form.querySelector('[data-stated-end]');
    const value = name => form.elements.namedItem(name)?.value.trim() ?? '';
    const filed = new Set(select.dataset.filed.split(' '));
    const names = new Intl.DateTimeFormat('en-GB', { month: 'long', year: 'numeric', timeZone: 'UTC' });
    const monthOf = day => day.slice(0, 7);
    const after = (month, count) => {
        const [year, number] = month.split('-').map(Number);
        return new Date(Date.UTC(year, number - 1 + count, 1)).toISOString().slice(0, 7);
    };

    const amounts = ['amount', 'currency', 'net', 'vat_charged', 'vat_charged_pln'];

    // Chosen by hand, or sent in a form the server refused.
    let chosen = select.value;
    let drawing = false;

    const drawMonths = (usual, lowers) => {
        const months = [0, 1, 2, 3].map(count => after(usual, count));
        const corrected = select.dataset.correctedIn;
        if (lowers && corrected > months.at(-1)) months.push(corrected);
        const suggests = filed.has(usual) && !lowers && usual !== select.dataset.in;
        const open = suggests ? months.slice(1).find(month => !filed.has(month)) : undefined;
        if (!months.includes(chosen)) chosen = '';
        const shown = chosen || open || usual;

        select.replaceChildren(...months.map(month => {
            const option = new Option(names.format(new Date(`${month}-01`)), month === usual && !open ? '' : month);
            option.selected = month === shown;
            if (filed.has(month)) option.dataset.note = 'JPK_V7M filed';
            return option;
        }));
        drawing = true;
        select.dispatchEvent(new Event('change', { bubbles: true }));
        drawing = false;
    };

    const follow = () => {
        const poland = value('supplier_country') === 'PL';
        const deduct = ['yes', 'half'].includes(value('deduct'));
        const lowers = /^[-\u2212]/.test(value('vat_charged'));
        // One imported sends no number, as KSeF says the day it was received.
        const inKsef = value('ksef_number').match(/^\w{10}-(\d{4})(\d\d)(\d\d)-/);
        const received = inKsef ? inKsef.slice(1).join('-') : value('received_on') || value('invoice_date');
        const end = value('service_end');
        const paid = value('paid_on');
        const dated = Boolean(received && end);
        const endsLater = value('deduct') !== 'no' && !lowers && dated && monthOf(end) > monthOf(received);

        const asked = {
            abroad: !poland,
            poland,
            'poland-deduct': poland && deduct,
            'poland-currency': poland && value('currency') !== 'PLN',
            received: !(poland && inKsef),
            // Only where the period ends in a later month than the invoice came in can it decide the month.
            paid: !poland || Boolean(paid) || endsLater,
            'ends-later': poland && endsLater,
            'end-changed': end !== stated?.dataset.statedEnd,
            month: poland && deduct && dated,
        };
        for (const each of form.querySelectorAll('[data-asked]')) {
            each.hidden = !asked[each.dataset.asked] && !each.querySelector('[aria-invalid="true"]');
        }

        if (!asked.month) return;
        const taxed = paid && paid < end ? paid : end;
        drawMonths(monthOf(lowers || received > taxed ? received : taxed), lowers);
    };

    form.addEventListener('change', event => {
        if (drawing) return;
        if (event.target === select) chosen = select.value;
        // The VAT in PLN is of the VAT and the currency it was entered with.
        if (['currency', 'vat_charged'].includes(event.target.name)) form.elements.namedItem('vat_charged_pln').value = '';
        // Asked only of amounts the server found unusual, and confirmed as they were.
        const confirmed = form.elements.namedItem('amounts_confirmed');
        if (confirmed && amounts.includes(event.target.name)) confirmed.checked = false;
        follow();
    });
    stated?.addEventListener('click', () => {
        const end = form.elements.namedItem('service_end');
        end.value = stated.dataset.statedEnd;
        end.dispatchEvent(new Event('change', { bubbles: true }));
        // The button is hidden now, and would take the focus with it.
        end.focus();
    });
    follow();
    window.addEventListener('pageshow', follow);
})();
