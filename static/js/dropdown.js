// A choice of one among a list, drawn in the application's look in place of the browser's own:
// a button saying what is chosen, and below it a list with the chosen one ticked.
//
// Written as a plain <select data-dropdown> in its form, which this draws over. The select stays
// in the form, out of sight, so the form sends its value as it would without this script, and
// everything that listens to the select still hears it: choosing an option sets the select and
// fires "change" on it. An option with data-add is an action under the list (making a seller
// the list does not have yet), drawn apart from the options; choosing it fires "change" too, for
// whatever opens the action to read. An option hidden is left out of the list, so a script can
// narrow it, as the seller form narrows the tax offices to the home address's. A change made to
// the select from a script is drawn once it fires "change" or "input", and a form's reset is
// drawn as it happens.
//
// From the keyboard it is the select it stands in for: the arrows open the list and move through
// it, a letter moves to the next option starting with it, Enter or Space chooses, and Escape, or
// leaving the list, closes it with the focus back on the button.
//
// A list too long to look through, such as every tax office or every country, is searchable: a
// <select data-searchable>, or any with more than SEARCHED_FROM options. As it opens, its field
// turns into a search field, the choice made as its placeholder, taking the focus as it opens, and shows only the options with every word typed
// in their name, their note or their value. Typing a letter anywhere in the dropdown types it there,
// and Enter chooses the first option shown, or with nothing typed keeps what is chosen.
//
// A list too long to send with the page, such as the streets of a town, adds data-options, a URL its
// options are asked of as the list opens and as the search is typed: with the search as q and the
// values of the form's fields data-options-with names, it answers {"options": [...]}, each name both
// the value and what is shown, already searched. The select holds only what is chosen until then, so
// the form sends it however the list is answered, and a value the answer does not hold stays. With
// data-typed, what is typed can be chosen as it is, from a row under the answer, where no option is it.
(() => {
    // How many options a list holds at most before it gets a search field of its own.
    const SEARCHED_FROM = 10;

    // Lucide's chevron-down, check and plus (lucide-static 1.75.0, ISC).
    const svg = (classes, paths) =>
        `<svg class="${classes}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" ` +
        `stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${paths}</svg>`;
    const CHEVRON = svg('h-4 w-4 shrink-0 text-faint', '<path d="m6 9 6 6 6-6"/>');
    const CHECK = svg('dropdown-check', '<path d="M20 6 9 17l-5-5"/>');
    const PLUS = svg('h-4 w-4 shrink-0 text-faint', '<path d="M5 12h14"/><path d="M12 5v14"/>');

    let drawn = 0;

    const escaped = text => {
        const node = document.createElement('div');
        node.textContent = text;
        return node.innerHTML.replaceAll('"', '&quot;');
    };

    const partsOf = dropdown => ({
        select: dropdown.querySelector('select'),
        button: dropdown.querySelector('[aria-haspopup="listbox"]'),
        list: dropdown.querySelector('.dropdown-list'),
    });

    // The rows the arrows move through: the options that can be chosen and are shown, then the actions.
    const rowsOf = dropdown => [...partsOf(dropdown).list.querySelectorAll('[data-index]:not(:disabled, [hidden])')];

    // Text as a search compares it: in lower case and without its accents, so "lodz" finds Łódź.
    const folded = text =>
        text
            .toLowerCase()
            .normalize('NFD')
            .replace(/\p{M}/gu, '')
            .replaceAll('ł', 'l');

    // Shows only the options with every word of the search in them, from the top of the list, and
    // says so where none has.
    const filter = dropdown => {
        const { select, list } = partsOf(dropdown);
        const search = dropdown.querySelector('[data-search]');
        if (!search) return;
        if (select.dataset.options) {
            ask(dropdown);
            return;
        }

        const words = folded(search.value).split(/\s+/).filter(Boolean);
        let shown = 0;
        for (const row of list.querySelectorAll('[role=option]')) {
            const option = select.options[Number(row.dataset.index)];
            const text = folded(`${option.textContent} ${option.dataset.note || ''} ${option.value}`);
            row.hidden = !words.every(word => text.includes(word));
            if (!row.hidden) shown += 1;
        }
        list.querySelector('[data-no-match]').hidden = shown > 0;
        list.scrollTop = 0;
    };

    // A list with data-options asks for its options a moment after the search last changed, or at once
    // as it opens, and shows only the answer to its latest asking. Until then the options it shows
    // answer something else, such as the powiats of the województwo chosen before, so none of them
    // can be chosen; options that answer this very search already are kept as they are, unasked.
    // An Enter pressed for another search is forgotten.
    const ask = dropdown => {
        const { select, list } = partsOf(dropdown);
        const search = dropdown.querySelector('[data-search]');
        const query = new URLSearchParams({ q: search.value.trim() });
        const narrowing = (select.dataset.optionsWith || '').split(/\s+/).filter(Boolean);
        for (const name of narrowing) query.set(name, select.form.elements.namedItem(name)?.value || '');
        const asked = query.toString();
        dropdown.asked = asked;
        dropdown.enterWaiting = null;
        for (const row of list.querySelectorAll('[role=option]')) {
            row.disabled = asked !== dropdown.answered || select.options[Number(row.dataset.index)].disabled;
        }
        clearTimeout(dropdown.asking);
        if (asked === dropdown.answered) return;

        dropdown.asking = setTimeout(
            async () => {
                let names;
                try {
                    const response = await fetch(`${select.dataset.options}?${asked}`, { headers: { Accept: 'application/json' } });
                    names = (await response.json()).options;
                } catch {
                    // No answer to read, such as a lost session's login page: the list stays as it is.
                    return;
                }
                if (dropdown.asked !== asked || list.hidden) return;
                dropdown.answered = asked;

                // Where a field it is narrowed by is empty, the list says to choose that first.
                const missing = narrowing.map(name => select.form.elements.namedItem(name)).find(field => !field?.value);
                offer(dropdown, names, search.value, missing?.labels?.[0]);
            },
            search.value ? 150 : 0,
        );
    };

    // The answer as the select's options, after its None and with what is chosen kept: where the answer
    // does not hold it, first, and hidden while a search is typed. With data-typed, a row for what is
    // typed follows, where it is none of them. Enter pressed for this search before the answer came,
    // with the list open since, chooses from it.
    const offer = (dropdown, names, typed, missing) => {
        const { select, list } = partsOf(dropdown);
        const chosen = select.value;
        const initial = [...select.options].find(option => option.defaultSelected)?.value;
        const text = typed.trim().replace(/\s+/g, ' ');
        for (const option of [...select.options]) {
            if (option.value) option.remove();
        }
        if (chosen && !names.includes(chosen)) {
            const kept = new Option(chosen, chosen, chosen === initial, true);
            kept.hidden = Boolean(text);
            select.add(kept);
        }
        for (const name of names) select.add(new Option(name, name, name === initial, name === chosen));
        if ('typed' in select.dataset && text && text !== chosen && !names.includes(text)) {
            const own = new Option(text, text);
            own.dataset.note = 'Not in the list';
            select.add(own);
        }
        if (!select.options[0].value) select.options[0].hidden = Boolean(text);

        drawList(dropdown);
        const noMatch = list.querySelector('[data-no-match]');
        const before = missing && !text;
        noMatch.textContent = before ? `Choose the ${wordsOf(missing).toLowerCase()} first` : 'No matches';
        noMatch.hidden = !before && rowsOf(dropdown).some(row => row.matches('[role=option]'));
        list.scrollTop = 0;
        place(dropdown);

        if (dropdown.enterWaiting === dropdown.answered) {
            dropdown.enterWaiting = null;
            const first = rowsOf(dropdown)[0];
            if (first) choose(dropdown, first);
        }
    };

    // What a label says, leaving out the select it may hold, what is hidden from a screen reader,
    // such as the star marking a field that has to be filled in, and a glossary term's panel.
    const wordsOf = node =>
        [...node.childNodes]
            .map(child => {
                if (child.nodeType === Node.TEXT_NODE) return child.textContent;
                if (child.nodeType !== Node.ELEMENT_NODE || child.matches('select, [aria-hidden="true"], .term-panel')) return '';
                return wordsOf(child);
            })
            .join(' ')
            .replace(/\s+/g, ' ')
            .trim();

    // A required select's first option with no value is its prompt, such as "Choose a country"
    // (HTML's placeholder label option): what the button says, greyed, while nothing is chosen,
    // and not a choice in the list.
    const isPrompt = (select, option) => select.required && option.index === 0 && option.value === '';

    // What the button says and whether it can be pressed, read from the select as it stands.
    const showChoice = dropdown => {
        const { select, button } = partsOf(dropdown);
        const chosen = select.selectedOptions[0];
        const label = button.querySelector('[data-dropdown-label]');
        label.innerHTML = chosen ? labelOf(chosen) : '';
        label.classList.toggle('text-subtle', Boolean(chosen) && isPrompt(select, chosen));
        button.disabled = select.disabled;
        // A select the server refused is outlined, and its message read, on the button.
        for (const name of ['aria-invalid', 'aria-describedby']) {
            if (select.hasAttribute(name)) button.setAttribute(name, select.getAttribute(name));
            else button.removeAttribute(name);
        }
    };

    // An option's words as the button and the list show them. An option's data-money is the amount
    // its words end with, such as an invoice's total, drawn in the figures' font.
    const labelOf = option => {
        const words = option.textContent.trim();
        const money = option.dataset.money;
        if (!money || !words.endsWith(money)) return escaped(words);
        return `${escaped(words.slice(0, -money.length))}<span class="money">${escaped(money)}</span>`;
    };

    // The list is drawn afresh each time it opens, so options a script added since are in it.
    // The actions stand under the listbox, which may hold only options.
    const drawList = dropdown => {
        const { select, list } = partsOf(dropdown);
        const options = [];
        const actions = [];
        [...select.options].forEach((option, index) => {
            if (isPrompt(select, option) || option.hidden) return;

            const label = labelOf(option);
            if (option.hasAttribute('data-add')) {
                actions.push(
                    `<button type="button" class="dropdown-action" tabindex="-1" data-index="${index}">${PLUS}<span>${label}</span></button>`,
                );
                return;
            }
            // An option's data-note is a line under its name, such as what it covers.
            const text = option.dataset.note
                ? `<span><span class="block">${label}</span><span class="block text-xs text-subtle">${escaped(option.dataset.note)}</span></span>`
                : `<span>${label}</span>`;
            options.push(
                `<button type="button" role="option" class="dropdown-option" tabindex="-1" data-index="${index}" ` +
                    `aria-selected="${option.selected}"${option.disabled ? ' disabled' : ''}>${text}${CHECK}</button>`,
            );
        });
        list.querySelector('[role=listbox]').innerHTML = options.join('');
        list.querySelector('[data-actions]').innerHTML = actions.join('');
    };

    // A dialog scrolls, and so cuts off what runs past its edge, as does a table scrolling sideways
    // (marked data-clips). In one the list is placed over the page against its button instead, as
    // the browser's own select is: below it, or above it where there is more room there, and no
    // taller or wider than the room it has.
    const CLIPS = 'dialog, [data-clips]';
    const place = dropdown => {
        const { button, list } = partsOf(dropdown);
        if (!dropdown.closest(CLIPS)) return;

        // Fixed before anything is measured: standing in the dialog even for a moment, a long
        // list could bring on the dialog's scrollbar and narrow the field it is measured against.
        list.style.position = 'fixed';
        const field = button.getBoundingClientRect();

        // The stylesheet's height, width and gap, read with this function's own left out.
        Object.assign(list.style, { minWidth: `${field.width}px`, maxHeight: '', maxWidth: '', margin: '' });
        const style = getComputedStyle(list);
        const tallest = parseFloat(style.maxHeight);
        const widest = parseFloat(style.maxWidth);
        const gap = parseFloat(style.marginTop);

        // The room is what can be seen, which on a pinch-zoomed phone is less than the page.
        const view = window.visualViewport;
        const below = view.offsetTop + view.height - field.bottom - 2 * gap;
        const above = field.top - view.offsetTop - 2 * gap;
        const up = Math.min(list.scrollHeight, tallest) > below && above > below;
        Object.assign(list.style, {
            margin: '0',
            left: `${field.left}px`,
            maxWidth: `${Math.min(widest, view.offsetLeft + view.width - field.left - gap)}px`,
            maxHeight: `${Math.min(tallest, up ? above : below)}px`,
        });
        list.style.top = `${up ? field.top - gap - list.offsetHeight : field.bottom + gap}px`;
    };

    // Opened with the chosen option in view and, from the keyboard, focused; or the first that can
    // be chosen, where the chosen one cannot be or is the prompt. A list with a search opens with the
    // search empty and focused instead, however it was opened.
    const setOpen = (dropdown, open, { focus = false } = {}) => {
        const { button, list } = partsOf(dropdown);
        const search = dropdown.querySelector('[data-search]');
        dropdown.enterWaiting = null;
        if (open) drawList(dropdown);
        if (open && search) {
            // A form hiding a part disables the fields in it, and the closed list is one such part.
            // The search has no name, so the form never sends it.
            search.disabled = false;
            search.value = '';
            filter(dropdown);
        }
        list.hidden = !open;
        button.setAttribute('aria-expanded', String(open));
        if (search) {
            search.hidden = !open;
            search.placeholder = button.textContent.trim() || 'Search';
        }
        if (!open) return;

        place(dropdown);
        // A list placed over the page stays where it was placed: scrolling the dialog or the table
        // to the search field would close it.
        if (search) search.focus({ preventScroll: list.style.position === 'fixed' });

        const chosen = list.querySelector('[aria-selected="true"]:not(:disabled)') || rowsOf(dropdown)[0];
        if (!chosen) return;

        chosen.scrollIntoView({ block: 'nearest' });
        if (focus && !search) chosen.focus();
    };

    // Closed with the focus back on its button where the focus was in the list, so the keyboard
    // carries on from the field rather than from the top of the page.
    const close = dropdown => {
        const { button, list } = partsOf(dropdown);
        if (list.hidden) return;

        const hadFocus = dropdown.contains(document.activeElement) && document.activeElement !== button;
        setOpen(dropdown, false);
        if (hadFocus) button.focus();
    };

    // Whether any list was open to close.
    const closeAll = except => {
        let closed = false;
        for (const dropdown of document.querySelectorAll('[data-dropdown-drawn]')) {
            if (dropdown === except || partsOf(dropdown).list.hidden) continue;

            close(dropdown);
            closed = true;
        }
        return closed;
    };

    // A row disabled is not chosen, even where a press on what it holds reaches the page.
    const choose = (dropdown, row) => {
        if (row.disabled) return;
        const { select, button } = partsOf(dropdown);
        select.selectedIndex = Number(row.dataset.index);
        setOpen(dropdown, false);
        button.focus();
        select.dispatchEvent(new Event('change', { bubbles: true }));
    };

    const draw = select => {
        drawn += 1;
        const listId = `dropdown-list-${drawn}`;
        if (select.options.length > SEARCHED_FROM) select.setAttribute('data-searchable', '');
        const dropdown = document.createElement('div');
        dropdown.className = `relative ${select.classList.contains('w-full') ? 'w-full' : ''}`;
        dropdown.dataset.dropdownDrawn = '';

        // Named by the select's label, a press on which moves to the button, and saying what is
        // chosen after its name, as the select it stands in for does.
        const label = select.labels?.[0];
        const name = label ? wordsOf(label) : select.getAttribute('aria-label') || '';

        // A select drawn as a button, a choice made beside the buttons it is for rather than in a
        // form, stays one.
        const buttonClass = select.classList.contains('btn')
            ? 'btn btn-secondary flex items-center gap-2'
            : 'field dropdown-field w-full';

        dropdown.innerHTML =
            `<span id="${listId}-name" hidden>${escaped(name)}</span>` +
            `<button type="button" class="${buttonClass}" aria-haspopup="listbox" aria-expanded="false" ` +
            `aria-controls="${listId}" aria-labelledby="${listId}-name ${listId}-value">` +
            `<span id="${listId}-value" data-dropdown-label class="truncate"></span>${CHEVRON}</button>` +
            (select.hasAttribute('data-searchable')
                ? '<input type="search" data-search hidden class="field dropdown-search" placeholder="Search" ' +
                  `aria-label="Search" aria-controls="${listId}-options" autocomplete="off" spellcheck="false">`
                : '') +
            `<div hidden class="dropdown-list" id="${listId}">` +
            (select.hasAttribute('data-searchable') ? '<p data-no-match hidden class="px-3 py-2 text-sm text-subtle">No matches</p>' : '') +
            `<div role="listbox" id="${listId}-options" aria-labelledby="${listId}-name"></div>` +
            '<div data-actions></div></div>';

        select.replaceWith(dropdown);
        dropdown.prepend(select);
        select.classList.add('sr-only');
        select.tabIndex = -1;
        select.setAttribute('aria-hidden', 'true');
        // The label's own press would go on to focus the select hidden under the button. A press on
        // a glossary term in it only opens the term.
        if (label) {
            label.addEventListener('click', event => {
                if (event.target.closest('.term')) return;

                event.preventDefault();
                partsOf(dropdown).button.focus();
            });
        }

        // Refused by the browser as required and empty: the button is what can be pressed.
        select.addEventListener('invalid', () => partsOf(dropdown).button.focus());
        select.addEventListener('change', () => showChoice(dropdown));
        select.addEventListener('input', () => showChoice(dropdown));
        dropdown.querySelector('[data-search]')?.addEventListener('input', () => filter(dropdown));
        new MutationObserver(() => showChoice(dropdown)).observe(select, { attributes: true, attributeFilter: ['disabled', 'aria-invalid', 'aria-describedby'] });

        // Tabbing out of the list closes it. Focus going nowhere is a press on something that
        // takes none, which the click below deals with: Safari and Firefox on a Mac do not focus a
        // button pressed with the pointer, so an option being chosen would close its list first.
        dropdown.addEventListener('focusout', event => {
            if (event.relatedTarget && !dropdown.contains(event.relatedTarget)) setOpen(dropdown, false);
        });
        showChoice(dropdown);
    };

    // What is swapped in may be the select itself, which a search of what it holds would miss. A
    // select already in a dropdown is drawn: markup is swapped in around a dropdown, such as the
    // field holding it, never into one.
    const drawAll = root => {
        const selects = root.matches?.('select[data-dropdown]') ? [root] : root.querySelectorAll('select[data-dropdown]');
        for (const select of selects) {
            if (!select.parentElement.matches('[data-dropdown-drawn]')) draw(select);
        }
    };

    // For the script of a page that adds a select to it.
    window.dropdown = { drawAll };

    drawAll(document);
    // Markup htmx swaps in, such as a dialog's contents fetched as it opens.
    document.addEventListener('htmx:load', event => drawAll(event.detail.elt));

    // A form's reset puts its selects back without a word, once the event has run its course.
    document.addEventListener('reset', event => {
        setTimeout(() => {
            for (const dropdown of event.target.querySelectorAll('[data-dropdown-drawn]')) showChoice(dropdown);
        });
    });

    // Coming back to a page through the browser's history, the browser may load it again and put back
    // what its fields held, saying nothing. It has done so by "pageshow", on which the scripts that
    // follow a select read it again too.
    window.addEventListener('pageshow', () => {
        for (const dropdown of document.querySelectorAll('[data-dropdown-drawn]')) showChoice(dropdown);
    });

    // A list placed over the page closes as the dialog or the table holding it scrolls, as the
    // browser's own select does, rather than stand apart from its button. It is placed again as the
    // page scrolls, or as what can be seen of it moves or changes size: a phone scrolls the page
    // to keep a focused search field above its keyboard, which would otherwise close the list as
    // it opens.
    const placedOver = () => document.querySelectorAll(`:is(${CLIPS}) [data-dropdown-drawn]`);
    const placeOpen = () => {
        for (const dropdown of placedOver()) {
            if (!partsOf(dropdown).list.hidden) place(dropdown);
        }
    };
    document.addEventListener(
        'scroll',
        event => {
            if (event.target === document) {
                placeOpen();
                return;
            }
            if (event.target.closest?.('.dropdown-list')) return;
            for (const dropdown of placedOver()) {
                if (event.target.contains?.(dropdown)) close(dropdown);
            }
        },
        true,
    );
    window.visualViewport.addEventListener('resize', placeOpen);
    window.visualViewport.addEventListener('scroll', placeOpen);

    document.addEventListener('click', event => {
        const dropdown = event.target.closest('[data-dropdown-drawn]');
        closeAll(dropdown);
        if (!dropdown) return;

        const { button, list } = partsOf(dropdown);
        if (event.target.closest('[aria-haspopup="listbox"]') === button) {
            setOpen(dropdown, list.hidden, { focus: event.detail === 0 });
            return;
        }

        const row = event.target.closest('[data-index]');
        if (row) choose(dropdown, row);
    });

    document.addEventListener('keydown', event => {
        const dropdown = event.target.closest?.('[data-dropdown-drawn]');
        // Escape closes an open list and nothing else, such as the dialog the list is in.
        if (event.key === 'Escape') {
            if (closeAll(null)) event.preventDefault();
            return;
        }
        if (!dropdown) return;

        const { button, list } = partsOf(dropdown);
        const onButton = event.target === button;
        const search = dropdown.querySelector('[data-search]');
        const onSearch = event.target === search;
        const typed = event.key.length === 1 && /\S/.test(event.key) && !event.ctrlKey && !event.metaKey && !event.altKey;

        // A letter typed on the button or an option is typed into the search, opening the list.
        if (search && typed && !onSearch) {
            event.preventDefault();
            if (list.hidden) setOpen(dropdown, true);
            search.focus();
            search.value += event.key;
            filter(dropdown);
            return;
        }
        // Enter in the search chooses the first option shown, with nothing typed keeps the choice, and
        // with nothing shown leaves the search as typed to be corrected. Pressed in a form, it would
        // otherwise send it.
        if (onSearch && event.key === 'Enter') {
            event.preventDefault();
            if (search.value.trim() && dropdown.asked !== dropdown.answered) {
                dropdown.enterWaiting = dropdown.asked;
                return;
            }
            const first = rowsOf(dropdown)[0];
            if (!search.value.trim()) close(dropdown);
            else if (first) choose(dropdown, first);
            return;
        }
        // Down from an empty search goes to the option chosen, as opening the list from the keyboard does.
        if (onSearch && event.key === 'ArrowDown' && !search.value.trim()) {
            event.preventDefault();
            (list.querySelector('[aria-selected="true"]:not(:disabled)') || rowsOf(dropdown)[0])?.focus();
            return;
        }

        if (onButton && ['ArrowDown', 'ArrowUp'].includes(event.key)) {
            event.preventDefault();
            setOpen(dropdown, true, { focus: true });
            return;
        }
        if (onButton || list.hidden) return;

        const rows = rowsOf(dropdown);
        const at = rows.indexOf(document.activeElement);

        if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
            event.preventDefault();
            const step = event.key === 'ArrowDown' ? 1 : -1;
            // Up from the first option goes back to the search above it.
            if (search && at <= 0 && step < 0) {
                search.focus();
                return;
            }
            rows[Math.min(Math.max(at + step, 0), rows.length - 1)]?.focus();
            return;
        }
        if (!onSearch && (event.key === 'Home' || event.key === 'End')) {
            event.preventDefault();
            (event.key === 'Home' ? rows[0] : rows.at(-1))?.focus();
            return;
        }

        // A letter moves to the next option starting with it, as in the browser's own select.
        if (typed && !search) {
            const letter = event.key.toLowerCase();
            const after = [...rows.slice(at + 1), ...rows.slice(0, at + 1)];
            after.find(row => row.textContent.trim().toLowerCase().startsWith(letter))?.focus();
        }
    });
})();
