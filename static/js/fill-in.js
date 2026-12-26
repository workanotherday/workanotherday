// Fills a form in with what was found elsewhere: in the business register (seller-lookup.js) or an
// invoice's PDF (purchase-pdf.js).
//
// `filled`, a Map by the fields' names, holds what was filled in and nobody has changed since. It is
// kept in the form's hidden field `kept` and sent with it, so a form the server refused still knows,
// for each field still holding what it was filled in with. A field that is never empty names in
// data-default what it holds until something is chosen, which is nobody's choice either: it is in
// `filled` with nothing found, and `setDefault` gives it another default, which it then holds.
//
// `fill` puts values, by the fields' names, into the fields still empty, hidden ones included, and
// nothing typed is replaced. What was filled in before is replaced, and emptied, or set to its
// default, where there is nothing for it now. Each field set hears "change", as if typed into, so
// what follows from it follows. Answers how many fields were filled.
window.fillsIn = (form, kept) => {
    const filled = new Map();
    const keep = () => {
        kept.value = JSON.stringify(Object.fromEntries(filled));
    };

    if (kept.value) {
        try {
            for (const [name, value] of Object.entries(JSON.parse(kept.value))) {
                const field = form.elements.namedItem(name);
                if (field && field.value === (value || field.dataset.default)) filled.set(name, value);
            }
        } catch {
            // Not what this script wrote: nothing was filled in.
        }
    } else {
        for (const field of form.querySelectorAll('[data-default]')) {
            if (field.value === field.dataset.default) filled.set(field.name, '');
        }
    }
    keep();

    const changed = event => {
        if (filled.delete(event.target.name)) keep();
    };
    form.addEventListener('input', changed);
    form.addEventListener('change', changed);

    const put = (field, value, found = true) => {
        field.value = value;
        field.dispatchEvent(new Event('change', { bubbles: true }));
        if (field.value) filled.set(field.name, found ? field.value : '');
        else filled.delete(field.name);
    };

    const fill = values => {
        const untouched = [...filled.keys()].map(name => form.elements.namedItem(name)).filter(Boolean);
        let count = 0;
        for (const [name, value] of Object.entries(values)) {
            const field = form.elements.namedItem(name);
            if (!field || (field.value.trim() && !untouched.includes(field))) continue;

            put(field, value);
            count += 1;
        }

        for (const field of untouched) {
            if (values[field.name] === undefined) put(field, field.dataset.default ?? '', false);
        }
        keep();

        return count;
    };

    const setDefault = (field, value) => {
        field.dataset.default = value;
        if (filled.get(field.name) !== '') return;

        put(field, value, false);
        keep();
    };

    return { filled, fill, setDefault };
};
