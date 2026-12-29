// A new contract's PDF (wad/contract_form.html): choosing a file sends it to be read
// (pdf-upload.js), and what the contract says goes into the form (contract-fill.js), with the words
// it was read from under each field. The file itself is not sent with the form. Nothing typed or
// chosen is replaced, and what an earlier PDF filled in goes as another is chosen, or none, also on a
// form the server refused (#contract-filled).
(() => {
    const file = document.querySelector('#contract-form [data-reads]');
    if (!file) return;

    const BUYER_NOT_FOUND = "The contract's buyer was not found among your buyers. Choose or add it under Buyer.";
    const { buyer } = file.form.elements;
    const fill = fillsContract(
        file.form,
        document.getElementById('contract-filled'),
        ['seller', 'buyer', 'name', 'working_hours_per_day'],
        'buyer',
    );

    readsPdf(file, (values, sources) => {
        const count = fill(values, sources);
        const named = Object.keys(values).some(name => name.startsWith('buyer-'));

        return { count, notes: named && !values.buyer && !buyer.value ? [BUYER_NOT_FOUND] : [] };
    });
})();
