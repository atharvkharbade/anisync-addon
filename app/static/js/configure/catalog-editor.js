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
    update(new Set(lineup.map(row => row.gate)), order, selected);
    return () => update(beforeGates, rows, beforeRows);
}

function initCatalogEditor(list, updateOrder) {
    if (!list) return;
    const rowSelector = '.catalog-order-item:not(.d-none):not(.as-catalog-filtered)';
    const status = document.getElementById('catalog-reorder-status');
    const filter = document.getElementById('catalog-hide-disabled');

    function announceMove(row) {
        updateOrder();
        const rows = [...list.querySelectorAll(rowSelector)];
        status.textContent = row.dataset.defaultName + ' moved to position ' + (rows.indexOf(row) + 1) + ' of ' + rows.length + '.';
        document.dispatchEvent(new Event('configure:changed'));
    }

    function applyFilter() {
        list.querySelectorAll('.catalog-order-item').forEach(row => {
            row.classList.toggle('as-catalog-filtered', filter.checked && !row.querySelector('.catalog-checkbox').checked);
        });
    }

    filter.addEventListener('change', applyFilter);
    document.addEventListener('configure:changed', applyFilter);
    list.addEventListener('change', applyFilter);
    list.addEventListener('click', event => {
        const button = event.target.closest('button[data-move-catalog]');
        if (!button) return;
        const row = button.closest('.catalog-order-item');
        const rows = [...list.querySelectorAll(rowSelector)];
        const index = rows.indexOf(row);
        const direction = button.dataset.moveCatalog;
        const destination = {up: index - 1, down: index + 1, first: 0, last: rows.length - 1}[direction];
        const target = rows[destination];
        if (!target || target === row) return;
        if (destination < index) target.before(row);
        else target.after(row);
        announceMove(row);
        button.focus();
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
        window.Sortable.create(list, {
            draggable: rowSelector,
            handle: '.grip-handle',
            delay: 200,
            delayOnTouchOnly: true,
            touchStartThreshold: 4,
            animation: window.matchMedia('(prefers-reduced-motion: reduce)').matches ? 0 : 150,
            ghostClass: 'as-catalog-dragging',
            onEnd: event => {
                if (event.oldIndex !== event.newIndex) announceMove(event.item);
            },
        });
    }
}
