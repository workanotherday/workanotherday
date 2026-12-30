// Fills a form that makes a contract in with what its PDF says (contract-pdf.js, setup-pdf.js), on
// top of fill-in.js: a rate means nothing without its unit and its currency, nor a cap without its unit, so
// the PDF's stay out where the user chose another, and a rate or a cap typed keeps those beside it for
// as long as it is there.
//
// `names` are the fields to fill in besides the contract's own terms, and `buyerField` the select whose
// option names the currency to follow (data-currency) until one is chosen (#currency_chosen, which the
// PDF's sets too). Once the PDF's is taken away, the buyer's is followed again.
//
// Answers a function to `fill` as fill-in.js's: the values given may hold more than the form takes.
window.fillsContract = (form, kept, names, buyerField) => {
    // The currency before the buyer, which would set its own while none is chosen.
    const taken = ['currency', ...names, 'start_date', 'end_date', 'unit', 'max_working_days', 'max_hours_per_month', 'rate'];
    const { currency, currency_chosen: currencyChosen, unit } = form.elements;
    const { filled, fill } = fillsIn(form, kept);
    // A number half typed has no value yet.
    const typed = name => {
        const field = form.elements.namedItem(name);
        return Boolean(field.value.trim() || field.validity.badInput) && !filled.has(name);
    };

    // The buyer's currency put back in place of a PDF's, which another PDF's may replace.
    let putBack = '';

    // A rate typed keeps the currency beside it from following the buyer: #currency_chosen is then HELD,
    // or HELD_EARLIER where the currency is that of a PDF replaced since, which a form the server refused
    // brings back, until the rate is left empty. The buyer's is then followed again, also in place of an
    // earlier PDF's.
    const HELD = 'held';
    const HELD_EARLIER = 'held-earlier';
    const isHeld = () => [HELD, HELD_EARLIER].includes(currencyChosen.value);
    const release = () => {
        if (isHeld()) currencyChosen.value = '';
    };
    const followBuyer = () => {
        currency.value = form.elements.namedItem(buyerField).selectedOptions[0]?.dataset.currency ?? '';
        currency.dispatchEvent(new Event('input'));
    };
    form.elements.rate.addEventListener('change', event => {
        if (event.target.value.trim() || !isHeld()) return;

        const earlier = currencyChosen.value === HELD_EARLIER;
        release();
        if (!filled.has('currency') || earlier) followBuyer();
    });

    return (values, sources) => {
        const rateTyped = typed('rate');
        const unitHeld = rateTyped || typed('max_working_days') || typed('max_hours_per_month');
        const held = [...(rateTyped ? ['currency'] : []), ...(unitHeld ? ['unit'] : [])];
        const earlier = filled.has('currency') && values.currency !== currency.value;
        if (!rateTyped) release();
        else if (!currencyChosen.value || isHeld() || filled.has('currency')) currencyChosen.value = earlier ? HELD_EARLIER : HELD;

        // The buyer's currency where the PDF states the same becomes the PDF's, so that another buyer
        // doesn't change it beside the PDF's rate.
        const same = values.currency === currency.value;
        if (values.currency && !currencyChosen.value && (same || currency.value === putBack)) currency.value = '';

        // What the form will hold is the PDF's, where nobody chose it or chose the same.
        const inItsUnit = (filled.has('unit') && !unitHeld) || values.unit === unit.value;
        const noneChosen = !currency.value && Boolean(currencyChosen.value) && !filled.has('currency');
        const inItsCurrency = filled.has('currency') || (!currency.value && !noneChosen) || values.currency === currency.value;
        const fits = {
            currency: !noneChosen,
            max_working_days: inItsUnit,
            max_hours_per_month: inItsUnit,
            rate: inItsUnit && inItsCurrency,
        };
        const currencyWasFilled = filled.has('currency');
        const count = fill(
            Object.fromEntries(taken.filter(name => values[name] !== undefined && (fits[name] ?? true)).map(name => [name, values[name]])),
            sources,
            held,
        );

        if (rateTyped) {
            // With no currency there is none to keep.
            if (!currency.value) release();
            return count;
        }
        if (currencyWasFilled && !currency.value) currencyChosen.value = '';
        if (!currencyChosen.value) {
            followBuyer();
            if (currencyWasFilled) putBack = currency.value;
        }

        return count;
    };
};

// What of a contract's `values` may go beside what was typed of its buyer in the fields `country` and
// `taxId`, once an earlier PDF's are gone from them. Nothing typed may be left out of what is saved, or
// read as another thing: a private person has no tax number (parties.py), and a number goes with its
// country, which the PDF may not say.
window.besideTypedBuyer = (values, country, taxId) => {
    const kept = { ...values };
    if (kept['buyer-type'] === 'private' && taxId.value.trim()) delete kept['buyer-type'];
    if (country.value && country.value !== kept['buyer-country']) delete kept['buyer-tax_id'];
    return kept;
};
