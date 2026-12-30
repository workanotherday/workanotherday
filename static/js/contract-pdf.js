// A new contract's PDF (wad/contract_form.html): choosing a file sends it to be read
// (pdf-upload.js), and what the contract says goes into the form (contract-fill.js), with the words
// it was read from under each field. The file itself is not sent with the form. Nothing typed or
// chosen is replaced, and what an earlier PDF filled in goes as another is chosen, or none, also on a
// form the server refused (#contract-filled).
//
// A buyer the account does not have is offered in the Add buyer dialog (wad/_quick_add_buyer.html),
// which opens filled in, a form of its own that the PDF fills in by the same rules. Nothing is added
// until the user presses Add buyer.
(() => {
    const file = document.querySelector('#contract-form [data-reads]');
    if (!file) return;

    const unlisted = party => `The contract's ${party} is missing from this page. Reload it and choose the PDF again.`;
    const { seller, buyer } = file.form.elements;
    const fill = fillsContract(
        file.form,
        document.getElementById('contract-filled'),
        ['seller', 'buyer', 'name', 'working_hours_per_day'],
        'buyer',
    );

    const dialog = document.getElementById('new-buyer-dialog');
    const adding = dialog.querySelector('form');
    const details = dialog.querySelector('[data-details]');
    const already = dialog.querySelector('[data-already]');
    const newName = document.getElementById('new-buyer-name');
    dialog.tabIndex = -1;
    const { fill: fillAdding, putBack } = fillsIn(adding, document.getElementById('new-buyer-filled'));

    // Shown while any of its fields holds something, so nothing is sent out of sight.
    const showDetails = () => {
        details.hidden = ![...details.querySelectorAll('input, textarea')].some(({ value }) => value);
    };
    const { country: newCountry, tax_id: newTaxId } = adding.elements;
    // The buyer's part of what the PDF says, by the names the dialog has.
    const buyersOwn = given =>
        Object.fromEntries(
            ['name', 'country', 'type', 'address', 'tax_id', 'email']
                .filter(name => given[`buyer-${name}`])
                .map(name => [name, given[`buyer-${name}`]]),
        );
    // What the PDF says, and the words it was read from.
    let read = { values: {}, sources: {} };
    // Its buyer beside what was typed in the dialog.
    const ownBesideTyped = () => buyersOwn(besideTypedBuyer(read.values, newCountry, newTaxId));
    // Those the account has by the same name, which only a tax number would have chosen. They may be
    // other buyers, so each is shown as the dropdown shows it, with its number.
    const plain = name => name.normalize('NFC').trim().replace(/\s+/g, ' ').toLowerCase();
    const showAlready = () => {
        const name = plain(newName.value);
        const same = [...buyer.options].filter(({ dataset }) => name && plain(dataset.name ?? '') === name);
        already.hidden = !same.length || !Object.keys(buyersOwn(read.values)).length;
        already.textContent = `If you already have this buyer, cancel and choose it: ${same.map(({ text }) => text.trim()).join(', ')}`;
    };
    newName.addEventListener('input', showAlready);
    const parts = [...adding.querySelectorAll('.field-head')].map(({ parentElement: part }) => ({ part, field: part.querySelector('[name]') }));
    const fillDialog = (values, sources) => {
        const before = parts.map(({ field }) => field.value);
        read = { values, sources };
        const count = fillAdding(ownBesideTyped(), buyersOwn(sources));
        showDetails();
        showAlready();
        // What the server refused in an earlier try is gone where another value took its place. A tax
        // number is checked by the country's rules and the type's.
        const changed = parts.filter(({ field }, at) => field.value !== before[at]).map(({ field }) => field.name);
        for (const { part, field } of parts) {
            const checkedBy = field.name === 'tax_id' ? ['tax_id', 'country', 'type'] : [field.name];
            if (checkedBy.some(name => changed.includes(name))) feedback.clearFieldErrors(part);
        }
        return count;
    };
    // Over no other dialog, such as Add seller's, opened while the PDF was read: once that one closes.
    // No field of it has the focus, as the user may be typing in the form when the answer comes.
    const openDialog = () => {
        const open = document.querySelector('dialog[open]');
        if (open === dialog) return;

        if (open) {
            open.addEventListener('close', openDialog, { once: true });
        } else if (!buyer.value) {
            dialog.showModal();
            dialog.focus();
        }
    };

    // Closed, the dialog is back on Business (static/js/ui.js), and then on the contract's type.
    dialog.addEventListener('close', () => putBack('type', ownBesideTyped().type, read.sources['buyer-type']));
    // A buyer added empties the dialog, which says nothing of each field.
    adding.addEventListener('reset', () => {
        fillDialog({}, {});
        details.hidden = true;
    });

    readsPdf(file, (values, sources) => {
        // A party added since the page was drawn, in another tab, is not among its options.
        const missing = [seller, buyer].filter(({ name, options }) => values[name] && ![...options].some(({ value }) => value === values[name]));
        const listed = Object.fromEntries(Object.entries(values).filter(([name]) => !missing.some(party => party.name === name)));
        const count = fill(listed, sources);
        const named = Object.keys(values).some(name => name.startsWith('buyer-'));
        const toAdd = named && !values.buyer && !buyer.value;
        const inDialog = fillDialog(toAdd ? values : {}, sources);
        if (toAdd) openDialog();

        return {
            count: count + inDialog,
            notes: missing.filter(party => !party.value).map(party => unlisted(party.name)),
        };
    });
})();
