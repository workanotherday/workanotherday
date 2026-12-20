// The guide's page (wad/guide.html): the section being read marked in the chapters' list.
//
// Which section is being read is marked as the app's sidebar marks its page: the one whose
// heading was last scrolled past the bar, or none, leaving the chapter marked, above the first.
// At the foot of the page, where the last sections cannot reach the bar, the one a link led to
// while it is on the screen, otherwise the last.
(() => {
    const article = document.querySelector('article.guide');
    if (!article) return;

    const sections = [...article.querySelectorAll('h2[id]')];
    const links = [...document.querySelectorAll('.guide-toc-sections a')];

    // A link lands its heading its scroll-margin-top down, give or take a fraction of a pixel. Read
    // each time, as a phone turned on its side has a system bar of another height.
    const bar = () => (sections.length ? parseFloat(getComputedStyle(sections[0]).scrollMarginTop) + 8 : 0);

    // What a link led to, and the section holding it, a subsection's heading included. The guide's
    // anchors are plain ASCII, so the fragment is looked up as the browser gives it.
    const linked = () => {
        const element = location.hash && document.getElementById(location.hash.slice(1));
        if (!element || !article.contains(element)) return null;

        let index = -1;
        sections.forEach((heading, i) => {
            if (heading === element || heading.compareDocumentPosition(element) & Node.DOCUMENT_POSITION_FOLLOWING) {
                index = i;
            }
        });
        return { element, index };
    };

    const current = () => {
        let index = -1;
        const reached = bar();
        sections.forEach((heading, i) => {
            if (heading.getBoundingClientRect().top <= reached) index = i;
        });

        const atFoot = window.innerHeight + window.scrollY >= document.documentElement.scrollHeight - 2;
        if (!atFoot || !sections.length) return index;

        // A chapter that fits on the screen is at its foot from the start: only a link marks a section.
        const link = linked();
        const scrolls = document.documentElement.scrollHeight > window.innerHeight + 2;
        if (!scrolls) return link ? link.index : -1;

        // The linked section until the reader scrolls past it or what the link named leaves the screen.
        const onScreen = link && link.index >= index && link.element.getBoundingClientRect().top < window.innerHeight;
        return onScreen ? link.index : sections.length - 1;
    };

    const mark = () => {
        const index = current();
        links.forEach((link, i) => {
            if (i === index) link.setAttribute('aria-current', 'location');
            else link.removeAttribute('aria-current');
        });
    };

    window.addEventListener('scroll', mark, { passive: true });
    window.addEventListener('hashchange', mark);
    window.addEventListener('resize', mark);
    mark();
})();
