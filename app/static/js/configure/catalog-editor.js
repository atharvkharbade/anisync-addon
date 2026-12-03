function applyCatalogLineup(list, lineup) {
    const gates = [...document.querySelectorAll(
        '#enable_catalogs, #enable_recommendations, #enable_discovery_catalogs, #enable_search'
    )];
    const rows = [...list.querySelectorAll('.catalog-order-item')];
    const byId = new Map(rows.map(row => [row.dataset.id, row]));
    const selected = new Set(lineup.map(row => row.id));
    if (lineup.some(row => !byId.has(row.id))) return;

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

    const order = [...lineup.map(row => byId.get(row.id)), ...rows.filter(row => !selected.has(row.dataset.id))];
    update(new Set(lineup.map(row => row.gate).filter(Boolean)), order, selected);
    return () => update(beforeGates, rows, beforeRows);
}

function initCatalogEditor(list, updateOrder) {
    if (!list) return;
    const rowSelector = '.catalog-order-item:not(.d-none):not(.as-catalog-filtered)';
    const status = document.getElementById('catalog-reorder-status');
    const filter = document.getElementById('catalog-hide-disabled');
    let hideDisabled = false;

    function announceMove(row) {
        updateOrder();
        const rows = [...list.querySelectorAll(rowSelector)];
        status.textContent = row.dataset.defaultName + ' moved to position ' + (rows.indexOf(row) + 1) + ' of ' + rows.length + '.';
        document.dispatchEvent(new Event('configure:changed'));
    }

    function applyFilter() {
        list.querySelectorAll('.catalog-order-item').forEach(row => {
            row.classList.toggle('as-catalog-filtered', hideDisabled && !row.querySelector('.catalog-checkbox').checked);
        });
    }

    filter.addEventListener('click', () => {
        hideDisabled = !hideDisabled;
        filter.querySelector('span').textContent = hideDisabled ? 'Show all' : 'Hide disabled';
        const icon = filter.querySelector('i');
        icon.classList.toggle('fa-eye', hideDisabled);
        icon.classList.toggle('fa-eye-slash', !hideDisabled);
        applyFilter();
    });
    document.addEventListener('configure:changed', applyFilter);
    list.addEventListener('change', applyFilter);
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
        button.focus({preventScroll: true});
        row.scrollIntoView({block: 'nearest'});
    });

    const group = document.getElementById('catalog-visibility-group');
    const watchlists = ['mal', 'anilist', 'simkl', 'kitsu', 'combined'];
    document.querySelectorAll('[data-catalog-visibility]').forEach(button => {
        button.addEventListener('click', () => {
            const sources = group.value === 'watchlists' ? watchlists : [group.value];
            const rows = [...list.querySelectorAll('.catalog-order-item:not(.d-none)')]
                .filter(row => sources.includes(row.dataset.source));
            const show = button.dataset.catalogVisibility === 'on';
            rows.forEach(row => { row.querySelector('.catalog-checkbox').checked = show; });
            if (rows.length) {
                status.textContent = (show ? 'Enabled ' : 'Disabled ') + rows.length + ' catalogs.';
                document.dispatchEvent(new Event('configure:changed'));
            } else {
                status.textContent = 'Enable this catalog group before changing its rows.';
            }
        });
    });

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
