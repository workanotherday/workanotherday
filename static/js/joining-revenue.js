// Joining mid-year's Earlier revenue (wad/joining_revenue.html): the menu folded under the year's
// contracts' rate sends the rate it holds, so closing the fold puts the contracts' rate back, and
// the rate the page shows is the one an entry is recorded at. Setting it says so with "input",
// which the dropdown drawn over it redraws on. Another rate the browser puts back, on a page come
// back to, opens the fold.
(() => {
    for (const fold of document.querySelectorAll('[data-rate-fold]')) {
        const rate = fold.querySelector('select');
        fold.addEventListener('toggle', () => {
            if (fold.open || rate.value === fold.dataset.rateFold) return;
            rate.value = fold.dataset.rateFold;
            rate.dispatchEvent(new Event('input'));
        });
        window.addEventListener('pageshow', () => {
            if (rate.value !== fold.dataset.rateFold) fold.open = true;
        });
    }
})();

// Earlier revenue's Add entry (wad/joining_revenue_entries.html): its Type, sent as the hidden
// "difference" field, shows the fields of an invoice or of an FX difference, and Paid on only for
// an invoice in a currency other than PLN, which is the only one whose payment gives an FX
// difference. A field hidden is disabled too, so it sends nothing.
(() => {
    const kind = document.querySelector('[data-entry-kind]');
    if (!kind) return;

    const form = kind.closest('form');
    const value = document.getElementById('difference');
    const currency = document.getElementById('currency');
    const amount = document.getElementById('amount');
    const show = (part, shown) => {
        part.hidden = !shown;
        for (const field of part.querySelectorAll('input, select')) field.disabled = !shown;
    };
    const follow = () => {
        const difference = value.value === '1';
        for (const each of kind.querySelectorAll('[data-value]')) each.setAttribute('aria-current', String(each.dataset.value === value.value));
        for (const part of form.querySelectorAll('[data-kind]')) show(part, (part.dataset.kind === 'difference') === difference);
        for (const part of form.querySelectorAll('[data-foreign]')) show(part, !difference && currency.value !== 'PLN');
        // An FX difference is in PLN, which sits joined to the amount, as an amount in a fixed currency does.
        amount.classList.toggle('field-joined', difference);
    };

    kind.addEventListener('click', event => {
        const button = event.target.closest('[data-value]');
        if (!button) return;
        value.value = button.dataset.value;
        follow();
    });
    currency.addEventListener('change', follow);
    window.addEventListener('pageshow', follow);
})();
