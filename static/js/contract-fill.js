// Fills a form that makes a contract in with what its PDF says (contract-pdf.js), on top of
// fill-in.js: a rate means nothing without its unit and its currency, nor a cap without its unit, so
// the PDF's stay out where the user chose another, and a rate or a cap typed keeps those beside it.
//
// `names` are the fields to fill in besides the contract's own terms, and `buyerField` the one whose
// "change" sets the currency until one is chosen (#currency_chosen). What is filled in is no choice
// made by hand, so once the PDF's currency is taken away the buyer's is followed again, and a
// currency that came with a buyer goes as that buyer does.
//
// Answers a function to `fill` as fill-in.js's: the values given may hold more than the form takes.
window.fillsContract = (form, kept, names, buyerField) => {
    // The currency before the buyer, which would set its own while none is chosen.
    const taken = ['currency', ...names, 'start_date', 'end_date', 'unit', 'max_working_days', 'max_hours_per_month', 'rate'];
    const { currency, currency_chosen: currencyChosen, unit } = form.elements;
    const { filled, fill } = fillsIn(form, kept);
    const typed = name => Boolean(form.elements.namedItem(name).value.trim()) && !filled.has(name);

    return (values, sources) => {
        const rateTyped = typed('rate');
        if (rateTyped) filled.delete('currency');
        if (rateTyped || typed('max_working_days') || typed('max_hours_per_month')) filled.delete('unit');

        // What the form will hold is the PDF's, where nobody chose it or chose the same.
        const inItsUnit = filled.has('unit') || values.unit === unit.value;
        const inItsCurrency = filled.has('currency') || !currency.value || values.currency === currency.value;
        const fits = {
            max_working_days: inItsUnit,
            max_hours_per_month: inItsUnit,
            rate: inItsUnit && inItsCurrency,
        };
        const currencyWasFilled = filled.has('currency');
        const count = fill(
            Object.fromEntries(taken.filter(name => values[name] !== undefined && (fits[name] ?? true)).map(name => [name, values[name]])),
            sources,
        );

        if (currencyWasFilled && !currency.value) currencyChosen.value = '';
        if (currency.value && !currencyChosen.value && !form.elements.namedItem(buyerField).value) {
            currency.value = '';
            currency.dispatchEvent(new Event('input'));
        }

        return count;
    };
};
