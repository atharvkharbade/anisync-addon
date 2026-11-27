document.addEventListener('DOMContentLoaded', () => {
    const starter = document.getElementById('configure-starter');
    if (starter && window.bootstrap) {
        const modal = window.bootstrap.Modal.getOrCreateInstance(starter);
        starter.addEventListener('hidden.bs.modal', () => switchTab('accounts', {focus: true}), {once: true});
        document.getElementById('apply-configure-starter').addEventListener('click', () => {
            const preset = starter.querySelector('input:checked').value;
            const preferences = {
                enable_catalogs: preset === 'lists',
                enable_recommendations: preset === 'lists',
                enable_discovery_catalogs: preset === 'discovery',
                enable_search: true,
            };
            for (const tracker of ['mal', 'anilist', 'simkl', 'kitsu']) {
                preferences[tracker + '_sync_progress'] = preset !== 'discovery';
            }
            for (const [id, value] of Object.entries(preferences)) {
                const input = document.getElementById(id);
                if (!input || input.disabled || input.checked === value) continue;
                input.checked = value;
                input.dispatchEvent(new Event('change', {bubbles: true}));
            }
            // Save after the dialog finishes closing so a migrated response can open Install.
            starter.addEventListener('hidden.bs.modal', () => {
                document.getElementById('prefs-form').requestSubmit();
            }, {once: true});
            modal.hide();
        });
        switchTab('accounts');
        modal.show();
    }

    const search = document.getElementById('settings-search');
    const results = document.getElementById('settings-search-results');
    const status = document.getElementById('settings-search-status');
    const index = [];
    for (const button of sectionButtons()) {
        const section = document.getElementById('tab-' + button.dataset.tab);
        const nodes = section.querySelectorAll('.as-row, .form-check, select[aria-label], h3, h6');
        index.push({button, title: button.dataset.label});
        for (const target of nodes) {
            if (target.closest('#drag-drop-catalog-list')) continue;
            const title = target.getAttribute('aria-label') || target.querySelector('label strong, label span, label')?.textContent
                || (target.matches('h3, h6') ? target.textContent : '');
            if (title?.trim()) index.push({button, title: title.trim(), target});
        }
    }

    search.addEventListener('input', () => {
        results.replaceChildren();
        const query = search.value.trim().toLowerCase();
        results.hidden = status.hidden = !query;
        if (!query) return;
        const terms = query.split(/\s+/);
        const matches = index.filter(({button, title, target}) => {
            const text = [button.dataset.label, title, target?.textContent].join(' ').toLowerCase();
            return terms.every(term => text.includes(term));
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
