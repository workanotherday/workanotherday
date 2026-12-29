// Add purchase's PDF (wad/purchase_form.html): choosing a file sends it to be read, and what the
// invoice says goes into the form (fill-in.js), the file staying chosen for the form to send, with the
// words it was read from under each field where the answer has them.
// Nothing typed is replaced. What an earlier PDF filled in and nobody has changed since goes as another
// is chosen, or none, also on a form the server refused (#pdf-filled), so one invoice's details are
// never sent with another's PDF. The notice under the file says what to know of the invoice, or that it
// can't be read.
(() => {
    const file = document.querySelector('[data-reads]');
    if (!file) return;

    const FILLED = 'Filled in from the PDF. Check the details.';
    const NOT_READ = 'Not read. Choose the PDF again, or enter the details below.';
    const form = file.form;
    const fileField = document.getElementById('file-field');
    const notice = document.getElementById('pdf-notice');
    const deductAnswers = document.querySelectorAll('#deduct > [data-value]');
    const { amount, currency, deduct } = form.elements;

    // Each text on a line of its own; none hides the notice.
    const say = (texts, kind = '') => {
        notice.replaceChildren(...texts.map(text => {
            const line = document.createElement('p');
            line.textContent = text;
            return line;
        }));
        notice.classList.toggle('notice-error', kind === 'error');
        notice.classList.toggle('notice-success', kind === 'success');
        notice.classList.toggle('notice-neutral', kind === 'neutral');
        notice.hidden = !texts.length;
    };

    const { filled, fill, setDefault } = fillsIn(form, document.getElementById('pdf-filled'));

    // Until a currency is chosen or read, it is the one most invoices from the supplier's country are in.
    form.elements.supplier_country.addEventListener('change', event => {
        setDefault(currency, event.target.value === 'PL' ? 'PLN' : 'EUR');
    });

    const fillFromPdf = ({ amount: total, ...values }, sources) => {
        // A total goes with its currency: one typed makes the currency beside it the user's too, and
        // the PDF's stays out where the user chose another currency than the PDF's.
        if (amount.value.trim() && !filled.has('amount')) filled.delete('currency');
        const inItsCurrency = filled.has('currency') || values.currency === currency.value;

        const count = fill(total && inItsCurrency ? { ...values, amount: total } : values, sources);

        for (const answer of deductAnswers) {
            if (deduct.value) answer.setAttribute('aria-current', String(answer.dataset.value === deduct.value));
            else answer.removeAttribute('aria-current');
        }

        return count;
    };

    file.addEventListener('change', async () => {
        feedback.clearFieldErrors(fileField);
        fillFromPdf({});
        const [pdf] = file.files;
        if (!pdf) {
            say([]);
            return;
        }

        say(['Reading the PDF.'], 'neutral');
        const sent = new FormData();
        sent.append('file', pdf);
        let answer;
        try {
            const response = await fetch(file.dataset.reads, {
                method: 'POST',
                headers: { 'X-CSRFToken': form.elements.csrfmiddlewaretoken.value },
                body: sent,
            });
            answer = await response.json();
        } catch {
            // No answer to read: a lost session's login page, a refused CSRF token, no network.
        }

        // An answer for a file no longer the one chosen is dropped.
        if (file.files[0] !== pdf) return;

        if (!answer) {
            say([NOT_READ], 'error');
            return;
        }
        if (answer.errors) {
            say([]);
            feedback.showFieldErrors(fileField, answer.errors);
            return;
        }

        const count = fillFromPdf(answer.fields, answer.sources);
        say([...(count ? [FILLED] : []), ...answer.notes], answer.notes.length ? '' : 'success');
    });
})();
