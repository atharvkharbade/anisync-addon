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

    let activeClose = null;

    function enhanceSelect(select) {
        if (!select || select.dataset.asEnhanced === 'true') return;
        // The single-choice menu would show the first option as chosen and drop all but one pick.
        if (select.multiple) {
            select.dataset.asEnhanced = 'true';
            // Plain clicks toggle, so picking several does not need Ctrl/Cmd.
            select.addEventListener('mousedown', (event) => {
                const option = event.target.closest('option');
                if (!option || option.disabled || select.disabled) return;
                event.preventDefault();
                // Not focusing keeps Chrome from painting its pale-blue focused highlight over our style.
                option.selected = !option.selected;
                select.dispatchEvent(new Event('change', { bubbles: true }));
            });
            return;
        }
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

        const SEARCH_THRESHOLD = 10;
        let searchInput = null;
        let emptyEl = null;
        let typeBuffer = '';
        let typeTimer = null;

        function getVisibleEnabledIndices() {
            const optionEls = menu.querySelectorAll('.as-custom-select-option');
            const indices = [];
            optionEls.forEach((el) => {
                if (el.hidden) return;
                const idx = Number(el.dataset.index);
                if (!Number.isNaN(idx) && select.options[idx] && !select.options[idx].disabled) {
                    indices.push(idx);
                }
            });
            return indices;
        }

        function applyFilter(rawQuery) {
            const query = (rawQuery || '').trim().toLowerCase();
            const optionEls = menu.querySelectorAll('.as-custom-select-option');
            let firstMatch = -1;
            let visibleCount = 0;
            optionEls.forEach((el) => {
                const idx = Number(el.dataset.index);
                const text = (select.options[idx]?.text || '').toLowerCase();
                const matches = !query || text.includes(query);
                el.hidden = !matches;
                if (matches) {
                    visibleCount++;
                    if (firstMatch === -1 && !select.options[idx]?.disabled) {
                        firstMatch = idx;
                    }
                }
            });
            if (emptyEl) {
                emptyEl.hidden = visibleCount > 0;
            }
            if (query) {
                focusedIndex = firstMatch;
            } else if (select.selectedIndex >= 0 && !select.options[select.selectedIndex]?.disabled) {
                focusedIndex = select.selectedIndex;
            } else {
                focusedIndex = firstMatch;
            }
            updateFocusedOption();
            if (focusedIndex >= 0) {
                scrollOptionIntoView(focusedIndex);
            }
        }

        function moveFocus(step) {
            const visible = getVisibleEnabledIndices();
            if (!visible.length) return;
            const pos = visible.indexOf(focusedIndex);
            let nextPos;
            if (pos === -1) {
                nextPos = step > 0 ? 0 : visible.length - 1;
            } else {
                nextPos = Math.max(0, Math.min(visible.length - 1, pos + step));
            }
            focusedIndex = visible[nextPos];
            updateFocusedOption();
            scrollOptionIntoView(focusedIndex);
        }

        function handleTypeahead(char, isOpen) {
            clearTimeout(typeTimer);
            const ch = char.toLowerCase();
            const repeated = typeBuffer.length === 1 && typeBuffer === ch;
            typeBuffer = repeated ? ch : typeBuffer + ch;
            typeTimer = setTimeout(() => { typeBuffer = ''; }, 600);

            const options = Array.from(select.options);
            const total = options.length;
            if (!total) return;

            const startIdx = repeated
                ? ((isOpen ? focusedIndex : select.selectedIndex) + 1) % total
                : 0;

            let matchIdx = -1;
            let containsIdx = -1;
            for (let i = 0; i < total; i++) {
                const idx = (startIdx + i) % total;
                const opt = options[idx];
                if (opt.disabled) continue;
                const text = opt.text.trim().toLowerCase();
                if (text.startsWith(typeBuffer)) {
                    matchIdx = idx;
                    break;
                }
                if (containsIdx === -1 && text.includes(typeBuffer)) {
                    containsIdx = idx;
                }
            }
            const target = matchIdx !== -1 ? matchIdx : containsIdx;
            if (target === -1) return;

            if (isOpen) {
                focusedIndex = target;
                updateFocusedOption();
                scrollOptionIntoView(focusedIndex);
            } else {
                selectOption(target);
            }
        }

        function updateFromSelect() {
            trigger.disabled = isSelectDisabled();

            // Rebuild option list
            menu.replaceChildren();
            searchInput = null;
            emptyEl = null;
            const options = Array.from(select.options);
            const selectedOption = select.selectedOptions[0] || options[0];

            labelSpan.textContent = selectedOption ? selectedOption.text : 'Select...';

            if (options.length > SEARCH_THRESHOLD) {
                const searchWrap = document.createElement('div');
                searchWrap.className = 'as-custom-select-search-wrap';
                searchInput = document.createElement('input');
                searchInput.type = 'search';
                searchInput.className = 'as-custom-select-search';
                searchInput.placeholder = 'Search\u2026';
                searchInput.autocomplete = 'off';
                searchInput.spellcheck = false;
                searchInput.setAttribute('aria-label', 'Filter options');
                searchInput.addEventListener('input', () => {
                    applyFilter(searchInput.value);
                });
                searchInput.addEventListener('keydown', (e) => {
                    if (e.key === 'ArrowDown') {
                        e.preventDefault();
                        moveFocus(1);
                    } else if (e.key === 'ArrowUp') {
                        e.preventDefault();
                        moveFocus(-1);
                    } else if (e.key === 'Enter') {
                        e.preventDefault();
                        if (focusedIndex >= 0) {
                            selectOption(focusedIndex);
                            close();
                            trigger.focus();
                        }
                    } else if (e.key === 'Escape') {
                        e.preventDefault();
                        e.stopPropagation();
                        close();
                        trigger.focus();
                    } else if (e.key === 'Tab') {
                        close();
                    }
                });
                searchWrap.appendChild(searchInput);
                menu.appendChild(searchWrap);
            }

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

            if (options.length > SEARCH_THRESHOLD) {
                emptyEl = document.createElement('div');
                emptyEl.className = 'as-custom-select-empty';
                emptyEl.textContent = 'No matches';
                emptyEl.hidden = true;
                menu.appendChild(emptyEl);
            }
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

        // Prevent focus from leaving the trigger (or tripping Bootstrap modal focus traps) when interacting with menu
        menu.addEventListener('mousedown', (e) => {
            if (e.target.closest('.as-custom-select-search')) return;
            e.preventDefault();
        });

        function open() {
            if (trigger.disabled || wrap.classList.contains('is-open')) return;

            // Close any other open dropdowns
            if (activeClose && activeClose !== close) {
                activeClose();
            }

            // Portal menu to closest <dialog> or Bootstrap .modal (so modal FocusTrap allows
            // typing in the search input) or <body> so ancestor transforms never offset fixed coords.
            const portalHost = wrap.closest('dialog, .modal') || document.body;
            if (menu.parentNode !== portalHost) {
                portalHost.appendChild(menu);
            }

            clearTimeout(menu._closeTimer);
            if (menu._onCloseEnd) {
                menu.removeEventListener('transitionend', menu._onCloseEnd);
                menu._onCloseEnd = null;
            }
            if (searchInput && searchInput.value) {
                searchInput.value = '';
                applyFilter('');
            }
            menu.classList.remove('is-closing');
            wrap.classList.add('is-open');
            menu.classList.add('is-open');
            activeClose = close;
            positionMenu();
            window.addEventListener('scroll', onViewportChange, true);
            window.addEventListener('resize', onViewportChange);
            trigger.setAttribute('aria-expanded', 'true');
            focusedIndex = select.selectedIndex;
            updateFocusedOption();
            scrollOptionIntoView(focusedIndex);

            if (searchInput && !window.matchMedia('(pointer: coarse)').matches) {
                requestAnimationFrame(() => {
                    if (wrap.classList.contains('is-open') && searchInput) {
                        searchInput.focus({ preventScroll: true });
                    }
                });
            }
        }

        function onViewportChange(e) {
            if (e && e.type === 'scroll' && (e.target === menu || menu.contains(e.target))) return;
            if (!wrap.classList.contains('is-open')) return;
            const rect = trigger.getBoundingClientRect();
            if (rect.bottom < 0 || rect.top > window.innerHeight) {
                close();
                return;
            }
            positionMenu();
        }

        function positionMenu() {
            // Anchor the floating menu to the trigger in viewport coordinates so it
            // never expands its container or the page scroll area.
            menu.style.removeProperty('--as-select-available');
            const rect = trigger.getBoundingClientRect();
            const gap = 6;
            const margin = 8;
            const viewportHeight = window.innerHeight;
            const viewportWidth = window.innerWidth;

            const spaceBelow = Math.floor(viewportHeight - rect.bottom - gap - margin);
            const spaceAbove = Math.floor(rect.top - gap - margin);
            const naturalHeight = Math.min(280, Math.floor(viewportHeight * 0.42), menu.scrollHeight + 2);
            const openUpward = spaceBelow < Math.min(naturalHeight, 180) && spaceAbove > spaceBelow;

            const width = rect.width;
            const left = Math.max(margin, Math.min(rect.left, viewportWidth - width - margin));
            menu.style.left = left + 'px';
            menu.style.width = width + 'px';
            menu.style.right = 'auto';

            menu.dataset.placement = openUpward ? 'top' : 'bottom';
            if (openUpward) {
                menu.style.top = 'auto';
                menu.style.bottom = (viewportHeight - rect.top + gap) + 'px';
                menu.style.setProperty('--as-select-available', Math.max(0, spaceAbove) + 'px');
            } else {
                menu.style.top = (rect.bottom + gap) + 'px';
                menu.style.bottom = 'auto';
                menu.style.setProperty('--as-select-available', Math.max(0, spaceBelow) + 'px');
            }
        }

        function close() {
            if (!wrap.classList.contains('is-open')) return;
            wrap.classList.remove('is-open');
            if (activeClose === close) activeClose = null;
            window.removeEventListener('scroll', onViewportChange, true);
            window.removeEventListener('resize', onViewportChange);
            trigger.setAttribute('aria-expanded', 'false');
            focusedIndex = -1;
            clearFocusedOption();

            const finalizeClose = () => {
                clearTimeout(menu._closeTimer);
                if (menu._onCloseEnd) {
                    menu.removeEventListener('transitionend', menu._onCloseEnd);
                    menu._onCloseEnd = null;
                }
                if (wrap.classList.contains('is-open')) return;
                menu.classList.remove('is-open', 'is-closing');
                if (menu.parentNode !== wrap) {
                    wrap.appendChild(menu);
                }
                menu.style.removeProperty('top');
                menu.style.removeProperty('bottom');
                menu.style.removeProperty('left');
                menu.style.removeProperty('right');
                menu.style.removeProperty('width');
                menu.style.removeProperty('--as-select-available');
            };

            const reducedMotion = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
            if (reducedMotion || !menu.classList.contains('is-open')) {
                finalizeClose();
                return;
            }
            menu.classList.add('is-closing');
            clearTimeout(menu._closeTimer);
            if (menu._onCloseEnd) {
                menu.removeEventListener('transitionend', menu._onCloseEnd);
            }
            menu._onCloseEnd = (ev) => {
                if (ev.target === menu && ev.propertyName === 'opacity') finalizeClose();
            };
            menu.addEventListener('transitionend', menu._onCloseEnd);
            menu._closeTimer = setTimeout(finalizeClose, 220);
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
                    moveFocus(1);
                }
            } else if (e.key === 'ArrowUp') {
                e.preventDefault();
                if (!isOpen) {
                    open();
                } else {
                    moveFocus(-1);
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
            } else if (e.key.length === 1 && !e.ctrlKey && !e.metaKey && !e.altKey) {
                if (isOpen && searchInput) {
                    searchInput.focus({ preventScroll: true });
                } else {
                    e.preventDefault();
                    handleTypeahead(e.key, isOpen);
                }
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
            if (!wrap.contains(e.target) && !menu.contains(e.target)) {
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
                if (node.nodeType === 1 && !node.classList.contains('as-custom-select-menu')) {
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

    // Smooth open/close for <details> accordions without 60fps height reflow on mobile/touch devices.
    const ACCORDION_EASING = 'cubic-bezier(0.16, 1, 0.3, 1)';
    const MOBILE_ACCORDION_MQ = window.matchMedia('(max-width: 767.98px), (pointer: coarse)');
    document.addEventListener('click', (e) => {
        const summary = e.target.closest('details > summary');
        if (!summary) return;
        const details = summary.parentElement;
        if (!details || details.tagName !== 'DETAILS') return;
        if (e.target.closest('a, button, input, select, textarea') && e.target.closest('a, button, input, select, textarea') !== summary) {
            return;
        }
        if (window.matchMedia('(prefers-reduced-motion: reduce)').matches || typeof details.animate !== 'function') {
            return;
        }

        // On smartphones/touch devices, animating `height` reflows the entire page below on every frame.
        // Toggle layout cleanly in 1 frame and run a lightweight GPU-only fade on open instead.
        if (MOBILE_ACCORDION_MQ.matches) {
            if (!details.open) {
                const contentEls = [...details.children].filter((el) => el !== summary);
                requestAnimationFrame(() => {
                    if (!details.open) return;
                    contentEls.forEach((el) => {
                        el.animate(
                            [{ opacity: 0, transform: 'translateY(-4px)' }, { opacity: 1, transform: 'none' }],
                            { duration: 150, easing: ACCORDION_EASING }
                        );
                    });
                });
            }
            return;
        }

        e.preventDefault();
        if (details._anim) {
            details._anim.cancel();
            details._anim = null;
        }

        const isClosing = details.open && !details._closing;
        const contentEls = [...details.children].filter((el) => el !== summary);

        if (isClosing) {
            details._closing = true;
            const startHeight = details.offsetHeight;
            details.open = false;
            const endHeight = details.offsetHeight;
            details.open = true;
            details.classList.add('is-closing');
            details.style.overflow = 'hidden';
            contentEls.forEach((el) => {
                el.animate([{ opacity: 1 }, { opacity: 0 }], { duration: 150, easing: 'ease-out', fill: 'forwards' });
            });
            const anim = details.animate(
                [{ height: startHeight + 'px' }, { height: Math.max(0, endHeight) + 'px' }],
                { duration: 220, easing: ACCORDION_EASING }
            );
            details._anim = anim;
            anim.onfinish = () => {
                details.open = false;
                details.classList.remove('is-closing');
                details._closing = false;
                details._anim = null;
                details.style.overflow = '';
                contentEls.forEach((el) => el.getAnimations().forEach((a) => a.cancel()));
            };
            anim.oncancel = () => {
                details.classList.remove('is-closing');
                details._closing = false;
                details.style.overflow = '';
                contentEls.forEach((el) => el.getAnimations().forEach((a) => a.cancel()));
            };
        } else {
            details._closing = false;
            details.classList.remove('is-closing');
            const startHeight = details.offsetHeight;
            details.style.overflow = 'hidden';
            details.open = true;
            const endHeight = details.offsetHeight;
            contentEls.forEach((el) => {
                el.animate(
                    [{ opacity: 0, transform: 'translateY(-4px)' }, { opacity: 1, transform: 'none' }],
                    { duration: 200, easing: ACCORDION_EASING }
                );
            });
            const anim = details.animate(
                [{ height: startHeight + 'px' }, { height: endHeight + 'px' }],
                { duration: 240, easing: ACCORDION_EASING }
            );
            details._anim = anim;
            anim.onfinish = () => {
                details._anim = null;
                details.style.overflow = '';
            };
            anim.oncancel = () => {
                details.style.overflow = '';
            };
        }
    });
})();
