// A wizard step's differences (wad/_kept_differences.html), kept in the tab's sessionStorage so that
// going back and forth in the wizard shows them again. What an import drew replaces what is kept, or
// clears it where it drew none; the step drawn without an import shows what is kept.
(() => {
    const slot = document.querySelector('[data-keeps]');
    if (!slot) return;

    const key = `differences:${slot.dataset.keeps}`;
    if (slot.dataset.kept === 'new') {
        if (slot.children.length) sessionStorage.setItem(key, slot.innerHTML);
        else sessionStorage.removeItem(key);
    } else if (slot.dataset.kept === 'shown') {
        slot.innerHTML = sessionStorage.getItem(key) ?? '';
    }
})();
