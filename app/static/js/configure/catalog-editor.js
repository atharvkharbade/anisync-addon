function applyCatalogLineup(list, lineup) {
    const gates = [...document.querySelectorAll(
        '#enable_catalogs, #enable_recommendations, #enable_discovery_catalogs, #enable_search'
    )];
    const rows = [...list.querySelectorAll('.catalog-order-item')];
    const byId = new Map(rows.map(row => [row.dataset.id, row]));
    const expandRowIds = row => (Array.isArray(row.ids) && row.ids.length ? row.ids : [row.id]);
    const selectedIds = lineup.flatMap(expandRowIds);
    const selected = new Set(selectedIds);
    if (selectedIds.some(id => !byId.has(id))) return;

    const beforeGates = new Set(gates.filter(gate => gate.checked).map(gate => gate.id));
    const beforeRows = new Set(rows.filter(row => row.querySelector('.catalog-checkbox').checked)
        .map(row => row.dataset.id));
    function update(gateIds, ordered, checked) {
        gates.forEach(gate => { gate.checked = gateIds.has(gate.id); });
        list.dispatchEvent(new Event('configure:lineup-gates'));
        ordered.forEach(row => {
            // Presets only describe the currently available watchlists.
            const hiddenList = row.classList.contains('d-none') &&
                ['mal', 'anilist', 'simkl', 'kitsu', 'combined'].includes(row.dataset.source);
            if (!hiddenList || checked === beforeRows) {
                row.querySelector('.catalog-checkbox').checked = checked.has(row.dataset.id);
            }
            list.append(row);
        });
        document.dispatchEvent(new Event('configure:changed'));
    }

    const order = [...selectedIds.map(id => byId.get(id)), ...rows.filter(row => !selected.has(row.dataset.id))];
    update(new Set(lineup.map(row => row.gate).filter(Boolean)), order, selected);
    return () => update(beforeGates, rows, beforeRows);
}

