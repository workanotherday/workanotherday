// The setup wizard's upload of a contract (wad/setup.html): choosing a file sends it to be read
// (pdf-upload.js), and what the contract says goes into Business's NIP, Client and Contract
// (contract-fill.js), with the words it was read from under each field. The file itself is not sent
// with the form. Nothing typed or chosen is replaced, and what an earlier PDF filled in goes as another
// is chosen, or none.
//
// The answer's `name` is the client's, and stays out: here a field of that name is the business's own.
// Find my business is left for the user to press.
//
// The wizard has no field for the hours in a working day, so other hours than the usual are said in the
// notice, and told to setup.js with "contract-read", for Check. So is whether a PDF is being read, which
// Continue waits for.
(() => {
    const file = document.querySelector('#setup [data-reads]');
    if (!file) return;

    const { form } = file;
    const { nip, 'buyer-country': country, 'buyer-tax_id': taxId } = form.elements;
    const USUAL_HOURS = '8';
    const fill = fillsContract(
        form,
        document.getElementById('contract-filled'),
        ['nip', 'buyer-name', 'buyer-country', 'buyer-address', 'buyer-type', 'buyer-tax_id', 'buyer-email'],
        'buyer-country',
    );

    // Nothing typed may be left out of what is saved, or read as another thing: a private person has no tax
    // number (parties.py), and a number goes with its country.
    const besideTyped = values => {
        const kept = { ...values };
        if (kept['buyer-type'] === 'private' && taxId.value.trim()) delete kept['buyer-type'];
        if (kept['buyer-country'] && country.value && country.value !== kept['buyer-country']) delete kept['buyer-tax_id'];
        return kept;
    };

    const fillIn = (values, sources, reading = false) => {
        const before = nip.value;
        // The NIP stays until the PDF is read, as what was looked up for it does if the PDF has the same.
        const count = fill(reading && before ? { nip: before } : besideTyped(values), sources);
        // What was looked up for another NIP goes as one is typed (seller-lookup.js, setup.js). Not
        // bubbling, as the form would take the NIP for typed (fill-in.js).
        if (nip.value !== before) nip.dispatchEvent(new Event('input'));

        const hours = values.working_hours_per_day ?? USUAL_HOURS;
        const note =
            hours === USUAL_HOURS
                ? ''
                : `The contract counts ${hours} hours in a working day. Change it under the contract's Settings after setup.`;
        form.dispatchEvent(new CustomEvent('contract-read', { detail: { note, reading } }));

        return { count, notes: note ? [note] : [] };
    };
    readsPdf(file, fillIn, () => fillIn({}, {}));
})();
