// What a page asking for a security key (wad/templates/mfa/webauthn/) shows when the browser could
// not use one: the key was not touched in time, the request was cancelled, or the key is not one
// of the account's. allauth's script (mfa/js/webauthn.js) reports it as an `allauth.error` event,
// and otherwise only logs it, leaving the button looking as if nothing happened.
//
// The page's notice (`security-key-error`) shows, its words written in again so a screen reader
// says them on every failure, not only the first. Adding a key the account already has, which the
// browser refuses as an InvalidStateError, says so where the page names words for it.
(() => {
    document.addEventListener('allauth.error', (event) => {
        const notice = document.getElementById('security-key-error');
        if (!notice) return;

        event.preventDefault();
        const alreadyAdded = event.detail.exception?.name === 'InvalidStateError';
        const text = (alreadyAdded && notice.dataset.alreadyAdded) || notice.dataset.text;
        notice.textContent = '';
        notice.hidden = false;
        requestAnimationFrame(() => {
            notice.textContent = text;
        });
    });
})();
