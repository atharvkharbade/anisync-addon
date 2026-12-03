document.addEventListener('DOMContentLoaded', () => {
    const search = document.getElementById('settings-search');
    const results = document.getElementById('settings-search-results');
    const status = document.getElementById('settings-search-status');
    const index = [];
    const presets = document.getElementById('run-setup-again');
    if (presets) index.push({button: presets, title: presets.getAttribute('aria-label'), keywords: 'setup starting lineup'});
    for (const button of sectionButtons()) {
        const section = document.getElementById('tab-' + button.dataset.tab);
        const nodes = section.querySelectorAll('.as-row, .form-check, select[aria-label], h2, h3, h6');
        index.push({button, title: button.dataset.label});
        for (const target of nodes) {
            if (target.closest('#drag-drop-catalog-list')) continue;
            const title = target.getAttribute('aria-label')
                || (target.querySelector('label strong') || target.querySelector('label span') || target.querySelector('label'))?.textContent
                || (target.matches('h2, h3, h6') ? target.textContent : '');
            if (title?.trim()) index.push({button, title: title.trim(), target});
        }
        for (const target of section.querySelectorAll('.catalog-order-item[data-id]')) {
            index.push({button, target, catalog: true});
        }
    }

    search.addEventListener('input', () => {
        results.replaceChildren();
        const query = search.value.trim().toLowerCase();
        results.hidden = status.hidden = !query;
        if (!query) return;
        const terms = query.split(/\s+/);
        const matches = index.flatMap(entry => {
            const {button, target, catalog} = entry;
            if (catalog && target.matches('.d-none, .as-catalog-filtered')) return [];
            const title = catalog ? target.querySelector('.catalog-item-title').textContent.trim() : entry.title;
            const keywords = catalog ? target.dataset.defaultName : entry.keywords || target?.textContent;
            const text = [button.dataset.label, title, keywords].join(' ').toLowerCase();
            return terms.every(term => text.includes(term)) ? [{...entry, title}] : [];
        }).slice(0, 10);
        status.textContent = matches.length ? '' : 'No matching settings.';
        for (const {button, title, target} of matches) {
            const item = document.createElement('li');
            const open = document.createElement('button');
            open.type = 'button';
            open.className = 'as-btn';
            open.textContent = target ? title + ' · ' + button.dataset.label : title;
            open.addEventListener('click', () => {
                search.value = '';
                search.dispatchEvent(new Event('input'));
                if (!button.dataset.tab) {
                    button.click();
                    return;
                }
                for (let details = target?.closest('details'); details; details = details.parentElement.closest('details')) {
                    details.open = true;
                }
                switchTab(button.dataset.tab, {focus: true});
                if (target?.getClientRects().length) {
                    const control = target.matches('select') ? target : target.querySelector('input:not([type=hidden]), select, button');
                    control?.focus();
                    target.scrollIntoView({block: 'center'});
                }
            });
            item.append(open);
            results.append(item);
        }
        results.hidden = !matches.length;
    });
    search.addEventListener('keydown', event => {
        if (event.key === 'Enter') results.querySelector('button')?.click();
        else if (event.key === 'Escape') {
            search.value = '';
            search.dispatchEvent(new Event('input'));
        }
    });
});
