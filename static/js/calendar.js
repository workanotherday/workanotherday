// A contract's calendar in hours (wad/calendar.html): the hours typed into each day's box, logged
// as each box is left, with the week's, the month's and the year's sums following each key
// pressed. What a day is, said beside it when pointed at, is static/js/day_tips.js.
(() => {
    const grid = document.getElementById('calendar-grid');
    if (!grid) return;

    // Written as an escape because the character itself is indistinguishable from a space here.
    const GAP = '\u2009';

    // A count of days or hours as the page writes it: grouped in threes, a decimal only where
    // there is one (wad/contract_page.py, figure).
    const figure = value => {
        const [whole, fraction] = String(Math.round(value * 100) / 100).split('.');
        return whole.replace(/\B(?=(\d{3})+(?!\d))/g, GAP) + (fraction ? `.${fraction}` : '');
    };

    const month = grid.querySelector('[data-hours-month]');
    if (!month) return;

    // A day's hours as typed, made into what is logged (calendar_utils.parse_hours): to the
    // nearest half hour, at least half an hour; empty or 0 is none. What cannot be a day's hours
    // leaves the day with what it holds.
    const readHours = (text, before) => {
        const typed = text.trim().replace(',', '.');
        if (typed === '') return 0;
        // A figure as the server reads one (`figures.FIGURE`): digits with a point.
        if (!/^-?(?:\d+(?:\.\d*)?|\.\d+)$/.test(typed)) return before;
        const value = Number(typed);
        if (value < 0 || value > 24) return before;
        if (value === 0) return 0;
        return Math.max(0.5, Math.round(value * 2) / 2);
    };

    const boxes = () => [...grid.querySelectorAll('[data-hours]')];
    // What the server last said a day holds (data-saved), which a typo, or a save that failed,
    // leaves it with.
    const saved = box => Number(box.dataset.saved || 0);
    const hoursIn = box => readHours(box.value, saved(box));

    const cap = month.dataset.cap === '' ? null : Number(month.dataset.cap);
    const otherHours = Number(month.dataset.otherHours);
    const otherOver = Number(month.dataset.otherOver);
    const name = month.dataset.hoursMonth;
    const plural = (value, one, many) => (value === 1 ? one : many);

    // Everything the month adds up, redrawn from the boxes as they stand.
    const refresh = () => {
        const logged = boxes().reduce((sum, box) => sum + hoursIn(box), 0);

        document.getElementById('month-total').textContent = `${figure(logged)}${cap === null ? '' : ` of ${figure(cap)}`} hours`;
        for (const total of grid.querySelectorAll('[data-week-total][data-started]')) {
            const week = boxes().filter(box => box.dataset.week === total.dataset.weekTotal);
            total.textContent = `${figure(week.reduce((sum, box) => sum + hoursIn(box), 0))} h`;
        }

        const summary = document.getElementById('summary');
        const sums = summary.querySelectorAll('[data-sum]');
        const shown = summary.querySelector('[data-figure]');
        const of = summary.querySelector('[data-of]');
        if (cap === null) {
            shown.textContent = figure(logged);
            of.textContent = `${plural(logged, 'hour', 'hours')} logged in ${name}`;
            sums[0].textContent = boxes().filter(box => hoursIn(box) > 0).length;
            sums[1].textContent = figure(otherHours + logged);
        } else {
            const over = logged > cap;
            shown.textContent = figure(over ? logged - cap : cap - logged);
            of.textContent = over
                ? `${plural(logged - cap, 'hour', 'hours')} over the limit in ${name}`
                : `of ${figure(cap)} hours left in ${name}`;
            for (const red of [shown, of]) red.classList.toggle('text-red-700', over);
            of.classList.toggle('text-muted', !over);
            summary.querySelector('[data-ground]').classList.toggle('bg-red-100', over);
            summary.querySelector('[data-ground]').classList.toggle('bg-line', !over);
            summary.querySelector('[data-bar]').style.width = `${over || cap === 0 ? 0 : Math.round(((cap - logged) / cap) * 100)}%`;
            sums[0].textContent = figure(logged);
            sums[1].textContent = figure(otherHours + logged);
            sums[2].textContent = otherOver + (over ? 1 : 0);
        }

        // The year's months, each against the cap, or with no cap against the fullest of them,
        // which the month typed into may have become.
        const current = document.querySelector('[data-strip][aria-current="true"]');
        if (current) {
            current.dataset.stripTotal = logged;
            current.querySelector('[data-strip-hours]').textContent = figure(logged);
        }
        const strips = [...document.querySelectorAll('[data-strip]')];
        const scale = cap ?? Math.max(...strips.map(strip => Number(strip.dataset.stripTotal)), 0);
        for (const strip of strips) {
            const total = Number(strip.dataset.stripTotal);
            const over = cap !== null && total > cap;
            strip.querySelector('[data-strip-hours]').classList.toggle('text-red-700', over);
            const bar = strip.querySelector('[data-strip-bar]');
            bar.classList.toggle('bg-red-600', over);
            bar.classList.toggle('bg-progress', !over);
            bar.style.width = `${scale ? Math.min(100, Math.round((total / scale) * 100)) : 0}%`;
        }
    };

    const token = () => month.querySelector('[name="csrfmiddlewaretoken"]').value;

    // Why something was not saved, in the server's words where it gave them.
    class Refused extends Error {}

    // A post to one of the JSON endpoints, and its answer. Anything but JSON is a page that is
    // not the answer, such as the login page a lost session is sent to, and is said as not saved;
    // a refusal in plain text is the server's words (feedback.refused_change).
    const post = async (url, body) => {
        let response;
        try {
            response = await fetch(url, { method: 'POST', headers: { 'X-CSRFToken': token() }, body });
        } catch {
            throw new Refused(feedback.NOT_SAVED);
        }
        const type = response.headers.get('content-type') ?? '';
        if (!response.redirected && type.startsWith('application/json')) {
            const answer = await response.json().catch(() => ({}));
            if (response.ok && answer.month) return answer;
            throw new Refused(answer.error || feedback.NOT_SAVED);
        }
        if (!response.ok && type.startsWith('text/plain')) {
            throw new Refused((await response.text()).trim() || feedback.NOT_SAVED);
        }
        throw new Refused(feedback.NOT_SAVED);
    };
    const failed = error => feedback.toast('error', error instanceof Refused ? error.message : feedback.NOT_SAVED);

    grid.addEventListener('input', event => {
        if (event.target.closest('[data-hours]')) refresh();
    });

    // Each day's saves go one after another, so the last typed is the last saved, and the month's
    // actions wait for every save still on its way.
    const queued = new Map();
    const pending = new Set();

    // Logged once the box is left, then written over with what was logged, unless something else
    // has been typed into it since, which is saved in turn.
    const save = async (box, sent) => {
        const body = new FormData();
        body.append('hours', sent);
        try {
            const answer = await post(box.dataset.hours, body);
            box.dataset.saved = answer.hours === null ? 0 : Number(answer.hours);
        } catch (error) {
            failed(error);
        } finally {
            if (box.value === sent) box.value = saved(box) ? figure(saved(box)) : '';
            refresh();
        }
    };

    grid.addEventListener('change', event => {
        const box = event.target.closest('[data-hours]');
        if (!box) return;

        const sent = box.value;
        const run = (queued.get(box) ?? Promise.resolve()).then(() => save(box, sent));
        queued.set(box, run);
        pending.add(run);
        run.finally(() => pending.delete(run));
    });

    // Fill weekdays and Clear the month change many days at once, so the month is drawn anew.
    // Nothing more can be typed or pressed meanwhile: a day typed into while the action waits for
    // the saves on their way would be saved after it, or not at all once the page reloads.
    const actions = () => [...document.querySelectorAll('[data-fills], [data-clears]')];
    const holdStill = held => {
        for (const control of [...boxes(), ...actions()]) control.disabled = held;
    };
    const bulk = async (button, url) => {
        if (!feedback.busy(button)) return;
        holdStill(true);
        await Promise.all([...pending]);
        try {
            await post(url, new FormData());
        } catch (error) {
            holdStill(false);
            feedback.idle(button);
            failed(error);
            return;
        }
        window.location.reload();
    };

    document.addEventListener('click', event => {
        const fill = event.target.closest('[data-fills]');
        if (fill) bulk(fill, fill.dataset.fills);

        const clear = event.target.closest('[data-clears]');
        if (clear && window.confirm(clear.dataset.question)) bulk(clear, clear.dataset.clears);
    });

    refresh();
})();
