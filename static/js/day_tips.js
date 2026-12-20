// What a calendar day is, said beside it when pointed at or focused: its holidays, each with its
// country in the country's colour, and whether it is booked off. Nothing for a plain working day.
// Works on every calendar grid on the page, the element carrying data-home-country and
// data-client-country, around the days carrying data-date (wad/calendar.html, wad/design.html).
(() => {
    const grids = document.querySelectorAll('[data-home-country]');
    if (!grids.length) return;

    const tip = document.createElement('div');
    tip.className = 'day-tip';
    tip.id = 'day-tip';
    tip.setAttribute('role', 'tooltip');
    tip.hidden = true;
    document.body.append(tip);

    // What the tip describes: the box a day's hours are typed into, where it has one, else the day.
    const described = cell => cell.querySelector('input') || cell;

    const line = (text, country, colour) => {
        const name = document.createElement('div');
        name.textContent = text;
        if (!country) {
            name.className = 'col-span-2';
            return [name];
        }
        const where = document.createElement('div');
        where.textContent = country;
        where.style.color = colour;
        return [name, where];
    };

    const showTip = (grid, cell) => {
        const lines = [];
        if (cell.dataset.home) lines.push(line(cell.dataset.home, grid.dataset.homeCountry, 'var(--color-home-mark)'));
        if (cell.dataset.client) lines.push(line(cell.dataset.client, grid.dataset.clientCountry, 'var(--color-client-mark)'));
        if (cell.dataset.booked) lines.push(line(cell.dataset.booked));
        if (!lines.length) return;

        const box = document.createElement('div');
        box.className = 'grid grid-cols-[auto_auto] gap-x-3 gap-y-1 text-muted';
        box.append(...lines.flat());
        tip.replaceChildren(box);
        tip.hidden = false;
        described(cell).setAttribute('aria-describedby', 'day-tip');

        // Above the day, or below it where there is no room above.
        const at = cell.getBoundingClientRect();
        const left = Math.min(Math.max(8, at.left + at.width / 2 - tip.offsetWidth / 2), window.innerWidth - tip.offsetWidth - 8);
        const above = at.top - tip.offsetHeight - 8;
        tip.style.left = `${left}px`;
        tip.style.top = `${above > 64 ? above : at.bottom + 8}px`;
    };

    const hideTip = cell => {
        tip.hidden = true;
        if (cell) described(cell).removeAttribute('aria-describedby');
    };

    grids.forEach(grid => {
        grid.addEventListener('mouseover', event => {
            const cell = event.target.closest('[data-date]');
            if (cell) showTip(grid, cell);
        });
        grid.addEventListener('mouseout', event => hideTip(event.target.closest('[data-date]')));
        grid.addEventListener('focusin', event => {
            const cell = event.target.closest('[data-date]');
            if (cell) showTip(grid, cell);
        });
        grid.addEventListener('focusout', event => hideTip(event.target.closest('[data-date]')));
    });
    window.addEventListener('scroll', () => hideTip(), { passive: true });

    // A day pressed is drawn anew; the new one is focused and its popup shown, saying what it has
    // become. htmx may have focused it already, which fires no focusin here. The answer redraws
    // the month's count and the year's card too, each settling on its own: the day's alone counts.
    document.addEventListener('htmx:afterSettle', event => {
        const pressed = event.detail.requestConfig?.elt;
        if (!pressed?.dataset?.date) return;

        const day = document.getElementById(`day-${pressed.dataset.date}`);
        if (event.target !== day) return;
        hideTip();
        day.focus();
        showTip(day.closest('[data-home-country]'), day);
    });
})();
