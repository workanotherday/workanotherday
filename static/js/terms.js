// The glossary's terms, marked in the guide's chapters (wad/guide) and in the text of the other
// pages (wad/templatetags/terms.py), each opening what it is; and the PIT-28's pouczenia on its
// produce form (wad/templates/wad/_tax_return_produce.html), drawn as a term.
//
// A term's panel opens once the term is pressed (a click, a tap, Enter or Space) and stays open
// until it is pressed again, another opens, a press lands elsewhere, the focus moves on, or Escape.
// Moved left as far as it takes to stay on the screen.
//
// In a dialog, a table that scrolls sideways or a line cut short, the panel is placed against the
// window: each clips or scrolls whatever reaches past its edge, so a panel hanging below it would be
// cut off or scroll it. It opens above the term where the window has no room below, and closes when
// anything under it scrolls.
(() => {
    const CLIPPING = 'dialog, .overflow-x-auto, .overflow-hidden, .truncate';
    // The term whose open panel is placed against the window.
    let placed = null;

    const setOpen = (term, open) => {
        const button = term.querySelector('.term-button');
        const panel = term.querySelector('.term-panel');
        button.setAttribute('aria-expanded', String(open));
        panel.hidden = !open;
        panel.style.left = '';
        panel.style.top = '';
        panel.style.position = '';
        if (placed === term) placed = null;
        if (!open) return;

        if (term.closest(CLIPPING)) {
            placed = term;
            const mark = button.getBoundingClientRect();
            panel.style.position = 'fixed';
            panel.style.left = `${mark.left}px`;
            panel.style.top = `${mark.bottom}px`;
            const below = panel.getBoundingClientRect();
            if (below.bottom > window.innerHeight - 16) panel.style.top = `${mark.top - below.height - 8}px`;
        }

        const overflow = panel.getBoundingClientRect().right - (document.documentElement.clientWidth - 16);
        if (overflow > 0) panel.style.left = `${panel.offsetLeft - overflow}px`;
    };

    // Whether any was open to close.
    const closeAll = except => {
        let closed = false;
        for (const term of document.querySelectorAll('.term')) {
            if (term !== except && term.querySelector('[aria-expanded="true"]')) {
                setOpen(term, false);
                closed = true;
            }
        }

        return closed;
    };

    document.addEventListener('click', event => {
        const term = event.target.closest('.term');
        if (term && event.target.closest('.term-panel')) {
            // In a field's label, it would go on to tick the field's box or focus the field.
            if (term.closest('label') && !event.target.closest('a')) event.preventDefault();
            return;
        }

        closeAll(term);
        if (!term) return;

        setOpen(term, !term.querySelector('[aria-expanded="true"]'));
    });

    document.addEventListener('keydown', event => {
        // Escape closes an open term and nothing else, such as the dialog the term is in.
        if (event.key === 'Escape' && closeAll(null)) event.preventDefault();
    });

    // Left open in a field's label, it would cover the field and be read out as part of its name.
    // A press in a panel focuses what can be focused around the term, such as a table that scrolls
    // sideways, which leaves the term open.
    document.addEventListener('focusin', event => {
        const open = document.querySelector('.term-button[aria-expanded="true"]');
        if (open && !event.target.closest('.term') && !event.target.contains(open)) closeAll(null);
    });

    // A panel placed against the window would stay put while the page or the box under it scrolls.
    document.addEventListener('scroll', () => {
        if (placed) closeAll(null);
    }, true);
})();
