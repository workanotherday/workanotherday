// Fills a form in with what was found elsewhere: in the business register (seller-lookup.js), an
// invoice's PDF (purchase-pdf.js) or a contract's (contract-fill.js, contract-pdf.js, setup-pdf.js).
//
// `filled`, a Map by the fields' names, holds what was filled in and nobody has changed since. It is
// kept in the form's hidden field `kept` and sent with it, so a form the server refused still knows,
// for each field still holding what it was filled in with. A field that is never empty names in
// data-default what it holds until something is chosen, which is nobody's choice either: it is in
// `filled` with nothing found, and `setDefault` gives it another default, which it then holds. Where two
// of these fill in one form, as in the setup wizard, only one has such fields: the other is made with
// `defaults` false, or it would put them back on what the first one filled in.
//
// `fill` puts values, by the fields' names, into the fields still empty, hidden ones included, and
// nothing typed is replaced. What was filled in before is replaced, and emptied, or set to its
// default, where there is nothing for it now. Each field set hears "change", as if typed into, so
// what follows from it follows, but for one emptied that was empty, and one with a data-default that
// holds the value already. Answers how many fields were filled. `sources`, by the same names, holds
// the words values were read from: they are quoted under each field filled, until it changes or `fill`
// is called again. Choosing the same again in a dropdown keeps them. Fields drawn as one row that were
// read from the same words show them once. Words of a field shown for some units only (data-unit,
// tracking.js) are shown with it. The fields named in `held` stay as they are in this call, and one
// filled in before is still replaced by a later one.
//
// `putBack` gives a field that something else has set again, such as a dialog closing (ui.js), what it
// was filled in with and the words, or its default without a value. It is then nobody's choice.
window.fillsIn = (form, kept, { defaults = true } = {}) => {
    const filled = new Map();
    const quoted = new Map();
    let notes = [];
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
    }
    if (defaults) {
        for (const field of form.querySelectorAll('[data-default]')) {
            // One disabled, on a step set up later, was left out of what was sent, and so is back on its
            // default, whatever was chosen there.
            if ((!kept.value || field.disabled) && field.value === field.dataset.default) filled.set(field.name, '');
        }
    }
    keep();

    const drawSources = () => {
        for (const { line } of notes) line.remove();
        notes = [];
        for (const [name, { words }] of quoted) {
            const field = form.elements.namedItem(name);
            const drawn = feedback.drawnAs(field);
            const above = notes.filter(note => note.drawn === drawn);
            const text = `"${words}"`;
            const same = above.find(note => note.line.textContent === text);
            if (same) {
                if (!field.dataset.unit) {
                    delete same.line.dataset.unit;
                    same.line.hidden = false;
                }
                continue;
            }

            const line = document.createElement('p');
            line.className = 'field-note wrap-anywhere';
            line.textContent = text;
            if (field.dataset.unit) {
                line.dataset.unit = field.dataset.unit;
                line.hidden = field.hidden;
            }
            (above.at(-1)?.line ?? drawn).after(line);
            notes.push({ drawn, line });
        }
    };

    const changed = event => {
        if (filled.delete(event.target.name)) keep();
        const { name, value } = event.target;
        if (!quoted.has(name) || quoted.get(name).value === value) return;

        quoted.delete(name);
        drawSources();
    };
    form.addEventListener('input', changed);
    form.addEventListener('change', changed);

    const put = (field, value, found = true) => {
        const before = field.value;
        field.value = value;
        if (field.value !== before || (found && field.dataset.default === undefined)) field.dispatchEvent(new Event('change', { bubbles: true }));
        if (field.value) filled.set(field.name, found ? field.value : '');
        else filled.delete(field.name);
    };

    const fill = (values, sources = {}, held = []) => {
        quoted.clear();
        const untouched = [...filled.keys()].map(name => form.elements.namedItem(name)).filter(Boolean);
        let count = 0;
        for (const [name, value] of Object.entries(values)) {
            const field = form.elements.namedItem(name);
            if (!field || held.includes(name)) continue;
            // A date or a number half typed has no value yet.
            if ((field.value.trim() || field.validity.badInput) && !untouched.includes(field)) continue;

            put(field, value);
            if (field.value && sources[name]) quoted.set(name, { words: sources[name], value: field.value });
            count += 1;
        }

        for (const field of untouched) {
            if (values[field.name] === undefined && !held.includes(field.name)) put(field, field.dataset.default ?? '', false);
        }
        keep();
        drawSources();

        return count;
    };

    const putBack = (name, value, words) => {
        const field = form.elements.namedItem(name);
        put(field, value ?? field.dataset.default ?? '', value !== undefined);
        if (value !== undefined && words) quoted.set(name, { words, value: field.value });
        else quoted.delete(name);
        keep();
        drawSources();
    };

    const setDefault = (field, value) => {
        field.dataset.default = value;
        if (filled.get(field.name) !== '') return;

        put(field, value, false);
        keep();
    };

    return { filled, fill, putBack, setDefault };
};
