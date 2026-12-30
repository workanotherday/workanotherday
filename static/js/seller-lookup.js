// Find my business, beside a Polish seller's NIP on the seller form and in the setup wizard
// (wad/_party_fields.html#nip): what CEIDG holds under the NIP goes into the fields still empty,
// hidden ones included, and nothing typed is replaced. The register's own fields (data-register,
// the PKD codes) take what each lookup finds, whatever they held, and another NIP typed empties
// them. What an earlier lookup put in and nobody has typed into since is the lookup's, not typed,
// so a later lookup replaces it, and empties it where the later business has nothing for it. Which
// fields are the lookup's is sent with the form (#ceidg-filled), so a form the server refused still
// knows. Each field filled hears "change", as if typed into, so what follows from it follows (the
// first month). A NIP the server refuses is said under the NIP; one the register does not hold,
// anything else that went wrong, or a business that is not trading, in the notice under it, red
// where it went wrong. Where the notice carries data-found, a business trading is said, green, to
// have been found, with no toast counting the fields filled, and the status of a business not
// trading shows in #ceidg-status. A closed business is said in red. Both go as soon as the NIP
// changes. A lookup made is told to the form as "business-looked-up", whether it found the business
// (detail.found, with the register's detail.state) or not, or could not be made; a NIP refused
// before it was sent is not a lookup. An answer for a NIP changed while it was asked is dropped, so
// one business's details never fill the form under another's NIP.
(() => {
    const fill = document.getElementById('ceidg-fill');
    if (!fill) return;

    const NOT_FILLED = 'Not filled. Reload the page and try again.';
    const form = fill.form;
    const nip = document.getElementById('nip');
    const notice = document.getElementById('ceidg-notice');
    const status = document.getElementById('ceidg-status');
    const say = (text, kind) => {
        notice.textContent = text;
        notice.classList.toggle('notice-error', kind === 'error');
        notice.classList.toggle('notice-success', kind === 'success');
        notice.hidden = !text;
    };

    // What the register said is about the NIP it was asked of, so another NIP typed takes it away.
    const forget = () => {
        say('', '');
        if (status) status.hidden = true;
    };
    nip.addEventListener('input', forget);

    // The register's own fields (data-register, the PKD codes), which nobody types into: each
    // lookup sets them, and another NIP typed empties them, as they are the last NIP's.
    const registers = [...form.querySelectorAll('[data-register]')];
    nip.addEventListener('input', () => {
        for (const field of registers) field.value = '';
    });

    // Enter in the NIP looks it up, as the button beside it does, rather than sending the form.
    nip.addEventListener('keydown', event => {
        if (event.key !== 'Enter' || event.isComposing) return;
        event.preventDefault();
        fill.click();
    });

    const lookups = fillsIn(form, document.getElementById('ceidg-filled'), { defaults: false });

    fill.addEventListener('click', async () => {
        if (!feedback.busy(fill)) return;

        forget();
        const nipField = document.getElementById('nip-field');
        feedback.clearFieldErrors(nipField);

        const asked = nip.value;
        let response;
        let answer;
        try {
            response = await fetch(fill.dataset.url, {
                method: 'POST',
                headers: { 'X-CSRFToken': form.elements.csrfmiddlewaretoken.value },
                body: new URLSearchParams({ nip: asked }),
            });
            answer = await response.json();
        } catch {
            // No answer to read: a lost session's login page, a refused CSRF token, no network.
        } finally {
            feedback.idle(fill);
        }

        if (nip.value !== asked) return;
        const lookedUp = (found, state = '') =>
            form.dispatchEvent(new CustomEvent('business-looked-up', { detail: { found, state } }));
        if (!answer) {
            say(NOT_FILLED, 'error');
            lookedUp(false);
            return;
        }
        // A NIP the register does not hold is the lookup's answer, said in the notice as one that
        // went wrong; a NIP refused before it was sent is the field's, said under it.
        if (answer.errors && answer.searched) {
            say(answer.errors.nip, 'error');
            lookedUp(false);
            return;
        }
        if (answer.errors) {
            feedback.showFieldErrors(nipField, answer.errors);
            return;
        }
        if (!response.ok) {
            say(answer.error || NOT_FILLED, 'error');
            lookedUp(false);
            return;
        }

        for (const field of registers) field.value = answer.fields[field.name] ?? '';
        const typed = Object.entries(answer.fields).filter(([name]) => !registers.includes(form.elements.namedItem(name)));
        const filled = lookups.fill(Object.fromEntries(typed));
        lookedUp(true, answer.state);

        if (status) {
            const chip = status.querySelector('.chip');
            chip.textContent = answer.status;
            status.hidden = !answer.notice;
        }
        if (notice.dataset.found && !answer.notice) {
            say(notice.dataset.found, 'success');
        } else {
            say(answer.notice, answer.state === 'closed' ? 'error' : '');
        }
        if (!notice.dataset.found) {
            feedback.toast('done', filled ? `${filled} field${filled === 1 ? '' : 's'} filled.` : 'No empty fields to fill.');
        }
    });
})();
