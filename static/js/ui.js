// The behaviour templates ask for by attribute, so that no page carries an inline handler
// and script-src can stay closed to inline code. A handler written into the markup needs
// 'unsafe-inline', which is the whole of what the policy is there to refuse.
//
// Delegated from the document, so this reaches markup htmx swapped in as readily as markup
// that arrived with the page.
(() => {
    const byId = id => document.getElementById(id);

    const escaped = text => {
        const node = document.createElement('div');
        node.textContent = text;
        return node.innerHTML;
    };

    // Marked, so that the reply arriving is told apart from it never having arrived.
    const pending = text => `<div data-pending class="text-sm text-subtle">${escaped(text)}</div>`;
    const failed = text => `<div class="notice notice-error">${escaped(text)}</div>`;

    const closeExplainers = () => {
        document.querySelectorAll('[data-explains][aria-expanded="true"]').forEach(button => {
            button.setAttribute('aria-expanded', 'false');
            byId(button.dataset.explains).hidden = true;
        });
    };

    // A choice in a .segmented group naming a field in data-sets (wad/_new_token.html): the
    // data-value of the answer pressed is what the field sends. The field says it changed, as a
    // select does, for a form that follows it (wad/party_form.html), and the group marks the answer
    // the field holds on that "change", so one set by a script that says so (static/js/fill-in.js)
    // is marked as well. Caught on its way down, so it is marked before the form's own scripts hear.
    const mark = group => {
        const { value } = byId(group.dataset.sets);
        for (const each of group.querySelectorAll(':scope > [data-value]')) each.setAttribute('aria-current', String(each.dataset.value === value));
    };
    const choose = answer => {
        const field = byId(answer.parentElement.dataset.sets);
        field.value = answer.dataset.value;
        field.dispatchEvent(new Event('change', { bubbles: true }));
    };
    document.addEventListener('change', event => {
        document.querySelectorAll(`[data-sets="${CSS.escape(event.target.id)}"]`).forEach(mark);
    }, true);

    // A dialog closed unsent puts such a group back on its data-resets-to answer, so a choice
    // made in a try that was cancelled is not the one the next try starts on. "close" does not
    // bubble, so it is caught on its way down.
    document.addEventListener('close', event => {
        if (!(event.target instanceof HTMLDialogElement)) return;
        for (const group of event.target.querySelectorAll('[data-sets][data-resets-to]')) {
            choose(group.querySelector(`:scope > [data-value="${group.dataset.resetsTo}"]`));
        }
    }, true);

    // Closed by a press that starts outside it, rather than by any click anywhere: a click
    // whose press began in the panel is somebody selecting the text to copy it, and a panel
    // that vanished on release would take the selection with it. Escape closes it too, below.
    document.addEventListener('pointerdown', event => {
        if (event.target.closest('.explainer-panel, [data-explains]')) return;

        closeExplainers();
    });

    document.addEventListener('click', event => {
        const explaining = event.target.closest('[data-explains]');
        if (explaining) {
            const panel = byId(explaining.dataset.explains);
            const opening = panel.hidden;

            // One open at a time, so a page of cards does not end up a page of panels.
            closeExplainers();
            panel.hidden = !opening;
            explaining.setAttribute('aria-expanded', String(opening));
            return;
        }

        // A click landing on the dialog itself is on its padding or on its backdrop, which
        // only where the click fell tells apart: anything inside it has a child as the target.
        if (event.target.matches('[data-closes-on-backdrop]')) {
            const box = event.target.getBoundingClientRect();
            const outside = event.clientX < box.left || event.clientX > box.right
                || event.clientY < box.top || event.clientY > box.bottom;
            if (outside) event.target.close();
            return;
        }

        const closer = event.target.closest('[data-closes-dialog]');
        if (closer) {
            closer.closest('dialog').close();
            return;
        }

        // The eye inside a password field shows what was typed, and hides it again
        // (account/_field.html).
        const eye = event.target.closest('[data-shows-password]');
        if (eye) {
            const field = eye.parentElement.querySelector('input');
            const showing = field.type === 'password';
            field.type = showing ? 'text' : 'password';
            eye.setAttribute('aria-pressed', String(showing));
            eye.setAttribute('aria-label', showing ? 'Hide password' : 'Show password');
            return;
        }

        // A copy button ticks for a moment once the value is copied (wad/_copy_value.html).
        const copier = event.target.closest('[data-copies]');
        if (copier) {
            navigator.clipboard.writeText(copier.dataset.copies).then(() => {
                copier.classList.add('copied');
                setTimeout(() => copier.classList.remove('copied'), 1200);
            });
            return;
        }

        const answer = event.target.closest('[data-sets] > [data-value]');
        if (answer) {
            choose(answer);
            return;
        }

        // A row whose first cell holds a link: a click anywhere in it follows that link, as a
        // mouse convenience over the link itself. Anything inside it that acts on its own - a
        // link, a button, a form, a term's panel - is left to do so, and a selection being dragged out of the
        // row is not a click on it.
        const row = event.target.closest('[data-opens-url]');
        if (row && !event.target.closest('a, button, input, label, form, .term') && !window.getSelection().toString()) {
            window.location.assign(row.dataset.opensUrl);
            return;
        }

        const opener = event.target.closest('[data-opens]');
        if (!opener) return;

        // Filled before it is shown, for the dialogs whose contents are fetched.
        if (opener.dataset.loads) {
            const target = document.querySelector(opener.dataset.into);

            // The dialog opens straight away rather than waiting on the answer, so what it
            // opens on has to say that one is coming. Written over whatever the last open
            // left there, which is a comparison that has since been overtaken.
            // data-pending and data-failed on the opener put its own words in place of these.
            target.innerHTML = pending(opener.dataset.pending || 'Loading...');

            // htmx swaps nothing when the request fails, so the line above is still there,
            // and still promising an answer that is not coming. Settled either way.
            htmx.ajax('GET', opener.dataset.loads, opener.dataset.into).then(() => {
                if (target.querySelector('[data-pending]')) {
                    target.innerHTML = failed(opener.dataset.failed || 'Could not load this.');
                }
            });
        }
        byId(opener.dataset.opens).showModal();
    });

    // Escape puts the reader back on the mark they opened, which is where they were.
    document.addEventListener('keydown', event => {
        if (event.key !== 'Escape') return;

        const open = document.querySelector('[data-explains][aria-expanded="true"]');
        if (!open) return;

        closeExplainers();
        open.focus();
    });

    // A part a page loads into itself once drawn (hx-trigger="load"), such as the bell's list,
    // shows its data-pending line until the answer replaces it. htmx swaps nothing when the
    // request fails, so its data-failed line takes the pending one's place.
    document.addEventListener('htmx:afterRequest', event => {
        const loader = event.detail.elt;
        const failedLine = loader.querySelector?.(':scope > [data-failed]');
        if (event.detail.successful || !failedLine) return;

        loader.querySelector(':scope > [data-pending]').hidden = true;
        failedLine.hidden = false;
    });

    document.addEventListener('submit', event => {
        // A form that asks first in a dialog (data-asks naming it) is sent from there: what was
        // typed into it is echoed into the dialog, its title and the field its own form sends
        // (wad/_dialog.html). A field left empty is sent without asking, as there is nothing to
        // ask about: the server's field error says so. Anything typed is asked about, since the
        // browser's own check of an address does not agree with the server's.
        const asking = event.target.dataset.asks;
        if (asking) {
            event.preventDefault();
            const dialog = byId(asking);
            let askable = true;
            dialog.querySelectorAll('[data-echoes]').forEach(echo => {
                const field = byId(echo.dataset.echoes);
                if (!field.value.trim()) askable = false;
                if (echo.matches('input')) {
                    echo.name = field.name;
                    echo.value = field.value;
                } else {
                    echo.textContent = field.value.trim();
                }
            });
            if (askable) {
                dialog.showModal();
            } else {
                dialog.querySelector('form').requestSubmit();
            }
            return;
        }

        const question = event.target.getAttribute('data-confirm');
        if (question !== null && !window.confirm(question)) {
            event.preventDefault();
        }
    });

    // A dialog asking for a name to be typed before something is deleted: the input says
    // data-expected, the two compared ignoring case and the spaces around them, and data-enables names the
    // button it lets be pressed.
    document.addEventListener('input', event => {
        const typed = event.target.closest('[data-expected]');
        if (!typed) return;

        const matches = typed.value.trim().toLowerCase() === typed.dataset.expected.trim().toLowerCase();
        byId(typed.dataset.enables).disabled = !matches;
    });

    document.addEventListener('change', event => {
        // A select that shows part of its form for one of its options. The part is disabled
        // while hidden, so what it holds is only sent once it has been asked for: the records
        // dialog offers whole years, and a range of months only beside them.
        const revealer = event.target.closest('[data-reveals]');
        if (revealer) {
            const part = byId(revealer.dataset.reveals);
            const shown = revealer.value === revealer.dataset.revealsFor;
            part.hidden = !shown;
            part.disabled = !shown;
            return;
        }

        // A select whose options are destinations: choosing one goes there. The tax year a
        // page is read at is picked this way, a taxpayer gaining one a year and a row of
        // links running out of room for them.
        const destinations = event.target.closest('[data-navigates]');
        if (destinations) {
            window.location.assign(destinations.value);
        }
    });

    // On a page come back to, some browsers put back a hidden field too, whose group then shows it.
    window.addEventListener('pageshow', () => {
        document.querySelectorAll('[data-sets]').forEach(mark);
    });

    // On a page come back to, a select holds what was chosen before leaving it. One that goes to
    // its choice held the page left for, so it is put back on the page it is on.
    window.addEventListener('pageshow', () => {
        for (const select of document.querySelectorAll('[data-navigates]')) {
            for (const option of select.options) option.selected = option.defaultSelected;
            select.dispatchEvent(new Event('input'));
        }
    });

    // A dropdown whose last option adds what is not in it yet (data-add, such as Add seller), its
    // select naming that option's dialog in data-adds: choosing the option opens the dialog and
    // leaves the choice where it was, which is what stays chosen if the dialog is cancelled.
    for (const select of document.querySelectorAll('select[data-adds]')) {
        let chosen = select.value;
        window.addEventListener('pageshow', () => {
            chosen = select.value;
        });
        select.addEventListener('change', event => {
            if (!select.selectedOptions[0]?.hasAttribute('data-add')) {
                chosen = select.value;
                return;
            }
            // Nothing was chosen, so a form listening for what is (static/js/fill-in.js) hears nothing.
            event.stopPropagation();
            select.value = chosen;
            select.dispatchEvent(new Event('change'));
            document.getElementById(select.dataset.adds).showModal();
        });
    }

    // A field the server refused inside a dialog or a fold is shown where it was typed: the
    // dialog opens and the fold unfolds, so its message is read beside it.
    document.querySelectorAll('[aria-invalid="true"]').forEach(field => {
        const fold = field.closest('details');
        if (fold) fold.open = true;

        const dialog = field.closest('dialog');
        if (dialog && !dialog.open) dialog.showModal();
    });
})();