function initCatalogEditor(list, updateOrder) {
    if (!list) return;
    const rowSelector = '.catalog-order-item:not(.d-none)';
    const status = document.getElementById('catalog-reorder-status');

    function announceMove(row) {
        updateOrder();
        const rows = [...list.querySelectorAll(rowSelector)];
        status.textContent = row.dataset.defaultName + ' moved to position ' + (rows.indexOf(row) + 1) + ' of ' + rows.length + '.';
        document.dispatchEvent(new Event('configure:changed'));
    }

    list.addEventListener('click', event => {
        const button = event.target.closest('button[data-move-catalog], .catalog-config-btn');
        if (!button) return;
        const row = button.closest(rowSelector);
        if (!row) return;
        if (button.matches('.catalog-config-btn')) {
            window.openCatalogConfigModal(row.dataset.id, button);
            return;
        }

        const rows = [...list.querySelectorAll(rowSelector)];
        const moveToTop = button.dataset.moveCatalog === 'first';
        const target = moveToTop ? rows[0] : rows.at(-1);
        if (target === row) return;
        if (moveToTop) target.before(row);
        else target.after(row);
        announceMove(row);
        if (button.offsetParent) button.focus({preventScroll: true});
        row.scrollIntoView({block: 'nearest'});
    });

    // Keyboard reorder: Alt+Up/Down moves the focused row one place.
    list.addEventListener('keydown', event => {
        if (!event.altKey || (event.key !== 'ArrowUp' && event.key !== 'ArrowDown')) return;
        const row = event.target.closest(rowSelector);
        if (!row) return;
        const rows = [...list.querySelectorAll(rowSelector)];
        const index = rows.indexOf(row);
        const neighbour = rows[event.key === 'ArrowUp' ? index - 1 : index + 1];
        event.preventDefault();
        if (!neighbour) return;
        if (event.key === 'ArrowUp') neighbour.before(row);
        else neighbour.after(row);
        event.target.focus({preventScroll: true});
        row.scrollIntoView({block: 'nearest'});
        announceMove(row);
    });

    // One switch per catalog group: shows "n of m shown"; on only when every row is shown.
    const watchlists = ['mal', 'anilist', 'simkl', 'kitsu', 'combined'];
    const groupRows = key => [...list.querySelectorAll(rowSelector)]
        .filter(row => (key === 'watchlists' ? watchlists : [key]).includes(row.dataset.source));
    const groupSwitches = [...document.querySelectorAll('[data-visibility-group]')];

    function syncGroupSwitches() {
        for (const line of groupSwitches) {
            const rows = groupRows(line.dataset.visibilityGroup);
            const shown = rows.filter(row => row.querySelector('.catalog-checkbox').checked).length;
            const toggle = line.querySelector('input');
            const count = line.querySelector('.as-group-visibility-count');
            const text = rows.length
                ? `${shown} of ${rows.length} shown`
                : (line.dataset.visibilityGroup === 'custom' ? 'No catalogs yet' : 'Turned off in settings');
            if (count.textContent !== text) count.textContent = text;
            toggle.checked = rows.length > 0 && shown === rows.length;
            toggle.disabled = rows.length === 0;
            line.classList.toggle('is-disabled', rows.length === 0);
        }
    }

    for (const line of groupSwitches) {
        line.querySelector('input').addEventListener('change', event => {
            const show = event.target.checked;
            const rows = groupRows(line.dataset.visibilityGroup);
            rows.forEach(row => { row.querySelector('.catalog-checkbox').checked = show; });
            status.textContent = (show ? 'Showing ' : 'Hiding ') + rows.length + ' catalogs.';
            syncGroupSwitches();
            document.dispatchEvent(new Event('configure:changed'));
        });
    }
    let isDraggingCatalog = false;

    if (groupSwitches.length) {
        list.addEventListener('change', syncGroupSwitches);
        document.addEventListener('configure:changed', syncGroupSwitches);
        new MutationObserver(() => {
            if (!isDraggingCatalog) syncGroupSwitches();
        }).observe(list, {childList: true, subtree: true, attributes: true, attributeFilter: ['class']});
        syncGroupSwitches();
    }

    // Mini "Reset order" link above the list: appears only when visible rows differ from default,
    // and flips to "Undo reset" right after clicking so accidental taps are reversible.
    const resetBar = document.getElementById('catalog-order-reset-bar');
    const resetBtn = document.getElementById('reset-catalog-order-btn');
    let defaultRank = new Map();
    try {
        const parsed = JSON.parse(list.dataset.defaultOrder || '[]');
        if (Array.isArray(parsed)) {
            parsed.forEach((id, idx) => defaultRank.set(String(id), idx));
        }
    } catch (_) {
        defaultRank = new Map();
    }
    let undoSnapshot = null;
    let internalResetEvent = false;

    function isDefaultOrder() {
        if (!defaultRank.size) return true;
        const rows = [...list.querySelectorAll(rowSelector)];
        let prevRank = -1;
        for (const row of rows) {
            const rank = defaultRank.has(row.dataset.id) ? defaultRank.get(row.dataset.id) : Number.POSITIVE_INFINITY;
            if (rank < prevRank) return false;
            prevRank = rank;
        }
        return true;
    }

    function syncResetButton() {
        if (!resetBar || !resetBtn) return;
        const label = resetBtn.querySelector('span');
        if (undoSnapshot) {
            resetBar.hidden = false;
            resetBtn.dataset.mode = 'undo';
            if (label) label.textContent = 'Undo reset';
        } else if (!isDefaultOrder()) {
            resetBar.hidden = false;
            resetBtn.dataset.mode = 'reset';
            if (label) label.textContent = 'Reset order';
        } else {
            resetBar.hidden = true;
            delete resetBtn.dataset.mode;
            if (label) label.textContent = 'Reset order';
        }
    }

    if (resetBtn) {
        resetBtn.addEventListener('click', () => {
            internalResetEvent = true;
            try {
                if (resetBtn.dataset.mode === 'undo' && undoSnapshot) {
                    undoSnapshot.forEach(row => {
                        if (row.parentNode === list) list.append(row);
                    });
                    undoSnapshot = null;
                    updateOrder();
                    if (status) status.textContent = 'Catalog order restored.';
                    document.dispatchEvent(new Event('configure:changed'));
                } else {
                    const allRows = [...list.querySelectorAll('.catalog-order-item')];
                    undoSnapshot = allRows.slice();
                    const sorted = allRows
                        .map((row, idx) => ({
                            row,
                            idx,
                            rank: defaultRank.has(row.dataset.id) ? defaultRank.get(row.dataset.id) : Number.POSITIVE_INFINITY,
                        }))
                        .sort((a, b) => (a.rank - b.rank) || (a.idx - b.idx))
                        .map(entry => entry.row);
                    sorted.forEach(row => list.append(row));
                    updateOrder();
                    if (status) status.textContent = 'Catalog order reset to default.';
                    document.dispatchEvent(new Event('configure:changed'));
                }
            } finally {
                internalResetEvent = false;
                syncResetButton();
            }
        });
        document.addEventListener('configure:changed', () => {
            if (!internalResetEvent) undoSnapshot = null;
            syncResetButton();
        });
        new MutationObserver(() => {
            if (!isDraggingCatalog) syncResetButton();
        }).observe(list, {childList: true, subtree: true, attributes: true, attributeFilter: ['class']});
        syncResetButton();
    }

    if (window.Sortable) {
        const touch = window.matchMedia('(any-pointer: coarse)').matches;
        const reducedMotion = window.matchMedia('(prefers-reduced-motion: reduce)').matches;

        // On touch devices, drive edge auto-scroll via a VSync-locked rAF loop with instant
        // scrolling and progressive speed instead of SortableJS's 24ms setInterval (which
        // fights Bootstrap's `scroll-behavior: smooth` and stutters on mobile).
        let touchScrollRaf = 0;
        let lastFrameTs = 0;
        let activePointerX = 0;
        let activePointerY = 0;
        let pointerActive = false;

        function onActivePointerMove(evt) {
            const pt = evt.touches && evt.touches[0] ? evt.touches[0] : evt;
            if (typeof pt.clientY === 'number') {
                activePointerX = pt.clientX;
                activePointerY = pt.clientY;
                pointerActive = true;
            }
        }

        function stopTouchAutoScroll() {
            if (touchScrollRaf) {
                cancelAnimationFrame(touchScrollRaf);
                touchScrollRaf = 0;
            }
            pointerActive = false;
            lastFrameTs = 0;
            window.removeEventListener('touchmove', onActivePointerMove, {passive: true});
            window.removeEventListener('pointermove', onActivePointerMove, {passive: true});
        }

        function tickTouchAutoScroll(now) {
            if (!isDraggingCatalog) {
                stopTouchAutoScroll();
                return;
            }
            const dt = lastFrameTs ? Math.min(32, now - lastFrameTs) / 1000 : 0.016;
            lastFrameTs = now;

            if (pointerActive) {
                const vh = window.innerHeight || document.documentElement.clientHeight;
                const zone = Math.min(140, Math.round(vh * 0.18));
                let intensity = 0;
                let dir = 0;
                if (activePointerY < zone) {
                    dir = -1;
                    intensity = Math.min(1, (zone - activePointerY) / zone);
                } else if (activePointerY > vh - zone) {
                    dir = 1;
                    intensity = Math.min(1, (activePointerY - (vh - zone)) / zone);
                }

                if (dir !== 0 && intensity > 0) {
                    // Progressive quadratic ramp: 180 px/s at inner edge -> 1150 px/s near screen edge.
                    const speedPxPerSec = 180 + (intensity * intensity * 970);
                    const delta = dir * speedPxPerSec * dt;
                    const prevY = window.scrollY;
                    window.scrollBy({top: delta, left: 0, behavior: 'instant'});
                    if (window.scrollY !== prevY) {
                        // Nudge SortableJS fallback drag-over check so the placeholder tracks smoothly.
                        document.dispatchEvent(new PointerEvent('pointermove', {
                            bubbles: true,
                            clientX: activePointerX,
                            clientY: activePointerY,
                            pointerType: 'touch',
                            isPrimary: true,
                        }));
                    }
                }
            }
            touchScrollRaf = requestAnimationFrame(tickTouchAutoScroll);
        }

        function startTouchAutoScroll(evt) {
            const orig = evt && evt.originalEvent;
            if (orig) onActivePointerMove(orig);
            window.addEventListener('touchmove', onActivePointerMove, {passive: true});
            window.addEventListener('pointermove', onActivePointerMove, {passive: true});
            lastFrameTs = 0;
            if (!touchScrollRaf) touchScrollRaf = requestAnimationFrame(tickTouchAutoScroll);
        }

        window.Sortable.create(list, {
            draggable: rowSelector,
            handle: '.grip-handle',
            direction: 'vertical',
            forceFallback: true,
            fallbackOnBody: true,
            fallbackClass: 'as-catalog-drag-preview',
            fallbackTolerance: 4,
            scroll: !touch,
            forceAutoScrollFallback: !touch,
            bubbleScroll: !touch,
            scrollSensitivity: 95,
            scrollSpeed: 18,
            // Skip sibling FLIP animations on touch so rapid scrolling never thrashes layout.
            animation: (reducedMotion || touch) ? 0 : 150,
            ghostClass: 'as-catalog-dragging',
            onStart: event => {
                isDraggingCatalog = true;
                document.documentElement.classList.add('as-catalog-drag-active');
                if (touch) startTouchAutoScroll(event);
            },
            onEnd: event => {
                isDraggingCatalog = false;
                document.documentElement.classList.remove('as-catalog-drag-active');
                stopTouchAutoScroll();
                if (event.oldIndex !== event.newIndex) announceMove(event.item);
                if (groupSwitches.length) syncGroupSwitches();
                syncResetButton();
            },
        });
    }
}

