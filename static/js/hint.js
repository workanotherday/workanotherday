// What a form field or a card means, behind a small mark beside its name (wad/_hint.html).
// Pressing the mark opens it; pressing anywhere else, or Escape, closes it.
//
// Markup: a .hint holding a .hint-button (aria-controls naming the panel) and a .hint-panel.
(() => {
    // Opened under its mark, and moved left as far as it takes to stay on the screen, and inside
    // the dialog it is in, which would otherwise scroll sideways to show it. In a table that scrolls
    // sideways (data-clips), which cuts off what runs past its edge, it is placed over the page
    // against its mark instead: below it, or above it where only that side has room, or the more room
    // where neither has; and closed once the page scrolls.
    const setOpen = (button, open) => {
        const panel = document.getElementById(button.getAttribute('aria-controls'));
        button.setAttribute('aria-expanded', String(open));
        panel.hidden = !open;
        Object.assign(panel.style, { position: '', top: '', left: '' });
        if (!open) return;

        if (button.closest('[data-clips]')) {
            const mark = button.getBoundingClientRect();
            const room = document.documentElement.clientWidth - 16 - panel.offsetWidth;
            const below = window.innerHeight - mark.bottom - 4;
            const above = mark.top - 4;
            const tall = panel.offsetHeight + 16;
            const up = below < tall && (above >= tall || above > below);
            Object.assign(panel.style, {
                position: 'fixed',
                top: `${up ? mark.top - 4 - panel.offsetHeight : mark.bottom + 4}px`,
                left: `${Math.max(16, Math.min(mark.left, room))}px`,
            });
            return;
        }

        const dialog = button.closest('dialog');
        const edge = Math.min(document.documentElement.clientWidth, dialog?.getBoundingClientRect().right ?? Infinity);
        const overflow = panel.getBoundingClientRect().right - (edge - 16);
        if (overflow > 0) panel.style.left = `${-overflow}px`;
    };

    const closeAll = except => {
        for (const button of document.querySelectorAll('.hint-button[aria-expanded="true"]')) {
            if (button !== except) setOpen(button, false);
        }
    };

    document.addEventListener('click', event => {
        const button = event.target.closest('.hint-button');
        closeAll(button);
        if (button) setOpen(button, button.getAttribute('aria-expanded') !== 'true');
    });

    document.addEventListener('keydown', event => {
        if (event.key === 'Escape') closeAll(null);
    });

    // A panel placed over the page would stay put while its mark scrolls away.
    document.addEventListener(
        'scroll',
        () => {
            for (const button of document.querySelectorAll('[data-clips] .hint-button[aria-expanded="true"]')) {
                setOpen(button, false);
            }
        },
        { capture: true, passive: true },
    );
})();
