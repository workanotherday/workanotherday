// The taxpayer's fields where a form asks for them, the seller form under Enable taxes and the
// setup wizard over its tax steps (wad/_party_fields.html): what one field asks of another as it
// changes. Each part runs only where its fields are on the page.
(() => {
    const byId = id => document.getElementById(id);

    // The tax office is the one for where you live, so once the home address names its
    // województwo only that województwo's offices are offered, by the note each carries. An office
    // chosen elsewhere is cleared when the województwo changes, but not as the page opens: one
    // stored that way is kept in sight for the save to refuse.
    const voivodeship = byId('residence_voivodeship');
    const office = byId('kod_urzedu');
    if (voivodeship && office) {
        const offerOffices = () => {
            for (const option of office.options) {
                option.hidden = Boolean(option.value && voivodeship.value && option.dataset.note !== voivodeship.value);
            }
        };
        voivodeship.addEventListener('change', () => {
            offerOffices();
            if (office.selectedOptions[0]?.hidden) {
                office.value = '';
                office.dispatchEvent(new Event('change', { bubbles: true }));
            }
        });
        offerOffices();
        window.addEventListener('pageshow', offerOffices);
    }

    // The home address's parts are each narrowed to the one above it, so a part changed clears the one
    // under it, which clears the next. Not as the page opens: one stored that way is kept in sight.
    // Nor where the part was empty: one chosen for the first time keeps what is under it, such as a
    // town the setup wizard took from the business's address (static/js/setup.js). Nor where the
    // part under it is out of sight, as that town and street are while the wizard takes them, which
    // would be sent empty without anyone seeing.
    const parts = ['residence_voivodeship', 'residence_county', 'residence_commune', 'residence_town', 'residence_street'].map(byId);
    if (parts.every(Boolean)) {
        parts.slice(0, -1).forEach((part, index) => {
            let was = part.value;
            window.addEventListener('pageshow', () => {
                was = part.value;
            });
            part.addEventListener('change', () => {
                const under = parts[index + 1];
                if (part.value === was) return;
                const chosenBefore = was;
                was = part.value;
                if (!chosenBefore || !under.value || under.closest('[hidden]')) return;
                under.value = '';
                under.dispatchEvent(new Event('change', { bubbles: true }));
            });
        });
    }

    // The first month in Work Another Day is never before the month the business started, so a
    // start date moved past it moves it along to that month, as does one Find my business puts in.
    // One moved earlier leaves it alone.
    const started = byId('business_started_on');
    const firstMonth = byId('first_month_month');
    const firstYear = byId('first_month_year');
    if (started && firstMonth && firstYear) {
        started.addEventListener('change', () => {
            const [year, month] = started.value.split('-').map(Number);
            if (!year || !month) return;
            if (Number(firstYear.value) * 12 + Number(firstMonth.value) >= year * 12 + month) return;
            firstYear.value = year;
            firstMonth.value = month;
            firstMonth.dispatchEvent(new Event('change', { bubbles: true }));
        });
    }

    // The suspensions of the business, a row each. A row's fields are numbered past every row there has
    // been, so none takes the id of another's message. The bin on the only row leaves an empty one and
    // unticks the box over the rows, which is what sends none.
    const suspended = byId('suspended');
    if (suspended) {
        const rows = suspended.form.querySelector('[data-suspension-rows]');
        const template = suspended.form.querySelector('[data-suspension-template]');
        let last = rows.children.length;

        const addRow = () => {
            const row = template.content.firstElementChild.cloneNode(true);
            last += 1;
            for (const field of row.querySelectorAll('input')) {
                field.id = `${field.name}-${last}`;
                field.parentElement.querySelector('label').htmlFor = field.id;
            }
            rows.append(row);
            return row;
        };

        suspended.form.querySelector('[data-adds-suspension]').addEventListener('click', () => {
            addRow().querySelector('input').focus();
        });

        rows.addEventListener('click', event => {
            const row = event.target.closest('[data-removes-suspension]')?.closest('[data-suspension]');
            if (!row) return;
            row.remove();
            if (rows.children.length > 0) return;
            addRow();
            suspended.checked = false;
            suspended.dispatchEvent(new Event('change', { bubbles: true }));
            suspended.focus();
        });

        // Find my business puts in the day a business suspended now was suspended from, and takes out the
        // one it put in for another (static/js/seller-lookup.js). The box follows.
        suspended.form.addEventListener('business-looked-up', event => {
            if (!event.detail.found) return;
            suspended.checked = [...rows.querySelectorAll('input')].some(field => field.value);
            suspended.dispatchEvent(new Event('change', { bubbles: true }));
        });
    }

    // Regrouped once the field is left, as `nrb.formatted` writes it: the check digits, then
    // fours. Anything that is not twenty-six digits is left as typed, for the server to say
    // what is wrong with it.
    const zusAccount = byId('zus_account');
    zusAccount?.addEventListener('change', () => {
        const account = zusAccount.value.replace(/\s/g, '').toUpperCase().replace(/^PL/, '');
        if (/^\d{26}$/.test(account)) {
            zusAccount.value = [account.slice(0, 2), ...account.slice(2).match(/.{4}/g)].join(' ');
        }
    });
})();
