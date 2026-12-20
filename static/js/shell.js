// The shell around every page (wad/templates/wad/base.html): the menus that pop up from a button,
// such as the account menu in the header, the lists in the sidebar that fold away, and the
// sidebar's drawer on a phone. The menus and the lists work wherever they are drawn, /design/
// included, which a visitor sees with no sidebar.
(() => {
    const byId = id => document.getElementById(id);

    // A menu is the element its button's aria-controls names, and one is open at a time.
    const menuButtons = () => document.querySelectorAll('[aria-haspopup="menu"][aria-controls]');
    const setMenu = (button, open) => {
        byId(button.getAttribute('aria-controls')).hidden = !open;
        button.setAttribute('aria-expanded', String(open));
    };
    const closeMenus = except => menuButtons().forEach(button => { if (button !== except) setMenu(button, false); });

    // Whether a folding list was last left open, kept until the browser closes in a cookie the
    // server reads, so the next page arrives drawn as it was left (PAGES_OPEN_COOKIE in
    // wad/context_processors.py).
    const rememberList = (key, open) => {
        document.cookie = `wad-nav-${key}=${open ? 'open' : 'folded'}; path=/; samesite=lax`;
    };

    const sidebar = byId('sidebar');
    const underDrawer = document.querySelectorAll('[data-under-drawer]');

    // From md: up the sidebar stands beside the page; below it, it is a drawer.
    const wide = window.matchMedia('(min-width: 48rem)');
    let drawerOpen = false;

    // A closed drawer is off the screen, and out of reach of Tab and of a screen reader with it. An
    // open one is all there is to reach: the page under its backdrop is out of reach instead.
    const setDrawer = open => {
        const wasOpen = drawerOpen;
        drawerOpen = open;
        sidebar.classList.toggle('-translate-x-full', !open);
        sidebar.inert = !open && !wide.matches;
        underDrawer.forEach(each => { each.inert = open; });
        byId('drawer-backdrop').hidden = !open;

        // The focus goes into the drawer as it opens, and back to the button that opened it.
        if (open && !wasOpen) sidebar.querySelector('[data-closes-drawer]').focus();
        if (!open && wasOpen) document.querySelector('[data-opens-drawer]').focus();
    };

    if (sidebar) {
        sidebar.inert = !wide.matches;
        wide.addEventListener('change', () => {
            drawerOpen = false;
            sidebar.classList.add('-translate-x-full');
            sidebar.inert = !wide.matches;
            underDrawer.forEach(each => { each.inert = false; });
            byId('drawer-backdrop').hidden = true;
        });
    }

    document.addEventListener('click', event => {
        const target = event.target.closest('[data-opens-drawer], [data-closes-drawer], [data-toggles], [aria-haspopup="menu"][aria-controls]');
        // A click outside a menu closes it, and so does a link in one, which can lead to a place
        // on the same page that the open menu would cover.
        if (!target) {
            if (!event.target.closest('[role="menu"]') || event.target.closest('[role="menu"] a[href]')) closeMenus();
            return;
        }

        if (target.matches('[data-toggles]')) {
            const open = target.getAttribute('aria-expanded') !== 'true';
            target.setAttribute('aria-expanded', String(open));
            target.querySelector('svg').classList.toggle('rotate-90', open);
            byId(target.dataset.toggles).hidden = !open;
            rememberList(target.dataset.remembers, open);
            return;
        }

        if (target.matches('[data-opens-drawer]')) setDrawer(true);
        if (target.matches('[data-closes-drawer]')) setDrawer(false);
        if (target.matches('[aria-haspopup="menu"]')) {
            closeMenus(target);
            setMenu(target, target.getAttribute('aria-expanded') !== 'true');
        }
    });

    document.addEventListener('keydown', event => {
        if (event.key !== 'Escape') return;

        if (drawerOpen) setDrawer(false);
        menuButtons().forEach(button => {
            if (byId(button.getAttribute('aria-controls')).contains(document.activeElement)) button.focus();
        });
        closeMenus();
    });
})();
