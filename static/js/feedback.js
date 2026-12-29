// What the application says back (docs/design.md): the box at a form's head and the fields in error
// under it, the notices and toasts, and the spinner on a button while the server answers. The
// server draws what a page comes back with (wad/templatetags/feedback.py); this times it and moves
// to it, and draws what an htmx or fetched answer says.
//
// Loaded after ui.js, whose question before a form is sent may stop it, a form not sent showing no
// spinner, and after dropdown.js, whose buttons stand for the selects in error.
(() => {
    const byId = id => document.getElementById(id);
    const FADES_AFTER = 4000;
    const NOT_SAVED = 'Not saved. Try again.';

    const made = id => byId(id).content.firstElementChild.cloneNode(true);

    // A field drawn over by another control, such as a dropdown's button over its select, is
    // reached through that control.
    const focusable = field => field.closest('[data-dropdown-drawn]')?.querySelector('[aria-haspopup="listbox"]') ?? field;

    const moveTo = field => {
        const target = focusable(field);
        target.scrollIntoView({ block: 'center' });
        target.focus({ preventScroll: true });
    };

    // Something done goes after a few seconds, kept while pointed at, so it can be read to the end.
    const fadeLater = toast => {
        clearTimeout(toast.fading);
        toast.fading = setTimeout(() => toast.remove(), FADES_AFTER);
    };
    const fadeWhenLeft = toast => {
        toast.addEventListener('mouseenter', () => clearTimeout(toast.fading));
        toast.addEventListener('mouseleave', () => fadeLater(toast));
        fadeLater(toast);
    };

    // kind is "done" or "error". Something refused or gone wrong stays until closed.
    const toast = (kind, text) => {
        const shown = made(`toast-${kind}`);
        shown.querySelector('[data-text]').textContent = text;
        byId('toasts').append(shown);
        if (shown.matches('[data-fades]')) fadeWhenLeft(shown);
    };

    const clearFieldErrors = root => {
        root.querySelectorAll('.field-error').forEach(line => line.remove());
        root.querySelectorAll('[aria-invalid="true"]').forEach(field => {
            field.removeAttribute('aria-invalid');
            field.removeAttribute('aria-describedby');
        });
    };

    // The whole of what a field is drawn as, which a line under it goes after: a row of fields as
    // one, or a hidden field with the buttons setting it (data-fields-row), a dropdown, or a field
    // joined to what it works out to.
    const drawnAs = field =>
        field.closest('[data-fields-row]') ??
        field.closest('[data-dropdown-drawn]') ??
        (field.classList.contains('field-joined') ? field.parentElement : field);

    // One field in error: outlined red with its message under it, as the server draws one, in
    // place of any message it had. Answers the field, or nothing where it is not there.
    const markField = (root, id, message) => {
        const field = root.querySelector(`#${CSS.escape(id)}`);
        if (!field) return null;

        document.getElementById(`${id}-error`)?.remove();
        field.setAttribute('aria-invalid', 'true');
        field.setAttribute('aria-describedby', `${id}-error`);
        const line = made('field-error');
        line.id = `${id}-error`;
        line.querySelector('span').textContent = message;
        drawnAs(field).after(line);
        return field;
    };

    // The marks the browser's own date check left on a form, taken off before it checks again.
    const unmarkUnread = form => {
        form.querySelectorAll('.field-error[data-unread]').forEach(line => {
            const field = document.getElementById(line.id.replace(/-error$/, ''));
            field?.removeAttribute('aria-invalid');
            field?.removeAttribute('aria-describedby');
            line.remove();
        });
    };

    // Fields in error from an answer that is not a page, such as a dialog's: errors maps each
    // field's id to what to enter there. What the form said before goes, and the first field in
    // error is focused. Every field is marked, the first one found kept to focus.
    const showFieldErrors = (root, errors) => {
        clearFieldErrors(root);
        let first = null;
        for (const [id, message] of Object.entries(errors)) {
            const field = markField(root, id, message);
            first ??= field;
        }
        if (first) focusable(first).focus();
    };

    document.querySelectorAll('#toasts > [data-fades]').forEach(fadeWhenLeft);

    // The page comes back with the box at its head focused, so a screen reader reads it first. A
    // form of a field or two has no box, and its first field in error is focused instead.
    // A form drawn for show (/design/'s, inside data-unfocused) is left where it is.
    const summary = document.querySelector('[data-error-summary]:not([data-unfocused] *)');
    const refused = document.querySelector('[aria-invalid="true"]:not([data-unfocused] *)');
    if (summary) summary.focus();
    else if (refused) moveTo(refused);

    document.addEventListener('click', event => {
        const dismissing = event.target.closest('[data-dismisses]');
        if (dismissing) {
            dismissing.closest('.notice, .toast').remove();
            return;
        }

        // A message in the box moves to its field.
        const link = event.target.closest('[data-focuses]');
        if (link) {
            const field = byId(link.getAttribute('href').slice(1));
            if (!field) return;

            event.preventDefault();
            moveTo(field);
        }
    });

    // While the server answers, the button pressed dims its name, shows a spinner over it, and
    // cannot be pressed again; it keeps its size, so nothing around it moves. Its name is held in a
    // span while it waits, which is what dims. Says whether it was idle: a script sending with
    // fetch goes on only if it was, so a second press, or Enter in a field, sends nothing more.
    const busy = button => {
        if (button.getAttribute('aria-busy') === 'true') return false;

        const name = document.createElement('span');
        name.className = 'busy-name';
        name.append(...button.childNodes);
        button.append(name, made('spinner'));
        button.setAttribute('aria-busy', 'true');
        return true;
    };
    const idle = button => {
        button.removeAttribute('aria-busy');
        button.querySelector(':scope > svg.animate-spin')?.remove();
        const name = button.querySelector(':scope > .busy-name');
        name?.replaceWith(...name.childNodes);
    };

    window.feedback = { toast, showFieldErrors, clearFieldErrors, drawnAs, busy, idle, NOT_SAVED };

    // A form being sent is marked as well as its button, so it is not sent again from a field or
    // from a button standing outside it. A form whose answer is a file the browser saves leaves
    // the page where it is, so it says data-downloads and is neither marked nor shows a spinner.
    document.addEventListener('submit', event => {
        const form = event.target;
        if (form.hasAttribute('data-sending')) {
            event.preventDefault();
            return;
        }
        if (event.defaultPrevented) return;

        // A date the browser cannot read is sent as nothing, which a form whose empty date takes
        // a record off would take as asking for that. Refused here, the one field the server
        // cannot tell apart. A date disabled is not sent at all, so there is nothing to refuse.
        // What the server said of the form's other fields stands until it is asked again.
        unmarkUnread(form);
        const unread = [...form.querySelectorAll('input[type="date"]')].filter(field => field.willValidate && field.validity.badInput);
        if (unread.length) {
            event.preventDefault();
            unread.forEach(field => {
                markField(form, field.id, 'Enter a valid date.');
                document.getElementById(`${field.id}-error`).dataset.unread = '';
            });
            focusable(unread[0]).focus();
            return;
        }

        if (form.hasAttribute('data-downloads')) return;

        form.setAttribute('data-sending', '');
        const button = event.submitter ?? form.querySelector('[type="submit"]');
        if (button?.classList.contains('btn')) busy(button);
    });

    // A page come back to through the browser's history is as it was left, spinner and all.
    window.addEventListener('pageshow', event => {
        if (!event.persisted) return;

        document.querySelectorAll('[aria-busy="true"]').forEach(idle);
        document.querySelectorAll('form[data-sending]').forEach(form => form.removeAttribute('data-sending'));
    });

    document.addEventListener('htmx:beforeRequest', event => {
        const { elt, requestConfig } = event.detail;
        const button = elt.closest?.('.btn') ?? requestConfig?.triggeringEvent?.submitter;
        if (!button?.classList.contains('btn') || !busy(button)) return;

        elt.busyButton = button;
    });
    document.addEventListener('htmx:afterRequest', event => {
        const { elt } = event.detail;
        if (!elt.busyButton) return;

        idle(elt.busyButton);
        delete elt.busyButton;
    });

    // Something saved as it changes and refused leaves the page as it was, and a red toast says
    // so until closed: the server's own words where it gave them, otherwise that it was not
    // saved. What a page fetches into itself says it could not load it in its place (ui.js).
    // A form saved as its switches change (data-saves-as-changed) goes back to how it was last
    // saved: what each save sent, once answered, becomes what a reset returns it to. What was sent
    // is noted as it goes, the switch being free to change again before the answer comes. A save
    // that failed puts it back only if it has not changed since: a newer choice is queued behind
    // it, and is sent as it stands.
    const goBack = elt => {
        const form = elt.closest?.('form[data-saves-as-changed]');
        if (form && form.changes === form.sentChanges) form.reset();
    };
    const switches = form => [...form.querySelectorAll('input[type="checkbox"]')];
    // Counted on the way down, before htmx's own listener on the form queues the save.
    document.addEventListener('change', event => {
        const form = event.target.closest?.('form[data-saves-as-changed]');
        if (form) form.changes = (form.changes || 0) + 1;
    }, true);
    document.addEventListener('htmx:beforeRequest', event => {
        const form = event.detail.elt.closest?.('form[data-saves-as-changed]');
        if (!form) return;

        form.sentChecked = switches(form).map(box => box.checked);
        form.sentChanges = form.changes;
    });
    document.addEventListener('htmx:afterRequest', event => {
        const form = event.detail.elt.closest?.('form[data-saves-as-changed]');
        if (!form || !event.detail.successful || !form.sentChecked) return;

        switches(form).forEach((box, at) => { box.defaultChecked = form.sentChecked[at]; });
    });
    document.addEventListener('htmx:responseError', event => {
        const { elt, xhr, requestConfig } = event.detail;
        if (requestConfig?.verb === 'get') return;

        goBack(elt);
        const plain = (xhr.getResponseHeader('Content-Type') || '').startsWith('text/plain');
        toast('error', (plain && xhr.responseText.trim()) || NOT_SAVED);
    });
    document.addEventListener('htmx:sendError', event => {
        if (event.detail.requestConfig?.verb === 'get') return;

        goBack(event.detail.elt);
        toast('error', NOT_SAVED);
    });

    // What an htmx answer said it did, carried in its HX-Trigger (wad.middleware.HtmxMessagesMiddleware).
    document.addEventListener('wad:messages', event => {
        for (const message of event.detail.value) toast(message.kind, message.text);
    });
})();
