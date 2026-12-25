// A draft's form (wad/templates/wad/invoice_form.html): lines added and removed, the total
// and any VAT following them, the due date following the issue date and the payment terms, and the
// IBAN written in fours once left. The bin is greyed while one line is left, since an invoice needs
// one.
// What is stored is worked out by the server; the total here only follows the typing.
(() => {
    const form = document.querySelector('[data-invoice-form]');
    if (!form) return;

    const lines = form.querySelector('[data-lines]');
    const template = form.querySelector('[data-line-template]');
    // The net total and the VAT are shown only where the invoice charges any, and the rate is 0 elsewhere.
    const net = form.querySelector('[data-net]');
    const vat = form.querySelector('[data-vat]');
    const total = form.querySelector('[data-total]');
    const rate = BigInt(form.querySelector('[data-vat-rate]').dataset.vatRate);
    const currency = form.querySelector('#currency');

    // Hundredths as whole numbers, so the sum is not a float's. Read as the server reads a
    // figure (`figures.FIGURE`): digits with a point, "5", "5." or ".5", and nothing else, so a
    // figure the total counts is one the form saves.
    const cents = value => {
        const match = /^\s*(\d*)(?:\.(\d*))?\s*$/.exec(value);
        if (!match || !`${match[1]}${match[2] || ''}`) return null;
        return { whole: BigInt(match[1] || '0'), fraction: (match[2] || '').replace(/0+$/, '') };
    };
    const amount = (quantity, price) => {
        const q = cents(quantity);
        const p = cents(price);
        if (!q || !p) return 0n;

        // Each as an integer over a power of ten, multiplied, then rounded half up to hundredths.
        const scale = q.fraction.length + p.fraction.length;
        const product = BigInt(`${q.whole}${q.fraction}`) * BigInt(`${p.whole}${p.fraction}`);
        if (scale <= 2) return product * 10n ** BigInt(2 - scale);
        const divisor = 10n ** BigInt(scale - 2);
        return (product + divisor / 2n) / divisor;
    };
    // As the server writes money: grouped in threes by a thin space, two decimals.
    const money = value => {
        const whole = (value / 100n).toString().replace(/\B(?=(\d{3})+(?!\d))/g, '\u2009');
        return `${whole}.${(value % 100n).toString().padStart(2, '0')}`;
    };

    const follow = () => {
        const all = [...lines.querySelectorAll('[data-line]')];
        let netSum = 0n;
        let vatSum = 0n;
        for (const line of all) {
            line.querySelector('[data-removes-line]').disabled = all.length === 1;
            const value = amount(line.querySelector('[data-field="quantity"]').value, line.querySelector('[data-field="price"]').value);
            netSum += value;
            // Rounded half up on each line, as the server does (`InvoiceLine.vat`).
            vatSum += (value * rate + 50n) / 100n;
        }
        const show = (element, sum) => { if (element) element.textContent = `${currency.value} ${money(sum)}`; };
        show(net, netSum);
        show(vat, vatSum);
        show(total, netSum + vatSum);
    };

    form.querySelector('[data-adds-line]').addEventListener('click', () => {
        const line = template.content.firstElementChild.cloneNode(true);
        const position = lines.querySelectorAll('[data-line]').length + 1;
        for (const field of line.querySelectorAll('[data-field]')) {
            field.id = `line-${position}-${field.dataset.field}`;
        }
        lines.append(line);
        dropdown.drawAll(line);
        line.querySelector('input').focus();
        follow();
    });

    lines.addEventListener('click', event => {
        const bin = event.target.closest('[data-removes-line]');
        if (!bin || bin.disabled) return;
        bin.closest('[data-line]').remove();
        follow();
    });
    lines.addEventListener('input', follow);
    currency.addEventListener('change', follow);

    // The due date is the issue date and the terms added, until it is typed over.
    const issued = form.querySelector('#issue_date');
    const terms = form.querySelector('#payment_terms');
    const due = form.querySelector('#due_date');
    // Whole days, as the server takes them (`views.PAYMENT_TERMS`): negative where the due date
    // came before the issue date, and four digits at most, so the date stays one there is.
    const followDue = () => {
        if (!issued.value || !/^-?\d{1,4}$/.test(terms.value.trim())) return;
        const days = Number(terms.value);
        const [year, month, day] = issued.value.split('-').map(Number);
        const date = new Date(Date.UTC(year, month - 1, day + days));
        due.value = date.toISOString().slice(0, 10);
    };
    issued.addEventListener('input', followDue);
    terms.addEventListener('input', followDue);

    // Written in fours, as the invoice prints it, once the field is left, so the caret is never
    // moved from under the person typing. Anything not shaped like an IBAN is left as typed.
    const iban = form.querySelector('[data-iban]');
    iban.addEventListener('change', () => {
        const compact = iban.value.replace(/\s/g, '').toUpperCase();
        if (/^[A-Z]{2}\d{2}[A-Z0-9]{11,30}$/.test(compact)) iban.value = compact.match(/.{1,4}/g).join(' ');
    });

    follow();
    window.addEventListener('pageshow', follow);
})();
