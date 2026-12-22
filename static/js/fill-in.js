// Fills a form in with what was found elsewhere: in the business register (seller-lookup.js) or an
// invoice's PDF (purchase-pdf.js).
//
// `filled`, a Map by the fields' names, holds what was filled in and nobody has changed since. It is
// kept in the form's hidden field `kept` and sent with it, so a form the server refused still knows,
// for each field still holding what it was filled in with. A field that is never empty names in
// data-default what it holds until something is chosen, which is nobody's choice either.
//
// `fill` puts values, by the fields' names, into the fields still empty, hidden ones included, and
// nothing typed is replaced. What was filled in before is replaced, and emptied, or set to its
// default, where there is nothing for it now. Each field set hears "change", as if typed into, so
// what follows from it follows. Answers how many fields were filled.
//
// A name that several fields share, as the rows of suspensions do once one is added, is left alone:
// typing into one of them says nothing of the one filled in, which counts as changed if it no longer
// holds what it was filled in with.
window.fillsIn = (form, kept) => {
    const filled = new Map();
    const named = name => {
        const field = form.elements.namedItem(name);
        return field instanceof RadioNodeList ? null : field;
    };
    const keep = () => {
        kept.value = JSON.stringify(Object.fromEntries(filled));
    };

    if (kept.value) {
        try {
            for (const [name, value] of Object.entries(JSON.parse(kept.value))) {
                if (named(name)?.value === value) filled.set(name, value);
            }
        } catch {
            // Not what this script wrote: nothing was filled in.
        }
    } else {
        for (const field of form.querySelectorAll('[data-default]')) {
            if (field.value === field.dataset.default) filled.set(field.name, field.value);
        }
    }
    keep();

    const changed = event => {
        if (named(event.target.name) && filled.delete(event.target.name)) keep();
    };
    form.addEventListener('input', changed);
    form.addEventListener('change', changed);

    const put = (field, value) => {
        field.value = value;
        field.dispatchEvent(new Event('change', { bubbles: true }));
        if (field.value) filled.set(field.name, field.value);
        else filled.delete(field.name);
    };

    const fill = values => {
        const untouched = [...filled].filter(([name, value]) => named(name)?.value === value).map(([name]) => named(name));
        let count = 0;
        for (const [name, value] of Object.entries(values)) {
            const field = named(name);
            if (!field || (field.value.trim() && !untouched.includes(field))) continue;

            put(field, value);
            count += 1;
        }

        for (const field of untouched) {
            if (values[field.name] === undefined) put(field, field.dataset.default ?? '');
        }
        keep();

        return count;
    };

    return { filled, fill };
};
