// The setup wizard (wad/setup.html): one form, shown a page at a time, sent once at Create.
//
// A page is a [data-page] block, in the order they stand, with the step of the list beside it it
// belongs to (data-step). Continue checks the page's fields with the browser's own
// constraints, each refused field drawn as the server draws one, and opens the next page; Back
// opens the one before. The list marks the steps before the page done, and the page's own as the
// one in hand.
//
// In Poland what follows the NIP (data-after-lookup) shows once Find my business has been used,
// filled where it found the business, or once Continue is selected without it. A business found
// in CEIDG is a JDG, CEIDG holding only businesses run by a person, so the JDG question
// (data-jdg-question) is asked only while no lookup has found it (#ceidg_found, sent with the form
// so a form the server refused still knows). Another NIP typed asks it again. What the register
// says of the business found is kept as #ceidg_status: a suspended business has Taxes answered No,
// which a note there says to keep unless the first month is after it resumes, and a closed one is
// refused on Continue. Check shows any status but Active.
//
// The steps a business goes through follow from its answers: Taxes is a Polish JDG's that
// invoices, About you and ZUS that JDG's while it keeps its taxes here, and a step its answers
// leave out is left out of the list, the pages, Check and what is sent.
//
// Set up later, on a step that has it (data-skippable), leaves the step out and opens the next
// page: its fields are disabled, so they are neither checked nor sent, and its `later` input is
// sent in their place. Leaving the client out leaves the contract out with it. Continue on an About
// you holding nothing typed in sets it up later the same way. Check sums up what each step holds,
// and for a step left out says so, with Set up now back to it.
//
// What only applies to some businesses is disabled where it does not, as on the seller form: a
// NIP and its lookup in Poland (data-polish), other tax numbers elsewhere (data-abroad), what
// issuing invoices needs while invoicing is on (data-invoicing), who a JDG's owner is
// (data-jdg-only), what keeping its taxes here asks (data-taxes) and which job or pension insures
// the owner too (data-insured). A form the server refused comes back with the first page holding an
// error open, and the box at its head lists only what is still wrong as the pages are gone
// through. Invoicing turned off for a JDG says what it takes with it
// (data-jdg-without-invoicing). The unit's part is static/js/tracking.js's, the NIP's lookup
// static/js/seller-lookup.js's, what the taxpayer's fields ask of each other
// static/js/taxpayer.js's, and filling in from a contract's PDF static/js/setup-pdf.js's.
(() => {
    const form = document.getElementById('setup');
    if (!form) return;

    const byId = id => document.getElementById(id);
    const blocks = [...form.querySelectorAll('[data-page]')];
    const country = byId('country');
    const invoicing = byId('invoicing_enabled');
    const later = new Set([...form.querySelectorAll('input[name="later"]:not(:disabled)')].map(input => input.value));
    const polish = () => country.value === 'PL';
    const jdg = () => polish() && byId('jdg').value === 'yes';
    const found = byId('ceidg_found');
    const ceidgStatus = byId('ceidg_status');
    const afterLookup = form.querySelector('[data-after-lookup]');
    const lookedUp = () => afterLookup.hasAttribute('data-shown');
    const taxes = () => jdg() && invoicing.checked && byId('taxes_enabled').value === '1';

    // Whether a business's answers ask a step at all.
    const asked = step => {
        if (step === 'taxes') return jdg() && invoicing.checked;
        if (step === 'about-you' || step === 'zus') return taxes();
        return true;
    };
    const leftOut = step => later.has(step) || !asked(step);

    // The pages, those of a step left out or set up later left out.
    const pages = () => blocks.filter(block => !leftOut(block.dataset.step));
    let current = blocks[0];
    const index = () => pages().indexOf(current);

    // Each kind of block that applies only to some businesses, and whether it applies.
    const applies = {
        '[data-polish]': polish,
        '[data-abroad]': () => !polish(),
        '[data-invoicing]': () => invoicing.checked,
        '[data-jdg-only]': jdg,
        '[data-jdg-question]': () => polish() && found.value !== '1',
        '[data-after-lookup]': () => !polish() || lookedUp(),
        '[data-taxes]': taxes,
        '[data-insured]': () => byId('insured').checked,
        '[data-jdg-without-invoicing]': () => jdg() && !invoicing.checked,
        '[data-suspended]': () => ceidgStatus.value === 'suspended' && byId('taxes_enabled').value === '1',
    };
    const away = `:is(${Object.keys(applies).join(', ')})[hidden]`;

    // Outside Poland there is no NIP, and the business's name stands beside the country in its
    // place; in Poland it goes back to the details, beside the REGON.
    const nameCell = byId('name').parentElement;
    const nameHome = [nameCell.parentElement, nameCell.nextElementSibling];
    const countryRow = form.querySelector('[data-country-row]');
    const placeName = () => {
        const beside = !polish();
        if (beside) countryRow.append(nameCell);
        else nameHome[0].insertBefore(nameCell, nameHome[1]);
        nameCell.classList.toggle('md:col-span-3', beside);
        nameCell.classList.toggle('md:col-start-3', beside);
    };

    // What Find my business put into Business, from a business it found, shows as text under its
    // label: it is the register's, and is changed on the seller's page. Its field stays in the form,
    // out of sight but sent. A field the register had nothing for, one typed before the lookup and
    // kept, and one the server refused stay fields to type into. Another NIP typed makes them all
    // fields again.
    const fromRegister = ['name', 'regon', 'first_name', 'last_name', 'address', 'business_started_on'].map(byId);
    const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
    // As the server writes a date in running text (docs/design.md, Dates): the year only where it is
    // not this one, which is the server's today (data-this-year), not the browser's; with it always
    // where `withYear`.
    const thisYear = Number(form.dataset.thisYear);
    const date = (value, withYear = false) => {
        const [year, month, day] = value.split('-').map(Number);
        if (!day) return value;
        return `${day} ${MONTHS[month - 1]}${withYear || year !== thisYear ? ` ${year}` : ''}`;
    };
    // A term running into another year gives both ends their year, or it reads as running backwards.
    const term = (start, end) => {
        const crosses = start.slice(0, 4) !== end.slice(0, 4);
        return `${date(start, crosses)} to ${date(end, crosses)}`;
    };
    const filledByLookup = () => {
        try {
            return JSON.parse(byId('ceidg-filled')?.value || '{}');
        } catch {
            return {};
        }
    };
    const asWritten = field => (field.type === 'date' ? date(field.value.trim(), true) : field.value.trim());
    const showRegister = () => {
        const filled = filledByLookup();
        for (const field of fromRegister) {
            const asText =
                polish() && found.value === '1' && Boolean(field.value.trim()) && filled[field.name] === field.value &&
                field.getAttribute('aria-invalid') !== 'true';
            let text = field.parentElement.querySelector(':scope > [data-register-text]');
            if (!text) {
                text = document.createElement('p');
                text.className = 'text-sm text-ink whitespace-pre-line';
                text.dataset.registerText = '';
                field.after(text);
            }
            field.hidden = asText;
            text.hidden = !asText;
            text.textContent = asText ? asWritten(field) : '';
            for (const mark of field.parentElement.querySelectorAll(':scope > .field-head [aria-hidden="true"].text-red-600')) {
                mark.hidden = asText;
            }
        }
    };

    const sync = () => {
        placeName();
        showRegister();
        for (const [selector, test] of Object.entries(applies)) {
            for (const block of form.querySelectorAll(selector)) block.hidden = !test();
        }
        for (const field of form.querySelectorAll('[data-page] :is(input, select, textarea)')) {
            field.disabled = leftOut(field.closest('[data-page]').dataset.step) || field.closest(away) !== null;
        }
        for (const input of form.querySelectorAll('input[name="later"]')) input.disabled = !later.has(input.value);
    };

    // A month as the first month's dropdown names it: June 2025.
    const firstMonth = byId('first_month_month');
    const monthNamed = (year, month) => `${firstMonth.options[month - 1].textContent.trim()} ${year}`;
    // As the server writes money: grouped in threes by a thin space, two decimals.
    // A figure the server would refuse (`figures.FIGURE`), such as 1e3, is shown as typed.
    const money = value => {
        if (!/^-?(?:\d+(?:\.\d*)?|\.\d+)$/.test(value.trim())) return value;
        const number = Number(value);
        if (!Number.isFinite(number)) return value;
        const [whole, cents] = number.toFixed(2).split('.');
        return `${whole.replace(/\B(?=(\d{3})+(?!\d))/g, '\u2009')}.${cents}`;
    };
    // What a field holds as the reader chose it, a dropdown's option by its name; nothing for a
    // field that is not sent.
    const shown = name => {
        const field = form.elements.namedItem(name);
        if (!field || field.disabled) return '';
        if (field.tagName === 'SELECT') return field.value ? field.selectedOptions[0].textContent.trim() : '';
        return field.value.trim();
    };
    const inHours = () => shown('unit') === 'hour';
    const untracked = () => shown('unit') === 'none';
    // Whose tax number, typed before that was chosen, is hidden and not kept.
    const privateBuyer = () => shown('buyer-type') === 'private';
    const ticked = id => !byId(id).disabled && byId(id).checked;
    // The parts given, parted by sep: a part holding nothing is left out.
    const joined = (sep, ...parts) => parts.filter(Boolean).join(sep);
    // The rows of Check that are not one field as it is typed.
    const workedOut = {
        jdg: () => (polish() ? (jdg() ? 'Yes' : 'No') : ''),
        owner: () => joined(' ', shown('first_name'), shown('last_name')),
        started: () => date(shown('business_started_on')),
        status: () => {
            if (!polish() || found.value !== '1' || ceidgStatus.value === 'active') return '';
            return byId('ceidg-status')?.querySelector('.chip').textContent ?? '';
        },
        invoicing: () => (invoicing.checked ? 'On' : 'Off'),
        taxes: () => (taxes() ? 'On' : 'Off'),
        tax_form: () => (taxes() ? 'Ryczałt' : ''),
        first_month: () => (taxes() ? `${shown('first_month_month')} ${shown('first_month_year')}` : ''),
        date_of_birth: () => date(shown('date_of_birth')),
        home: () => {
            const street = joined(' ', shown('residence_street'), joined('/', shown('residence_building'), shown('residence_unit')));
            const town = joined(' ', shown('residence_postcode'), shown('residence_town'));
            return joined('\n', street, town);
        },
        reliefs: () => {
            if (byId('ulga_na_start').disabled) return '';
            const elected = [ticked('ulga_na_start') && 'Ulga na start', ticked('preferential_contributions') && 'Preferencyjne składki'];
            return elected.filter(Boolean).join(', ') || 'None';
        },
        chorobowe: () => (byId('chorobowe').disabled ? '' : shown('chorobowe') ? 'Yes' : 'No'),
        insured_elsewhere: () => {
            const by = shown('insured_elsewhere');
            const [first, last] = [shown('insured_elsewhere_from'), shown('insured_elsewhere_until')];
            return by && joined('\n', by, last ? term(first, last) : `From ${date(first)}`);
        },
        ksef_token: () => (byId('ksef_token').disabled ? '' : shown('ksef_token') ? 'Added' : 'Not added'),
        'buyer-type': () => (privateBuyer() ? 'Private person' : 'Business'),
        'buyer-tax_id': () => (privateBuyer() ? '' : shown('buyer-tax_id')),
        term: () => term(shown('start_date'), shown('end_date')),
        untracked: () => (untracked() ? 'Not tracked' : ''),
        cap: () => {
            if (untracked()) return '';
            const cap = shown(inHours() ? 'max_hours_per_month' : 'max_working_days');
            return cap && `${cap} ${inHours() ? 'hours a month' : 'days a year'}`;
        },
        rate: () => {
            if (untracked()) return '';
            const rate = shown('rate');
            return rate && joined(' ', shown('currency'), money(rate), inHours() ? 'an hour' : 'a day');
        },
        untracked_currency: () => (untracked() ? shown('currency') : ''),
    };

    // What Check says of the contract's PDF, where the wizard has no field for it. A contract not
    // tracked has none for it either.
    let contractNote = '';
    const showContractNote = () => {
        const note = byId('contract-note');
        if (!note) return;

        note.textContent = contractNote;
        note.hidden = !contractNote || later.has('contract') || untracked();
    };

    // Check: each step's section as what its fields hold, a row left out where its field holds
    // nothing; a step set up later says so instead.
    const sumUp = () => {
        showContractNote();
        for (const value of form.querySelectorAll('[data-shows]')) {
            const key = value.dataset.shows;
            const text = key in workedOut ? workedOut[key]() : shown(key);
            value.textContent = text;
            value.closest('[data-row]').hidden = !text;
        }
        for (const section of form.querySelectorAll('[data-summary]')) {
            section.hidden = !asked(section.dataset.summary);
            const skipped = later.has(section.dataset.summary);
            section.querySelector('dl').hidden = skipped;
            section.querySelector('[data-later-note]').hidden = !skipped;
            section.querySelector('[data-edits]').hidden = skipped;
            section.querySelector('[data-sets-up]').hidden = !skipped;
        }
    };

    const buttons = {
        back: form.querySelector('[data-back]'),
        next: form.querySelector('[data-continue]'),
        later: form.querySelector('[data-skips]'),
        create: form.querySelector('[data-create]'),
    };

    // A sole trader's business is often registered at home, so About you asks whether the home
    // address is the business's (#home_is_business, on until turned off). While it is, the home
    // address is taken from the business's, two rows as the Business step holds it ("ul. Polna
    // 12/4", "02-001 Warszawa"), a place with no streets addressed by its own name and number, and
    // its fields are out of sight but sent. The number is the street row's last word, the unit what
    // follows its last "/"; where Find my business put the address in, the building and unit are
    // the register's own (#address_building, #address_unit), a building such as 12/14 holding a "/"
    // of its own. The województwo, powiat and gmina are as far as the register settles them from the
    // town and street (`address_place`); one it cannot settle shows, to be chosen, and is chosen
    // again for another business's address. Taken again each time About you opens, so a business's
    // address changed since follows: the parts at once, the three once the register answers, with
    // Continue waiting for it. An answer for an address taken before the latest, or since the box
    // was turned off, is dropped. A business's address that cannot be read so turns it off. Off,
    // every field shows, holding what was taken.
    //
    // While the parts are out of sight, a województwo, powiat or gmina chosen again clears none of
    // them (static/js/taxpayer.js): they are the business's, whatever the three above them.
    const sameAddress = byId('home_is_business');
    const address = byId('address');
    const levels = ['residence_voivodeship', 'residence_county', 'residence_commune'];
    const homeParts = ['residence_town', 'residence_street', 'residence_building', 'residence_unit', 'residence_postcode'];
    const cellOf = id => byId(id).closest('[data-home-grid] > *');
    const showHome = shown => {
        for (const id of [...levels, ...homeParts]) cellOf(id).hidden = !shown.includes(id);
    };
    const put = (id, value) => {
        const field = byId(id);
        if (field.value === value) return;
        if (value && field.tagName === 'SELECT' && ![...field.options].some(option => option.value === value)) {
            field.add(new Option(value, value));
        }
        field.value = value;
        field.dispatchEvent(new Event('change', { bubbles: true }));
    };
    // The address the three were last settled or chosen for: as the page opens, the business's,
    // for which a form sent back holds them. Kept in the browser's history too, for a page loaded
    // again on coming back to it, whose fields may hold an address changed since.
    let takenFrom = history.state ? history.state.takenFrom : address.value;
    const takeFrom = value => {
        takenFrom = value;
        history.replaceState({ takenFrom }, '');
    };
    let lookup = new AbortController();
    let placed = Promise.resolve();
    const takeHome = () => {
        // A lookup still running is for an address taken before, or for the box turned off since.
        lookup.abort();
        lookup = new AbortController();
        const { signal } = lookup;
        const all = [...levels, ...homeParts];
        const off = () => {
            takeFrom(null);
            placed = Promise.resolve();
            showHome(all);
        };
        if (!sameAddress.checked) {
            off();
            return;
        }

        const [first = '', second = ''] = address.value.split('\n').map(row => row.trim());
        const place = second.match(/^(\d{2}-\d{3})\s+(.+)$/);
        const town = place ? place[2] : second;
        const registered = filledByLookup().address === address.value && Boolean(byId('address_building').value);
        const number = registered
            ? joined('/', byId('address_building').value, byId('address_unit').value)
            : (first.match(/\S*\d\S*$/)?.[0] ?? '');
        const parted = () => {
            const cut = number.lastIndexOf('/');
            return cut < 0 ? [number, ''] : [number.slice(0, cut), number.slice(cut + 1)];
        };
        const [building, unit] = registered ? [byId('address_building').value, byId('address_unit').value] : parted();
        const rest = number && first.endsWith(number) ? first.slice(0, -number.length) : '';
        const before = /\s$/.test(rest) ? rest.trim() : '';
        if (!town || !before) {
            sameAddress.checked = false;
            off();
            return;
        }
        const street = before === town ? '' : before.replace(/^ul\.?\s+/i, '');

        showHome([]);
        if (takenFrom !== address.value) {
            for (const id of levels) put(id, '');
        }
        takeFrom(address.value);
        put('residence_town', town);
        put('residence_street', street);
        put('residence_building', building);
        put('residence_unit', unit);
        put('residence_postcode', place ? place[1] : '');

        placed = (async () => {
            let settled = {};
            try {
                const url = new URL(form.dataset.placeUrl, location.href);
                url.search = new URLSearchParams({ town, street });
                const response = await fetch(url, { signal });
                if (response.ok) settled = (await response.json()).place;
            } catch {
                // Not settled: the three are left to be chosen.
            }
            if (signal.aborted) return;

            for (const id of levels) {
                if (settled[id]) put(id, settled[id]);
            }
            showHome(levels.filter(id => !settled[id]));
        })();
    };
    sameAddress.addEventListener('change', takeHome);

    // About you holds nothing typed in: no date of birth, PESEL or tax office, and a home address
    // that is the business's or empty. A date only partly typed holds no value, but was typed in.
    const blank = id => !byId(id).value.trim() && !byId(id).validity.badInput;
    const aboutYouEmpty = () =>
        ['date_of_birth', 'pesel', 'kod_urzedu'].every(blank) && (sameAddress.checked || [...levels, ...homeParts].every(blank));

    // Opening a page scrolls to the top and moves the focus to its title, so the keyboard and a
    // screen reader carry on from there. Redrawn as an answer changes, or opened as the page
    // opens, it stays where it is, as does the focus. Each page opened is a visit of its own: a
    // Continue still waiting from an earlier one is dropped, and the button it made busy is free
    // again.
    let visit = 0;
    const show = (page, { focus = true } = {}) => {
        current = page;
        visit += 1;
        feedback.idle(buttons.next);
        if (current.dataset.step === 'about-you') takeHome();
        for (const block of blocks) block.hidden = block !== page;
        // A card holding a page, Business, shows while the page does.
        for (const card of form.querySelectorAll('[data-card]:not([data-page])')) {
            card.hidden = card.querySelector('[data-page]').hidden;
        }

        const all = pages();
        const at = index();
        const step = current.dataset.step;
        const before = new Set(all.slice(0, at).map(each => each.dataset.step));
        for (const item of form.querySelectorAll('.steps > [data-step]')) {
            const name = item.dataset.step;
            const done = before.has(name) && name !== step;
            item.classList.toggle('step-done', done);
            item.classList.toggle('step-current', name === step);
            if (name === step) item.setAttribute('aria-current', 'step');
            else item.removeAttribute('aria-current');
            item.querySelector('[data-later]').hidden = !later.has(name);
            item.hidden = !asked(name);
        }

        const checking = step === 'check';
        buttons.back.hidden = at === 0;
        buttons.next.hidden = checking;
        buttons.create.hidden = !checking;
        buttons.later.hidden = !current.hasAttribute('data-skippable');
        recheck();
        if (checking) sumUp();
        if (!focus) return;
        window.scrollTo({ top: 0 });
        current.closest('[data-card]').querySelector('h2').focus({ preventScroll: true });
    };

    // What the server refused, by field, kept while the field and the fields its refusal follows
    // from hold what they held: some refusals the browser's own check cannot tell (a NIP of three
    // digits), and some follow from another field (an end date before the start). A field the box
    // at the form's head names is refused as it says, drawn as refused under it or not, as the home
    // address's building and unit are not; one drawn as refused, as the line under it says.
    const FOLLOWS = {
        end_date: ['start_date'],
        'buyer-tax_id': ['buyer-country', 'buyer-type-value'],
        currency: ['rate'],
        first_month_month: ['first_month_year', 'business_started_on'],
        date_of_birth: ['pesel'],
        kod_urzedu: ['residence_voivodeship'],
        residence_county: ['residence_voivodeship'],
        residence_commune: ['residence_voivodeship', 'residence_county'],
        zus_account: ['nip'],
        insured_elsewhere_until: ['insured_elsewhere_from'],
    };
    // A rate is nothing to follow from where Not tracked hides it.
    const heldAs = id => (id === 'rate' && untracked() ? '' : byId(id)?.value);
    const held = field => [field.id, ...(FOLLOWS[field.id] ?? [])].map(heldAs).join('\n');
    const errorSummary = document.querySelector('[data-error-summary]');
    const named = link => byId(link.getAttribute('href').slice(1));
    const refusedAs = new Map();
    for (const link of errorSummary?.querySelectorAll('[data-focuses]') ?? []) {
        const field = named(link);
        if (field) refusedAs.set(field, [held(field), link.textContent.trim()]);
    }
    for (const field of form.querySelectorAll('[aria-invalid="true"]')) {
        refusedAs.set(field, [held(field), byId(`${field.id}-error`)?.textContent.trim()]);
    }
    const pageOf = element => pages().find(page => page.contains(element));

    // What is wrong with a field: what the browser's own check says, or else what the server still
    // refuses there. Nothing where neither does. A closed business is refused at its NIP.
    const refusal = field => {
        if (field.willValidate && !field.validity.valid) return field.validationMessage;
        if (field.id === 'nip' && polish() && ceidgStatus.value === 'closed') return "A closed business can't be set up.";
        const [then, refused] = refusedAs.get(field) ?? [];
        return held(field) === then && refused;
    };

    // The box at the head of a form the server refused lists, each time a page opens or Continue
    // checks one, only what is still wrong, checked as Continue checks it, and goes once nothing
    // is. A message whose field is not read goes with it: one not sent, on a step left out or in a
    // part of its page the answers leave out, as the first month is with Taxes answered No, and a
    // cap in the unit not chosen. One naming no field there stays: there is nothing to check it
    // against. The box is read out as it changes, so only what has changed is written.
    const read = field => Boolean(pageOf(field)) && !field.disabled && !field.closest('[data-unit][hidden]');
    const recheck = () => {
        if (!errorSummary) return;
        for (const item of errorSummary.querySelectorAll('li')) {
            const link = item.querySelector('[data-focuses]');
            const field = named(link);
            if (!field) continue;
            const message = read(field) && refusal(field);
            item.toggleAttribute('hidden', !message);
            if (message && link.textContent !== message) link.textContent = message;
        }
        errorSummary.toggleAttribute('hidden', !errorSummary.querySelector('li:not([hidden])'));
    };

    // The browser's own check of what the page shows, and what the server still refuses there,
    // drawn as the server draws a field refused, in place of what the page drew before. A field out
    // of sight, such as the cap in the unit not chosen, is not the page's to check.
    const passes = page => {
        const refused = {};
        for (const field of page.querySelectorAll('input, select, textarea')) {
            if (!field.willValidate || field.closest('[hidden]')) continue;
            const message = refusal(field);
            if (message) refused[field.id] = message;
        }
        // ZUS asks its question until its answer, or the reliefs' boxes, settle the reliefs.
        if (page.dataset.step === 'zus' && !settled()) {
            refused['reliefs-excluded'] = 'Choose Yes or No.';
        }
        feedback.showFieldErrors(page, refused);
        recheck();
        return Object.keys(refused).length === 0;
    };

    // A closed business goes back to Business, refused there.
    const refuseClosed = () => {
        const business = pages().find(page => page.dataset.step === 'business');
        show(business);
        passes(business);
    };

    const move = by => {
        const all = pages();
        show(all[Math.min(Math.max(index() + by, 0), all.length - 1)]);
    };
    const open = step => {
        sync();
        show(pages().find(page => page.dataset.step === step));
    };

    // The page after a step set up later is the first one after it still asked.
    const setUpLater = () => {
        const from = blocks.indexOf(current);
        const step = current.dataset.step;
        later.add(step);
        if (step === 'client') later.add('contract');
        sync();
        show(pages().find(page => blocks.indexOf(page) > from));
    };

    // While a contract's PDF is read (setup-pdf.js), Continue and Set up later are busy, and the page stays
    // once it is, for what the notice there then says to be seen, and so that Check sums up all of it.
    let reading = false;
    const waits = button => {
        if (reading) feedback.busy(button);
        return reading;
    };

    // Continue on Business without a lookup shows the fields it would have filled, empty, to be
    // typed in. On an About you holding something typed in it waits for the register's answer for the
    // home address taken, and goes on only if neither the page has been opened again nor the box
    // turned on or off since: the page then asks something else. An About you holding nothing typed
    // in, at once or once the answer's województwo has cleared its tax office, is Set up later.
    buttons.next.addEventListener('click', async () => {
        if (waits(buttons.next)) return;
        if (current.dataset.step === 'business' && !lookedUp()) {
            afterLookup.setAttribute('data-shown', '');
            redraw();
        }
        if (current.dataset.step === 'about-you' && !aboutYouEmpty()) {
            const mine = visit;
            const waited = placed;
            if (!feedback.busy(buttons.next)) return;
            await waited;
            if (mine !== visit) return;
            feedback.idle(buttons.next);
            if (waited !== placed) return;
        }
        if (current.dataset.step === 'about-you' && aboutYouEmpty()) {
            setUpLater();
            return;
        }
        if (passes(current)) move(1);
    });
    buttons.back.addEventListener('click', () => move(-1));
    buttons.later.addEventListener('click', () => {
        if (!waits(buttons.later)) setUpLater();
    });
    form.addEventListener('click', event => {
        const edit = event.target.closest('[data-edits], [data-sets-up]');
        if (!edit) return;

        const step = edit.closest('[data-summary]').dataset.summary;
        // A client set up later took the contract with it, which comes back with it.
        if (step === 'client' && later.has('client')) later.delete('contract');
        later.delete(step);
        // The contract needs a client, so setting it up sets the client up first.
        if (step === 'contract' && later.has('client')) {
            later.delete('client');
            open('client');
            return;
        }
        open(step);
    });

    // Enter in a field sends the form from its first button, Create: until Check, it is Continue.
    // Create asks the ZUS questions again where a new start date or NIP took their answers away
    // after ZUS was passed: the server cannot tell reliefs left unticked from none chosen.
    form.addEventListener('submit', event => {
        if (current.dataset.step === 'check' && polish() && ceidgStatus.value === 'closed') {
            event.preventDefault();
            refuseClosed();
            return;
        }
        if (current.dataset.step === 'check') {
            const zus = pages().find(page => page.dataset.step === 'zus');
            if (!zus || settled()) return;
            event.preventDefault();
            show(zus);
            passes(zus);
            return;
        }

        event.preventDefault();
        buttons.next.click();
    });

    // Nothing entered is kept until Create, so once a field the form sends has changed, leaving the
    // page any other way (Back, a reload, a link) asks first. A dropdown's search field has no name
    // and is not one. A form sent back holds what was entered (data-entered).
    let entered = form.hasAttribute('data-entered');
    const enter = event => {
        if (event.target.name) entered = true;
    };
    form.addEventListener('input', enter);
    form.addEventListener('change', enter);

    // Create sent lets the page go once, for the answer: a load stopped before it comes leaves the
    // page asking again. Heard after static/js/feedback.js, which can still refuse to send it.
    let creating = false;
    document.addEventListener('submit', event => {
        creating = event.target === form && !event.defaultPrevented;
    });
    window.addEventListener('beforeunload', event => {
        if (creating) {
            creating = false;
            return;
        }

        if (entered) event.preventDefault();
    });

    // A message in the box at the form's head moves to its field, on whichever page it is.
    document.addEventListener(
        'click',
        event => {
            const link = event.target.closest('[data-focuses]');
            const field = link && byId(link.getAttribute('href').slice(1));
            const page = field && pageOf(field);
            if (page) show(page);
        },
        true,
    );

    // Another country changes what Business asks, and whether it is one page or two; another
    // answer to the JDG question or to Taxes, or invoicing turned on or off, which steps follow.
    const redraw = () => {
        sync();
        show(pages()[index()], { focus: false });
    };
    byId('insured').addEventListener('change', sync);
    country.addEventListener('change', redraw);
    invoicing.addEventListener('change', redraw);

    // A question of Yes or No, a choice of two sent as the hidden field it names, says under it
    // what the answer chosen means, and tells what follows from it with "change" on that field.
    // An answer takes away the question's "Choose Yes or No." at once, and gives back what the
    // question was described by (data-describes) in its place.
    const showAnswer = choice => {
        const { value } = byId(choice.dataset.answers);
        for (const each of choice.querySelectorAll('[data-value]')) each.setAttribute('aria-current', String(each.dataset.value === value));
        for (const line of choice.parentElement.querySelectorAll('[data-means]')) line.hidden = line.dataset.means !== value;
    };
    const answer = (choice, value) => {
        const field = byId(choice.dataset.answers);
        if (choice.getAttribute('aria-invalid') === 'true') {
            byId(`${choice.id}-error`)?.remove();
            choice.removeAttribute('aria-invalid');
            if (choice.dataset.describes) choice.setAttribute('aria-describedby', choice.dataset.describes);
            else choice.removeAttribute('aria-describedby');
        }
        field.value = value;
        showAnswer(choice);
        field.dispatchEvent(new Event('change', { bubbles: true }));
    };
    for (const choice of form.querySelectorAll('[data-answers]')) {
        choice.addEventListener('click', event => {
            const button = event.target.closest('[data-value]');
            if (button) answer(choice, button.dataset.value);
        });
    }
    for (const id of ['jdg', 'taxes_enabled']) byId(id).addEventListener('change', redraw);

    // A lookup shows what follows the NIP; a business found answers the JDG question Yes. Another
    // NIP typed asks it again.
    form.addEventListener('business-looked-up', event => {
        afterLookup.setAttribute('data-shown', '');
        // A lookup that failed leaves what an earlier one found under the same NIP, its status
        // shown again as the last one found.
        const statusLabel = byId('ceidg-status')?.querySelector('.field-head span');
        if (event.detail.found) {
            if (statusLabel) statusLabel.textContent = 'Status';
            ceidgStatus.value = event.detail.state;
            found.value = '1';
            answer(form.querySelector('[data-answers="jdg"]'), 'yes');
            if (event.detail.state === 'suspended') answer(form.querySelector('[data-answers="taxes_enabled"]'), '');
            // One answered after Continue was pressed goes back to say so.
            if (event.detail.state === 'closed' && current.dataset.step !== 'business') refuseClosed();
        } else {
            // The status an earlier lookup found for this NIP shows again.
            if (ceidgStatus.value && ceidgStatus.value !== 'active' && statusLabel) {
                statusLabel.textContent = 'Status at last lookup';
                byId('ceidg-status').hidden = false;
            }
            redraw();
        }
    });
    byId('nip').addEventListener('input', () => {
        if (found.value !== '1') return;
        found.value = '';
        ceidgStatus.value = '';
        redraw();
    });

    form.addEventListener('contract-read', event => {
        contractNote = event.detail.note;
        reading = event.detail.reading;
        if (reading) return;

        feedback.idle(buttons.next);
        feedback.idle(buttons.later);
    });

    // The start date as the ZUS questions and the pointer to Joining mid-year name it.
    const started = byId('business_started_on');
    const startedOn = () => started.value.split('-').map(Number);

    // A business that started before its first month in Work Another Day has earlier records to
    // bring over, which the Taxes step points to.
    const firstYear = byId('first_month_year');
    const joining = () => {
        const [year, month] = startedOn();
        const before = Boolean(year && month) && year * 12 + month < Number(firstYear.value) * 12 + Number(firstMonth.value);
        byId('joining').hidden = !before;
        if (before) byId('joining-started').textContent = monthNamed(year, month);
    };
    started.addEventListener('change', joining);
    firstMonth.addEventListener('change', joining);
    firstYear.addEventListener('input', joining);

    // The months the reliefs ticked come to, as the server works them out, asked again whenever the
    // answers or the start date change; an answer to an earlier question is dropped. They show once
    // the answers settle the reliefs: until then no relief is ticked, and pełne składki from the
    // start would read as a verdict.
    const reliefs = byId('reliefs');
    const ulga = byId('ulga_na_start');
    const preferential = byId('preferential_contributions');
    // What the answers say of the reliefs, by the box: neither after Yes to the question; after No,
    // preferencyjne składki, and ulga na start unless the second question, asked only then, turns it
    // down (#use_ulga, Yes to start with); nothing yet without an answer.
    const excluded = byId('reliefs_excluded');
    const useUlga = byId('use_ulga');
    const elected = () => {
        if (excluded.value === 'yes') return { ulga_na_start: false, preferential_contributions: false };
        if (excluded.value === 'no') return { ulga_na_start: useUlga.value === 'yes', preferential_contributions: true };
        return null;
    };
    const settled = () => elected() !== null;
    let asking = 0;
    const listReliefs = async () => {
        // The employer case is about the time from the start of the year before the business
        // started to the day it did (art. 18 ust. 1 Prawo przedsiębiorców, art. 18a ust. 2 pkt 2
        // ustawy o systemie ubezpieczeń społecznych).
        const [year, month, day] = startedOn();
        const startDay = day && `${day} ${monthNamed(year, month)}`;
        for (const each of form.querySelectorAll('[data-started-on]')) each.textContent = startDay || 'your start date';
        for (const each of form.querySelectorAll('[data-employment-window]')) {
            each.textContent = day ? `Between 1 January ${year - 1} and ${startDay}` : 'Before your start date, in that year or the year before';
        }
        // Ulga na start is taken from the day the business starts, so for one started already the
        // question is what was done then.
        const startedAlready = day && new Date(year, month - 1, day) <= new Date();
        const ulgaLabel = byId('use-ulga-label');
        ulgaLabel.querySelector('[data-starts]').hidden = Boolean(startedAlready);
        ulgaLabel.querySelector('[data-started]').hidden = !startedAlready;
        reliefs.hidden = !settled();
        if (reliefs.hidden) {
            // Nothing to show, and nothing shown that a later answer would have to replace.
            asking += 1;
            reliefs.replaceChildren();
            return;
        }

        const query = new URLSearchParams({ business_started_on: started.value });
        if (ulga.checked) query.set('ulga_na_start', '1');
        if (preferential.checked) query.set('preferential_contributions', '1');
        const mine = ++asking;
        let answer = '';
        try {
            const response = await fetch(`${reliefs.dataset.url}?${query}`);
            if (response.ok && !response.redirected) answer = await response.text();
        } catch {
            // No answer: the months stay unlisted until the next change asks again.
        }
        if (mine === asking) reliefs.innerHTML = answer;
    };

    // Both reliefs are for someone with no business in the 60 months before, and not for work done
    // for a former employer from the start of the year before the business started to the day it
    // did (art. 18 Prawo przedsiębiorców, art. 18a ustawy o systemie ubezpieczeń społecznych), so
    // Yes, either case applies, ticks neither, and No ticks preferencyjne składki and, unless
    // turned down, ulga na start. No answer ticks nothing.
    //
    // The question counts back from the start date and is about the taxpayer the NIP names, so
    // another start date or NIP takes the answer away, and the reliefs it ticked with it, to be
    // answered again.
    const preselect = () => {
        const elect = elected();
        form.querySelector('[data-ulga-question]').hidden = excluded.value !== 'no';
        if (elect !== null) {
            for (const box of [ulga, preferential]) box.checked = elect[box.id];
        }
        listReliefs();
    };
    excluded.addEventListener('change', preselect);
    useUlga.addEventListener('change', preselect);
    // Find my business puts the start date in again on every lookup, which for the same NIP is no
    // other taxpayer and no other date.
    const nip = byId('nip');
    const whose = () => `${nip.value.trim()} ${started.value}`;
    let answeredFor = whose();
    const reconfirm = () => {
        if (whose() === answeredFor) return;
        answeredFor = whose();

        excluded.value = '';
        for (const button of form.querySelectorAll('[data-answers="reliefs_excluded"] [data-value]')) button.setAttribute('aria-current', 'false');
        form.querySelector('[data-ulga-question]').hidden = true;
        for (const box of [ulga, preferential]) box.checked = false;
        listReliefs();
    };
    started.addEventListener('change', reconfirm);
    nip.addEventListener('change', reconfirm);

    // The currency follows the client's country until one is chosen by hand, or a contract's PDF is read
    // beside a rate typed, which keeps its own (contract-fill.js). Setting it says so with "input",
    // which the dropdown drawn over it redraws on, and not with "change", which is a choice made by
    // hand. A country whose currency is not on the list leaves none chosen.
    const currency = byId('currency');
    const chosen = byId('currency_chosen');
    const buyerCountry = byId('buyer-country');
    currency.addEventListener('change', () => {
        chosen.value = '1';
    });
    buyerCountry.addEventListener('change', () => {
        if (chosen.value) return;
        currency.value = buyerCountry.selectedOptions[0]?.dataset.currency ?? '';
        currency.dispatchEvent(new Event('input'));
    });

    sync();
    joining();
    listReliefs();
    const refused = form.querySelector('[aria-invalid="true"]');
    show(refused ? pageOf(refused) : pages()[0], { focus: false });

    // A page come back to: what the browser puts back in the fields (static/js/dropdown.js) decides
    // what the page asks, and what its questions of Yes or No show. One holding anything but what
    // it was drawn with has something entered.
    const changed = field => {
        if (field.type === 'checkbox') return field.checked !== field.defaultChecked;
        if (field.tagName !== 'SELECT') return field.value !== field.defaultValue;

        const drawn = [...field.options].findLast(option => option.defaultSelected) ?? field.options[0];
        return !drawn?.selected;
    };
    window.addEventListener('pageshow', () => {
        entered ||= [...form.elements].some(field => field.name && changed(field));
        for (const choice of form.querySelectorAll('[data-answers]')) showAnswer(choice);
        form.querySelector('[data-ulga-question]').hidden = excluded.value !== 'no';
        sync();
        joining();
        listReliefs();
        show(leftOut(current.dataset.step) ? pages()[0] : current, { focus: false });
    });
})();