document.addEventListener('DOMContentLoaded', () => {
    for (const picker of document.querySelectorAll('.as-exclusion-picker')) {
        const trigger = picker.querySelector('.as-exclusion-trigger');
        const dialog = picker.querySelector('.as-exclusion-dialog');
        const summary = picker.querySelector('.as-exclusion-selection');
        const count = picker.querySelector('.as-exclusion-count');
        const dialogCount = picker.querySelector('.as-exclusion-dialog-count');
        const options = picker.querySelector('.as-exclusion-options');
        const checkboxes = [...options.querySelectorAll('input[type="checkbox"]')];
        const search = picker.querySelector('.as-exclusion-search');
        const clearBtn = picker.querySelector('.as-exclusion-clear');
        const closeBtn = picker.querySelector('.as-exclusion-close');
        const doneBtn = picker.querySelector('.as-exclusion-done');

        function syncSelection() {
            const selected = checkboxes.filter(input => input.checked).map(input => input.value);
            const label = selected.length + ' selected';
            summary.textContent = selected.length ? selected.join(', ') : picker.dataset.emptyLabel;
            count.textContent = label;
            count.hidden = selected.length === 0;
            if (dialogCount) {
                dialogCount.textContent = label;
                dialogCount.hidden = selected.length === 0;
            }
            if (clearBtn) clearBtn.hidden = selected.length === 0;
        }

        function openDialog() {
            if (!dialog || dialog.open) return;
            dialog.showModal();
            if (search) {
                search.value = '';
                search.dispatchEvent(new Event('input'));
                requestAnimationFrame(() => search.focus());
            } else {
                dialog.querySelector('h2[tabindex="-1"]')?.focus({ preventScroll: true });
            }
        }

        function closeDialog() {
            if (dialog?.open) dialog.close();
        }

        trigger?.addEventListener('click', openDialog);
        closeBtn?.addEventListener('click', closeDialog);
        doneBtn?.addEventListener('click', closeDialog);
        dialog?.addEventListener('click', (e) => {
            if (e.target === dialog) closeDialog();
        });

        options.addEventListener('change', syncSelection);

        clearBtn?.addEventListener('click', () => {
            let changed = false;
            for (const input of checkboxes) {
                if (input.checked) {
                    input.checked = false;
                    changed = true;
                }
            }
            if (changed) {
                syncSelection();
                options.dispatchEvent(new Event('change', { bubbles: true }));
            }
        });

        if (search) {
            const noResults = picker.querySelector('.as-exclusion-no-results');
            search.addEventListener('input', () => {
                const query = search.value.trim().toLowerCase();
                let hasMatches = false;
                for (const input of checkboxes) {
                    const matches = input.value.toLowerCase().includes(query);
                    input.parentElement.hidden = !matches;
                    hasMatches ||= matches;
                }
                noResults.hidden = hasMatches;
            });
            search.addEventListener('keydown', event => {
                if (event.key === 'Enter') event.preventDefault();
            });
        }
    }
});
