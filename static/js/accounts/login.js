/* A successful login rotates the CSRF token, so never submit the old form twice. */
(() => {
    'use strict';
    const form = document.getElementById('login-form');
    if (!form) return;

    const buttons = Array.from(form.querySelectorAll('[type="submit"]'));
    const labels = buttons.map(button => button.innerHTML);
    let submitting = false;

    form.addEventListener('submit', event => {
        if (submitting) {
            event.preventDefault();
            return;
        }
        if (event.defaultPrevented) return;

        submitting = true;
        form.setAttribute('aria-busy', 'true');
        buttons.forEach(button => {
            button.disabled = true;
            button.textContent = 'Signing in…';
        });
        // Let the browser send the original POST with its CSRF token normally.
    });

    window.addEventListener('pageshow', event => {
        if (event.persisted) {
            // A restored page may contain a CSRF token from before login/logout.
            window.location.reload();
            return;
        }
        submitting = false;
        form.removeAttribute('aria-busy');
        buttons.forEach((button, index) => {
            button.disabled = false;
            button.innerHTML = labels[index];
        });
    });
})();
