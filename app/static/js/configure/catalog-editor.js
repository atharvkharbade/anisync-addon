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
            row.querySelector('.catalog-checkbox').checked = checked.has(row.dataset.id);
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
    if (groupSwitches.length) {
        list.addEventListener('change', syncGroupSwitches);
        document.addEventListener('configure:changed', syncGroupSwitches);
        new MutationObserver(syncGroupSwitches)
            .observe(list, {childList: true, subtree: true, attributes: true, attributeFilter: ['class']});
        syncGroupSwitches();
    }

    if (window.Sortable) {
        const touch = window.matchMedia('(any-pointer: coarse)').matches;
        window.Sortable.create(list, {
            draggable: rowSelector,
            handle: '.grip-handle',
            direction: 'vertical',
            forceFallback: touch,
            fallbackOnBody: touch,
            fallbackClass: 'as-catalog-drag-preview',
            fallbackTolerance: 4,
            animation: window.matchMedia('(prefers-reduced-motion: reduce)').matches ? 0 : (touch ? 90 : 150),
            ghostClass: 'as-catalog-dragging',
            onEnd: event => {
                if (event.oldIndex !== event.newIndex) announceMove(event.item);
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
