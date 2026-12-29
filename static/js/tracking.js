// How a contract's time is tracked, in the forms that make and edit one (wad/contract_form.html,
// wad/setup.html). The unit chosen decides what else the form shows, each marked
// data-unit with the units it is for: in days the working days a year at most, in hours the hours a
// month at most, and the rate as a day's or an hour's. Not tracked, only the currency is left. A cap
// typed in says beside it the days off it leaves of this year's weekdays (the form's data-weekdays);
// a cap left empty is no limit. A unit chosen says "change" on the field it is sent as, and one put
// there by a script that says so is drawn as well.
(() => {
    const unit = document.getElementById('unit');
    if (!unit) return;

    const form = unit.closest('form');
    const value = document.getElementById('unit-value');
    const follow = () => {
        for (const each of unit.querySelectorAll('[data-value]')) each.setAttribute('aria-current', String(each.dataset.value === value.value));
        for (const each of form.querySelectorAll('[data-unit]')) each.hidden = !each.dataset.unit.split(' ').includes(value.value);
    };
    unit.addEventListener('click', event => {
        const button = event.target.closest('[data-value]');
        if (!button || button.disabled) return;
        value.value = button.dataset.value;
        value.dispatchEvent(new Event('change', { bubbles: true }));
    });
    value.addEventListener('change', follow);

    const cap = document.getElementById('max_working_days');
    const left = document.getElementById('cap-left');
    const leaves = () => {
        const typed = cap.value.trim();
        cap.classList.toggle('field-joined', Boolean(typed));
        left.parentElement.hidden = !typed;
        const off = Math.max(0, Number(form.dataset.weekdays) - Number(typed));
        left.innerHTML = Number.isFinite(off) ? `leaves <span class="figures font-semibold text-ink">${off}</span> days off a year` : '';
    };
    cap.addEventListener('input', leaves);
    cap.addEventListener('change', leaves);

    follow();
    leaves();
    window.addEventListener('pageshow', () => {
        follow();
        leaves();
    });
})();
