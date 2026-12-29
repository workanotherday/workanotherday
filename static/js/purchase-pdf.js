// Add purchase's PDF (wad/purchase_form.html): choosing a file sends it to be read (pdf-upload.js),
// and what the invoice says goes into the form (fill-in.js), the file staying chosen for the form to
// send, with the words it was read from under each field where the answer has them.
// Nothing typed is replaced. What an earlier PDF filled in and nobody has changed since goes as another
// is chosen, or none, also on a form the server refused (#pdf-filled), so one invoice's details are
// never sent with another's PDF.
(() => {
    const file = document.querySelector('[data-reads]');
    if (!file) return;

    const form = file.form;
    const deductAnswers = document.querySelectorAll('#deduct > [data-value]');
    const { amount, currency, deduct } = form.elements;

    const { filled, fill, setDefault } = fillsIn(form, document.getElementById('pdf-filled'));

    // Until a currency is chosen or read, it is the one most invoices from the supplier's country are in.
    form.elements.supplier_country.addEventListener('change', event => {
        setDefault(currency, event.target.value === 'PL' ? 'PLN' : 'EUR');
    });

    readsPdf(file, ({ amount: total, ...values }, sources) => {
        // A total goes with its currency: one typed makes the currency beside it the user's too, and
        // the PDF's stays out where the user chose another currency than the PDF's.
        if (amount.value.trim() && !filled.has('amount')) filled.delete('currency');
        const inItsCurrency = filled.has('currency') || values.currency === currency.value;

        const count = fill(total && inItsCurrency ? { ...values, amount: total } : values, sources);

        for (const answer of deductAnswers) {
            if (deduct.value) answer.setAttribute('aria-current', String(answer.dataset.value === deduct.value));
            else answer.removeAttribute('aria-current');
        }

        return { count, notes: [] };
    });
})();
