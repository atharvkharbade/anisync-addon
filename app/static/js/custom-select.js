/**
 * AniSync Minimalist Custom Dropdowns ("The Obsidian Ledger")
 * Progressive enhancement for <select class="as-select"> and <select class="form-select">.
 * Preserves the underlying <select> for form submissions and event listeners.
 */
(() => {
    'use strict';

    const CHECKMARK_SVG = `<svg class="as-custom-select-check" viewBox="0 0 16 16" width="14" height="14" aria-hidden="true">
        <path d="M13.854 3.646a.5.5 0 0 1 0 .708l-7 7a.5.5 0 0 1-.708 0l-3.5-3.5a.5.5 0 1 1 .708-.708L6.5 10.293l6.646-6.647a.5.5 0 0 1 .708 0z" fill="currentColor"/>
    </svg>`;

    const CHEVRON_SVG = `<svg class="as-custom-select-arrow" viewBox="0 0 16 16" width="14" height="14" aria-hidden="true">
        <path d="M3.204 5.757a.75.75 0 0 1 1.06 0L8 9.493l3.736-3.736a.75.75 0 1 1 1.06 1.06l-4.266 4.267a.75.75 0 0 1-1.06 0L3.204 6.817a.75.75 0 0 1 0-1.06z" fill="currentColor"/>
    </svg>`;

    function enhanceSelect(select) {
        if (!select || select.dataset.asEnhanced === 'true') return;
        select.dataset.asEnhanced = 'true';

        // Create outer container
        const wrap = document.createElement('div');
        wrap.className = 'as-custom-select-wrap';
        if (select.id) wrap.dataset.for = select.id;

        // Copy spacing/layout classes from the original select
        const origClasses = select.className.split(/\s+/);
        for (const cls of origClasses) {
            if (/^m[btyse]?-/.test(cls) || cls === 'w-100') {
                wrap.classList.add(cls);
            }
        }

        // Insert wrapper into DOM and move select inside it
        select.parentNode.insertBefore(wrap, select);
        wrap.appendChild(select);

        // Hide native select visually
        select.classList.add('as-native-select-hidden');
        select.setAttribute('tabindex', '-1');
        select.setAttribute('aria-hidden', 'true');

        // Create custom trigger button
        const trigger = document.createElement('button');
        trigger.type = 'button';
        trigger.className = 'as-custom-select-trigger';
        trigger.setAttribute('aria-haspopup', 'listbox');
        trigger.setAttribute('aria-expanded', 'false');

        const labelSpan = document.createElement('span');
        labelSpan.className = 'as-custom-select-label';
        trigger.appendChild(labelSpan);

        const arrowWrap = document.createElement('span');
        arrowWrap.className = 'as-custom-select-arrow-wrap';
        arrowWrap.innerHTML = CHEVRON_SVG;
        trigger.appendChild(arrowWrap);

        wrap.appendChild(trigger);

        // Create custom dropdown menu
        const menu = document.createElement('div');
        menu.className = 'as-custom-select-menu';
        menu.setAttribute('role', 'listbox');
        menu.setAttribute('tabindex', '-1');
        wrap.appendChild(menu);

        let focusedIndex = -1;

        function isSelectDisabled() {
            return select.disabled || Boolean(select.closest('fieldset:disabled'));
        }

        function updateFromSelect() {
            trigger.disabled = isSelectDisabled();

            // Rebuild option list
            menu.replaceChildren();
            const options = Array.from(select.options);
            const selectedOption = select.selectedOptions[0] || options[0];

            labelSpan.textContent = selectedOption ? selectedOption.text : 'Select...';

            options.forEach((opt, idx) => {
                const optEl = document.createElement('div');
                optEl.className = 'as-custom-select-option';
                optEl.setAttribute('role', 'option');
                optEl.dataset.value = opt.value;
                optEl.dataset.index = String(idx);

                const isSelected = opt === selectedOption;
                optEl.setAttribute('aria-selected', isSelected ? 'true' : 'false');
                if (isSelected) optEl.classList.add('is-selected');
                if (opt.disabled) {
                    optEl.setAttribute('aria-disabled', 'true');
                    optEl.classList.add('is-disabled');
                }

                const textSpan = document.createElement('span');
                textSpan.className = 'as-custom-select-text';
                textSpan.textContent = opt.text;
                optEl.appendChild(textSpan);

                const checkSpan = document.createElement('span');
                checkSpan.className = 'as-custom-select-check-wrap';
                checkSpan.innerHTML = CHECKMARK_SVG;
                optEl.appendChild(checkSpan);

                optEl.addEventListener('click', (e) => {
                    e.stopPropagation();
                    if (opt.disabled) return;
                    selectOption(idx);
                    close();
                    trigger.focus();
                });

                menu.appendChild(optEl);
            });
        }

        function selectOption(index) {
            const options = Array.from(select.options);
            if (index < 0 || index >= options.length) return;
            const targetOpt = options[index];
            if (targetOpt.disabled) return;

            if (select.selectedIndex !== index) {
                select.selectedIndex = index;
                select.dispatchEvent(new Event('change', { bubbles: true }));
                select.dispatchEvent(new Event('input', { bubbles: true }));
            }
            updateFromSelect();
        }

        function open() {
            if (trigger.disabled || wrap.classList.contains('is-open')) return;

            // Close any other open dropdowns
            document.querySelectorAll('.as-custom-select-wrap.is-open').forEach((other) => {
                if (other !== wrap) other.classList.remove('is-open');
                const otherTrigger = other.querySelector('.as-custom-select-trigger');
                if (otherTrigger) otherTrigger.setAttribute('aria-expanded', 'false');
            });

            positionMenu();

            wrap.classList.add('is-open');
            trigger.setAttribute('aria-expanded', 'true');
            focusedIndex = select.selectedIndex;
            updateFocusedOption();
            scrollOptionIntoView(focusedIndex);
        }

        function positionMenu() {
            const preferAbove = select.dataset.menuPlacement === 'top';
            if (preferAbove && trigger.getBoundingClientRect().top < 140) {
                trigger.scrollIntoView({block: 'center', behavior: 'instant'});
            }
            const rect = trigger.getBoundingClientRect();
            let top = 0;
            let bottom = window.innerHeight;
            // Scrollable dialogs and panels can clip a menu before it reaches the viewport edge.
            for (let parent = wrap.parentElement; parent && parent !== document.body; parent = parent.parentElement) {
                if (getComputedStyle(parent).overflowY === 'visible') continue;
                const bounds = parent.getBoundingClientRect();
                const contentTop = bounds.top + parent.clientTop;
                top = Math.max(top, contentTop);
                bottom = Math.min(bottom, contentTop + parent.clientHeight);
            }
            const spaceBelow = bottom - rect.bottom;
            const spaceAbove = rect.top - top;
            const openUpward = preferAbove || (spaceBelow < 286 && spaceAbove > spaceBelow);
            wrap.classList.toggle('is-open-upward', openUpward);
            menu.style.setProperty('--as-select-menu-space', Math.max(0, (openUpward ? spaceAbove : spaceBelow) - 6) + 'px');
        }

        function close() {
            if (!wrap.classList.contains('is-open')) return;
            wrap.classList.remove('is-open');
            trigger.setAttribute('aria-expanded', 'false');
            focusedIndex = -1;
            clearFocusedOption();
        }

        function toggle() {
            if (wrap.classList.contains('is-open')) {
                close();
            } else {
                open();
            }
        }

        function updateFocusedOption() {
            clearFocusedOption();
            const allOptionEls = menu.querySelectorAll('.as-custom-select-option');
            if (allOptionEls[focusedIndex]) {
                allOptionEls[focusedIndex].classList.add('is-focused');
            }
        }

        function clearFocusedOption() {
            menu.querySelectorAll('.as-custom-select-option.is-focused').forEach((el) => {
                el.classList.remove('is-focused');
            });
        }

        function scrollOptionIntoView(index) {
            const option = menu.querySelectorAll('.as-custom-select-option')[index];
            if (!option) return;
            const optionBounds = option.getBoundingClientRect();
            const top = menu.getBoundingClientRect().top + menu.clientTop;
            const bottom = top + menu.clientHeight;
            if (optionBounds.top < top) menu.scrollTop += optionBounds.top - top;
            else if (optionBounds.bottom > bottom) menu.scrollTop += optionBounds.bottom - bottom;
        }

        // Trigger click & keyboard interactions
        trigger.addEventListener('click', (e) => {
            e.preventDefault();
            e.stopPropagation();
            toggle();
        });

        trigger.addEventListener('keydown', (e) => {
            const isOpen = wrap.classList.contains('is-open');
            const total = select.options.length;

            if (e.key === 'ArrowDown') {
                e.preventDefault();
                if (!isOpen) {
                    open();
                } else {
                    let next = focusedIndex + 1;
                    while (next < total && select.options[next]?.disabled) next++;
                    if (next < total) {
                        focusedIndex = next;
                        updateFocusedOption();
                        scrollOptionIntoView(focusedIndex);
                    }
                }
            } else if (e.key === 'ArrowUp') {
                e.preventDefault();
                if (!isOpen) {
                    open();
                } else {
                    let prev = focusedIndex - 1;
                    while (prev >= 0 && select.options[prev]?.disabled) prev--;
                    if (prev >= 0) {
                        focusedIndex = prev;
                        updateFocusedOption();
                        scrollOptionIntoView(focusedIndex);
                    }
                }
            } else if (e.key === 'Enter' || e.key === ' ') {
                e.preventDefault();
                if (isOpen) {
                    if (focusedIndex >= 0) {
                        selectOption(focusedIndex);
                    }
                    close();
                } else {
                    open();
                }
            } else if (e.key === 'Escape') {
                if (isOpen) {
                    e.preventDefault();
                    e.stopPropagation();
                    close();
                }
            } else if (e.key === 'Tab') {
                if (isOpen) close();
            }
        });

        // Label click forwarding
        if (select.id) {
            const label = document.querySelector(`label[for="${select.id}"]`);
            if (label) {
                label.addEventListener('click', (e) => {
                    e.preventDefault();
                    trigger.focus();
                    toggle();
                });
            }
        }

        // Global click outside to dismiss
        document.addEventListener('click', (e) => {
            if (!wrap.contains(e.target)) {
                close();
            }
        });

        // Sync on native changes
        select.addEventListener('change', updateFromSelect);

        // MutationObserver to watch for options being added, removed, or modified
        const observer = new MutationObserver(() => {
            updateFromSelect();
        });
        observer.observe(select, {
            childList: true,
            subtree: true,
            attributes: true,
            attributeFilter: ['disabled', 'selected']
        });

        // Watch closest fieldset for disabled/hidden changes
        const fieldset = select.closest('fieldset');
        if (fieldset) {
            const fsObserver = new MutationObserver(() => {
                trigger.disabled = isSelectDisabled();
            });
            fsObserver.observe(fieldset, { attributes: true, attributeFilter: ['disabled', 'hidden'] });
        }

        // Form reset handler
        const form = select.form;
        if (form) {
            form.addEventListener('reset', () => {
                setTimeout(updateFromSelect, 0);
            });
        }

        // Proxy value & selectedIndex setters to update custom select UI when set via JS
        try {
            const valueDesc = Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, 'value');
            if (valueDesc && valueDesc.set) {
                Object.defineProperty(select, 'value', {
                    get() {
                        return valueDesc.get.call(this);
                    },
                    set(val) {
                        valueDesc.set.call(this, val);
                        updateFromSelect();
                    },
                    configurable: true
                });
            }

            const indexDesc = Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, 'selectedIndex');
            if (indexDesc && indexDesc.set) {
                Object.defineProperty(select, 'selectedIndex', {
                    get() {
                        return indexDesc.get.call(this);
                    },
                    set(idx) {
                        indexDesc.set.call(this, idx);
                        updateFromSelect();
                    },
                    configurable: true
                });
            }
        } catch (e) {
            // Ignore if property redefinition is restricted
        }

        // Initial setup
        updateFromSelect();
    }

    function initAll() {
        document.querySelectorAll('select.as-select, select.form-select').forEach(enhanceSelect);
    }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', initAll);
    } else {
        initAll();
    }

    // Auto-enhance newly added selects via DOM mutations
    const bodyObserver = new MutationObserver((mutations) => {
        for (const mut of mutations) {
            for (const node of mut.addedNodes) {
                if (node.nodeType === 1) {
                    if (node.matches && node.matches('select.as-select, select.form-select')) {
                        enhanceSelect(node);
                    } else if (node.querySelectorAll) {
                        node.querySelectorAll('select.as-select, select.form-select').forEach(enhanceSelect);
                    }
                }
            }
        }
    });
    bodyObserver.observe(document.documentElement, { childList: true, subtree: true });

    window.enhanceSelect = enhanceSelect;
    window.initCustomSelects = initAll;
})();
