// An invoice's page (wad/templates/wad/invoice_detail.html). While KSeF has the invoice, the
// page asks after it every few seconds and reloads once KSeF has answered, the server drawing
// the page for what came back. Once accepted, an invoice whose UPO KSeF had not issued yet has it
// asked for again on each visit, the page showing nothing of it. And Test in KSeF demo puts the draft through KSeF demo, saying
// what it made of it in place: nothing about a test is kept. The bell's Remind buyer opens the
// reminder's dialog.
(() => {
    const ASKED_EVERY = 3000;
    const ASKED_AT_MOST = 20;

    // Asking after an invoice needs the KSeF token, which only a session logged in with the
    // password can open. The status answers such a session with the login page's address, and a
    // session logged out altogether is redirected there; either way the page goes there too. The
    // redirect returns to the status after logging in, so the page goes there returning to itself.
    const followLogin = response => {
        if (!response.redirected) return false;
        const login = new URL(response.url);
        login.searchParams.set('next', window.location.pathname + window.location.search);
        window.location.assign(login);
        return true;
    };

    const polled = document.querySelector('[data-polls]');
    if (polled) {
        const status = polled.querySelector('[data-poll-status]');
        const error = polled.querySelector('[data-poll-error]');
        let asked = 0;
        const ask = async () => {
            asked += 1;
            try {
                const response = await fetch(polled.dataset.polls, { headers: { Accept: 'application/json' } });
                if (followLogin(response)) return;
                const answer = await response.json();
                if (answer.login) {
                    window.location.assign(answer.login);
                    return;
                }
                if (answer.state !== 'sending') {
                    window.location.reload();
                    return;
                }
                // Asking KSeF failed this time; the invoice is still in flight, so it is asked again.
                error.textContent = answer.error || '';
                error.hidden = !answer.error;
            } catch {
                // Asked again at the next turn: a lost answer says nothing about the invoice.
            }
            if (asked < ASKED_AT_MOST) setTimeout(ask, ASKED_EVERY);
            else status.replaceChildren('Still processing. Reload this page later to check.');
        };
        setTimeout(ask, ASKED_EVERY);
    }

    const awaitsUpo = document.querySelector('[data-awaits-upo]');
    if (awaitsUpo) fetch(awaitsUpo.dataset.awaitsUpo).catch(() => {});

    // The bell's Remind buyer leads here with #remind, which opens the reminder's dialog, pressed
    // on this page as well as on another. The mark is taken off the address, so a reload does not
    // open it again.
    const remindFromBell = () => {
        if (window.location.hash !== '#remind') return;
        history.replaceState(null, '', window.location.pathname + window.location.search);
        document.getElementById('remind-dialog')?.showModal();
    };
    remindFromBell();
    window.addEventListener('hashchange', remindFromBell);

    const rehearsal = document.querySelector('[data-rehearsal]');
    if (!rehearsal) return;

    const token = rehearsal.querySelector('#rehearsal-token');
    const button = rehearsal.querySelector('[data-rehearses]');
    const answer = rehearsal.querySelector('[data-rehearsal-answer]');
    const csrf = rehearsal.querySelector('[name="csrfmiddlewaretoken"]').value;

    const say = (accepted, text, link) => {
        answer.classList.toggle('notice-success', accepted);
        answer.classList.toggle('notice-error', !accepted);
        answer.replaceChildren(text);
        if (link) {
            const where = document.createElement('a');
            where.href = link;
            where.textContent = link;
            where.rel = 'noreferrer';
            where.target = '_blank';
            where.className = 'block break-all';
            answer.append(where);
        }
        answer.hidden = false;
    };

    button.addEventListener('click', async () => {
        // Held in a local and never put back anywhere, so the page keeps no copy of it.
        const ksefToken = token.value.trim();
        if (!ksefToken) {
            token.focus();
            return;
        }
        if (!feedback.busy(button)) return;
        answer.hidden = true;

        try {
            const response = await fetch(rehearsal.dataset.rehearsal, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json', 'X-CSRFToken': csrf },
                body: JSON.stringify({ ksef_token: ksefToken }),
            });
            const verdict = await response.json();
            if (verdict.accepted) say(true, `KSeF demo accepted it as ${verdict.ksef_number}.`, verdict.verification_url);
            else say(false, verdict.error || 'Not sent. Try again.');
        } catch {
            say(false, 'Not sent. Try again.');
        } finally {
            feedback.idle(button);
        }
    });
})();
