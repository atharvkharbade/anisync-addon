/**
 * AniSync Password Visibility Toggle
 * Delegates clicks on .as-password-toggle buttons to toggle sibling password inputs.
 */
(() => {
    'use strict';

    document.addEventListener('click', (event) => {
        const btn = event.target.closest('.as-password-toggle');
        if (!btn) return;
        event.preventDefault();
        const wrap = btn.closest('.as-password-field');
        const input = wrap ? wrap.querySelector('input') : null;
        if (!input) return;

        const isPassword = input.type === 'password';
        input.type = isPassword ? 'text' : 'password';

        const label = isPassword ? 'Hide password' : 'Show password';
        btn.setAttribute('aria-label', label);
        btn.setAttribute('title', label);

        const icon = btn.querySelector('i');
        if (icon) {
            icon.className = isPassword ? 'fa-regular fa-eye-slash' : 'fa-regular fa-eye';
        }
    });
})();
