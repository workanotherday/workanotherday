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
    dialog.tabIndex = -1;
    const { fill: fillAdding, putBack } = fillsIn(adding, document.getElementById('new-buyer-filled'));

    // Shown while any of its fields holds something, so nothing is sent out of sight.
    const showDetails = () => {
        details.hidden = ![...details.querySelectorAll('input, textarea')].some(({ value }) => value);
    };
    // The buyer's part of what the PDF says, by the names the dialog has.
    const buyersOwn = given =>
        Object.fromEntries(
            ['name', 'country', 'type', 'address', 'tax_id', 'email']
                .filter(name => given[`buyer-${name}`])
                .map(name => [name, given[`buyer-${name}`]]),
        );
    // One the account has by the same name, which a contract without its tax number doesn't choose.
    const plain = name => name.trim().replace(/\s+/g, ' ').toLowerCase();
    const showAlready = () => {
        const name = plain(document.getElementById('new-buyer-name').value);
        const same = name && [...buyer.options].find(({ dataset }) => plain(dataset.name ?? '') === name);
        already.hidden = !same;
        already.textContent = same ? `${same.dataset.name} is already among your buyers. Cancel to choose it.` : '';
    };
    // What the PDF says of the type, which the dialog is back on once closed.
    let typeRead = {};
    const parts = [...adding.querySelectorAll('.field-head')].map(({ parentElement: part }) => ({ part, field: part.querySelector('[name]') }));
    const fillDialog = (values, sources) => {
        const own = buyersOwn(values);
        const before = parts.map(({ field }) => field.value);
        const words = buyersOwn(sources);
        typeRead = { value: own.type, words: words.type };
        const count = fillAdding(own, words);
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
    dialog.addEventListener('close', () => putBack('type', typeRead.value, typeRead.words));
    // A buyer added empties the dialog, which says nothing of each field.
    adding.addEventListener('reset', () => {
        fillDialog({}, {});
        details.hidden = true;
        already.hidden = true;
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
