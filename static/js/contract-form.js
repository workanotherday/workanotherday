// The contract's form (wad/contract_form.html): what each choice brings with it, the unit's
// being static/js/tracking.js's. The rest of the form waits for both parties; the seller decides whether the contract
// is invoiced here and whether a ryczałt rate is asked for, a new contract's offered at its seller's
// first-contract rate; a new contract bills in its buyer's currency until one is chosen by hand;
// and the previews of the invoice email and the reminder follow the wording typed.
(() => {
    const form = document.getElementById('contract-form');
    if (!form) return;

    const byId = id => document.getElementById(id);
    const seller = byId('seller');
    const buyer = byId('buyer');
    const invoicing = byId('invoicing_enabled');
    const email = byId('email_invoices');
    const chosen = select => select.selectedOptions[0]?.value ? select.selectedOptions[0] : null;

    // Nothing past the parties until both are chosen, nothing about invoices while invoicing is
    // off, and no email wording while invoices are not emailed.
    const follow = () => {
        const parties = Boolean(chosen(seller) && chosen(buyer));
        for (const each of form.querySelectorAll('[data-needs-parties], [data-needs-invoicing]')) {
            each.hidden =
                (each.hasAttribute('data-needs-parties') && !parties) ||
                (each.hasAttribute('data-needs-invoicing') && !invoicing.checked) ||
                (each.hasAttribute('data-needs-email') && !email.checked);
        }
        const ryczalt = Boolean(chosen(seller)?.hasAttribute('data-ryczalt'));
        for (const each of form.querySelectorAll('[data-needs-ryczalt]')) each.hidden = !ryczalt;
        const vat = Boolean(chosen(seller)?.hasAttribute('data-vat'));
        for (const each of form.querySelectorAll('[data-needs-vat]')) each.hidden = !vat;
        // The message boxes are measured only once they can be seen, a hidden one being no height at all.
        fit();
    };

    // A contract is invoiced only under a seller that invoices, and always under one with taxes
    // enabled, so all of that seller's revenue reaches its register. Greyed, it says why, and under
    // another seller it is again as the user left it (#invoicing_wanted), also on a form the server
    // refused, as a greyed box is not sent.
    const wanted = byId('invoicing_wanted');
    const sellersInvoicing = () => {
        const option = chosen(seller);
        return {
            allowed: !option || option.hasAttribute('data-invoicing'),
            required: Boolean(option?.hasAttribute('data-taxes')),
        };
    };
    const followSeller = () => {
        const { allowed, required } = sellersInvoicing();
        invoicing.disabled = !allowed || required;
        invoicing.checked = allowed && Boolean(wanted.value);
        if (required) invoicing.checked = true;
        byId('invoicing-reason').textContent = allowed ? 'The seller has taxes enabled.' : 'Enable invoicing on the seller first.';
        follow();
        preview();
    };

    // A new contract bills in its buyer's currency until one is chosen by hand. Setting it says
    // so with "input", which the dropdown drawn over it redraws on, and not with "change", which
    // is a choice made by hand.
    const currency = byId('currency');
    const currencyChosen = byId('currency_chosen');
    if (currencyChosen) {
        currency.addEventListener('change', () => {
            currencyChosen.value = '1';
        });
        // A buyer whose country's currency is not on the list leaves none chosen.
        buyer.addEventListener('change', () => {
            if (currencyChosen.value || !chosen(buyer)) return;
            currency.value = chosen(buyer).dataset.currency;
            currency.dispatchEvent(new Event('input'));
        });
    }

    // A new contract is offered at its seller's first-contract rate, the one its earlier entries
    // hold, or the usual one, until a rate is chosen by hand (posted back as ryczalt_rate_chosen,
    // so a form returned with errors still knows), so one seller's rate is not left chosen for
    // another.
    const rate = byId('ryczalt_rate');
    const rateChosen = byId('ryczalt_rate_chosen');
    if (seller.dataset.defaultRate && rate && rateChosen) {
        rate.addEventListener('change', () => {
            rateChosen.value = '1';
        });
        seller.addEventListener('change', () => {
            if (rateChosen.value || !chosen(seller)) return;
            rate.value = chosen(seller).dataset.rate || seller.dataset.defaultRate;
            rate.dispatchEvent(new Event('input'));
        });
    }

    // The invoice email and the reminder as each would go out for the latest invoice, redrawn as
    // the wording is typed, and each message box as tall as its message. `shown` is the start of
    // the ids its preview fills.
    const values = JSON.parse(byId('email-values').textContent);
    const messages = [
        { subject: byId('invoice_email_subject'), body: byId('invoice_email_body'), shown: 'preview' },
        { subject: byId('reminder_email_subject'), body: byId('reminder_email_body'), shown: 'preview-reminder' },
    ];
    const fill = text =>
        text.replace(/\{\{|\}\}|\{(\w+)\}/g, (whole, name) => {
            if (whole === '{{') return '{';
            if (whole === '}}') return '}';
            return name in values ? values[name] : whole;
        });
    // Wording that is only spaces is saved as none, which sends the application's own.
    function preview() {
        values.seller_name = chosen(seller)?.dataset.name ?? '';
        values.buyer_name = chosen(buyer)?.dataset.name ?? '';
        for (const { subject, body, shown } of messages) {
            byId(`${shown}-to`).textContent = chosen(buyer)?.dataset.email || 'No address';
            byId(`${shown}-subject`).textContent = fill(subject.value.trim() || subject.placeholder);
            byId(`${shown}-body`).textContent = fill(body.value.trim() || body.placeholder);
        }
    }
    function fitOne(body) {
        if (body.offsetParent === null) return;
        body.style.height = '';
        if (!body.value) {
            body.rows = body.placeholder.split('\n').length;
            return;
        }
        body.rows = 1;
        body.style.height = `${body.scrollHeight + (body.offsetHeight - body.clientHeight)}px`;
    }
    function fit() {
        for (const { body } of messages) fitOne(body);
    }

    // A change that deletes what is outside the contract's dates asks first, by the question ui.js
    // puts to a form with data-confirm.
    const deletes = byId('deletes');
    if (deletes) {
        form.addEventListener('submit', () => {
            const changed = [...form.querySelectorAll('[data-kept]')].some(each => each.value !== each.dataset.kept);
            if (changed) form.setAttribute('data-confirm', `${deletes.value} Save it?`);
            else form.removeAttribute('data-confirm');
        });
    }

    seller.addEventListener('change', followSeller);
    buyer.addEventListener('change', () => {
        follow();
        preview();
    });
    invoicing.addEventListener('change', () => {
        wanted.value = invoicing.checked ? '1' : '';
        follow();
    });
    email.addEventListener('change', follow);
    for (const { subject, body } of messages) {
        subject.addEventListener('input', preview);
        body.addEventListener('input', () => {
            preview();
            fitOne(body);
        });
    }

    // Going back, a browser may put back the box but not the hidden field, so one not greyed tells it.
    const shown = () => {
        const { allowed, required } = sellersInvoicing();
        if (allowed && !required) wanted.value = invoicing.checked ? '1' : '';
        followSeller();
    };
    shown();
    window.addEventListener('pageshow', shown);
})();
