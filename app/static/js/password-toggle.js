/**
 * Toggle secret inputs and clear them when an account dialog closes.
 */
(() => {
    'use strict';

    function setVisible(button, input, visible) {
        input.type = visible ? 'text' : 'password';
        const label = (visible ? 'Hide ' : 'Show ') + (button.dataset.secretLabel || 'password');
        button.setAttribute('aria-label', label);
        button.setAttribute('title', label);
        const icon = button.querySelector('i');
        if (icon) icon.className = visible ? 'fa-regular fa-eye-slash' : 'fa-regular fa-eye';
    }

    document.addEventListener('click', event => {
        const button = event.target.closest('.as-password-toggle');
        const input = button?.closest('.as-password-field')?.querySelector('input');
        if (!input) return;
        event.preventDefault();
        setVisible(button, input, input.type === 'password');
    });

    function resetSecrets(event) {
        for (const field of event.target.querySelectorAll('.as-password-field')) {
            const button = field.querySelector('.as-password-toggle');
            const input = field.querySelector('input');
            if (!button || !input) continue;
            input.value = '';
            setVisible(button, input, false);
        }
    }

    document.addEventListener('hidden.bs.modal', event => {
        if (event.target.matches('.as-auth-dialog')) resetSecrets(event);
    });
    document.addEventListener('auth:reset-secrets', resetSecrets);
})();
