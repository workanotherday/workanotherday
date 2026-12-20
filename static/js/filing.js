// The File step of a year's JPK_EWP or PIT-28 tab, or of a month's VAT-UE or JPK_V7M page
// (filings.html, tax_returns.html, vat_ue_month.html, vat_month.html). The document is sent to the
// Ministry with the przychód authorising it, and the Ministry asked what it made of it until it says.
// What it made of it decides the whole tab, so once it has said the tab is drawn again by the server.
//
// The step names what this needs: the status address to ask (data-sends), the CSRF token, what
// the document is called ("file", "return"), and whether it is already with the Ministry
// (data-in-flight), in which case the asking starts at once.
(() => {
    const step = document.querySelector('[data-sends]');
    if (!step) return;

    const form = step.querySelector('#send-form');
    const errorBox = step.querySelector('#gateway-error');
    const token = step.dataset.csrf;
    const noun = step.dataset.noun;

    // Asked after 3 seconds, then less and less often, up to every 15 seconds, for 10 minutes:
    // the JPK gateway answers in seconds, e-Deklaracje's test gateway took four minutes.
    const STATUS_URL = step.dataset.sends;
    const FIRST_WAIT_MS = 3000;
    const LONGEST_WAIT_MS = 15000;
    const ASKED_FOR_MS = 600000;

    const showError = message => {
        errorBox.textContent = message ?? '';
        errorBox.hidden = !message;
    };

    async function ask(url, body, signal) {
        const response = await fetch(url, {
            method: 'POST',
            headers: { 'Accept': 'application/json', 'X-CSRFToken': token },
            body,
            signal,
        });
        return { ok: response.ok, state: await response.json() };
    }

    // Asking records what comes back, so it is a POST like the send is. An answer that is not
    // one stops the asking, with what it said: the Ministry still has the document. The ten
    // minutes are measured on the clock, each wait and each request cut to what is left of them.
    async function poll() {
        const deadline = Date.now() + ASKED_FOR_MS;
        let wait = FIRST_WAIT_MS;
        while (Date.now() < deadline) {
            await new Promise(resolve => setTimeout(resolve, Math.min(wait, deadline - Date.now())));
            wait = Math.min(wait * 1.5, LONGEST_WAIT_MS);
            const left = deadline - Date.now();
            if (left <= 0) break;
            try {
                const asked = await ask(STATUS_URL, undefined, AbortSignal.timeout(left));
                if (!asked.state.in_flight) {
                    window.location.reload();
                    return;
                }
                if (!asked.ok) {
                    showError(`${asked.state.error ?? `Could not check the ${noun}'s status.`} Reload the page to check again.`);
                    return;
                }
            } catch {
                if (Date.now() >= deadline) break;
                // The Ministry still has the document: it is the asking that failed, not the
                // submission. Reloading asks again.
                showError(`Could not check the ${noun}'s status. Reload the page to check again.`);
                return;
            }
        }
        showError('Still with the Ministry. Reload the page later to check again.');
    }

    if (form) {
        form.addEventListener('submit', async event => {
            event.preventDefault();
            const button = form.querySelector('[type=submit]');
            if (!feedback.busy(button)) return;

            feedback.clearFieldErrors(form);
            showError('');
            try {
                const sent = await ask(form.action, new URLSearchParams(new FormData(form)));
                // A send that took ends with the document in flight, so the tab is drawn again
                // waiting on it. A figure refused is the field's; anything else is the step's.
                if (sent.state.in_flight) {
                    window.location.reload();
                    return;
                }
                if (sent.state.errors) feedback.showFieldErrors(form, sent.state.errors);
                else showError(sent.state.error ?? feedback.NOT_SAVED);
                feedback.idle(button);
            } catch {
                // The document may well have reached the Ministry, so sending stays off until the
                // page says what became of it.
                showError('Connection lost while sending. Reload the page to see whether it was sent.');
            }
        });
    }

    if ('inFlight' in step.dataset) poll();
})();
