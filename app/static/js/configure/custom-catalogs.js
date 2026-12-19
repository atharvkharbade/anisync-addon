// Imported custom catalogs modal & row management (signed-in users only).
document.addEventListener('DOMContentLoaded', () => {
    const modalEl = document.getElementById('customCatalogModal');
    const jsonInput = document.getElementById('custom_catalogs_json');
    const listEl = document.getElementById('drag-drop-catalog-list');
    const addBtnTrigger = document.getElementById('add-custom-catalog-btn');
    const rowActionsTemplate = document.getElementById('imported-catalog-row-actions');
    if (!modalEl || !jsonInput || !listEl || !rowActionsTemplate) return;

    const MAX_CUSTOM = 20;
    const KIND_LABELS = {
        anilist_user: 'AniList user list',
        mal_user: 'MAL user list',
        anilist_search: 'AniList search',
        mdblist: 'MDBList',
        tmdb_streaming: 'Streaming service',
    };

    const step1 = document.getElementById('cc-step-1');
    const step2 = document.getElementById('cc-step-2');
    const backBtn = document.getElementById('cc-back-btn');
    const kindLabel = document.getElementById('cc-kind-label');
    const nameInput = document.getElementById('cc-name');
    const errBox = document.getElementById('cc-error');
    const previewBox = document.getElementById('cc-preview-box');
    const previewMsg = document.getElementById('cc-preview-msg');
    const previewPosters = document.getElementById('cc-preview-posters');
    const previewBtn = document.getElementById('cc-preview-btn');
    const addBtn = document.getElementById('cc-add-btn');
    const alListMode = document.getElementById('cc-al-list-mode');
    const alCustomWrap = document.getElementById('cc-al-custom-name-wrap');
    const mdbKeyModal = document.getElementById('cc-mdb-apikey');
    const mdbKeyHidden = document.getElementById('mdblist_api_key');
    const mdbKeySaved = document.getElementById('cc-mdb-saved');
    const tmdbRegionSelect = document.getElementById('cc-tmdb-region');
    const tmdbProviderSelect = document.getElementById('cc-tmdb-provider');
    const tmdbMediaSelect = document.getElementById('cc-tmdb-media');
    const contentRegionSelect = document.getElementById('content_region');
    const alDateRange = document.getElementById('cc-al-date-range');
    const alRangeDaysWrap = document.getElementById('cc-al-range-days-wrap');
    const alRangeDays = document.getElementById('cc-al-range-days');
    const alSeasonFields = ['cc-al-season', 'cc-al-season-year', 'cc-al-year-from', 'cc-al-year-to']
        .map(id => document.getElementById(id))
        .filter(Boolean);

    let selectedKind = '';
    let selectedGenres = [];
    let selectedTags = [];
    let pendingCounter = 0;
    let previewing = false;
    let removeKey = false;
    let nameEdited = false;
    let tmdbLoadCounter = 0;

    function syncKeyDraft() {
        mdbKeyHidden.value = mdbKeyModal.value.trim();
        mdbKeyHidden.disabled = !removeKey && !mdbKeyHidden.value;
        for (const [id, hidden] of [
            ['cc-mdb-key-present', removeKey], ['cc-mdb-key-removing', !removeKey],
            ['cc-mdb-remove-label', removeKey], ['cc-mdb-keep-label', !removeKey],
        ]) {
            document.getElementById(id).hidden = hidden;
        }
        document.dispatchEvent(new CustomEvent('configure:changed'));
    }

    mdbKeyModal.addEventListener('input', () => {
        removeKey = false;
        syncKeyDraft();
    });
    document.getElementById('cc-mdb-remove-key').addEventListener('click', () => {
        mdbKeyModal.value = '';
        removeKey = !removeKey;
        syncKeyDraft();
    });

    modalEl.addEventListener('hide.bs.modal', event => {
        if (previewing) event.preventDefault();
    });

    function readEntries() {
        try {
            const parsed = JSON.parse(jsonInput.value || '[]');
            return Array.isArray(parsed) ? parsed : [];
        } catch {
            return [];
        }
    }

    function writeEntries(entries) {
        jsonInput.value = JSON.stringify(entries);
        if (typeof window.updateCatalogOrderInput === 'function') {
            window.updateCatalogOrderInput();
        }
        document.dispatchEvent(new CustomEvent('configure:changed'));
    }

    function showError(msg) {
        if (!msg) {
            errBox.hidden = true;
            errBox.textContent = '';
            return;
        }
        errBox.textContent = msg;
        errBox.hidden = false;
    }

    function resetPreview() {
        previewBox.hidden = true;
        previewMsg.textContent = '';
        previewPosters.replaceChildren();
    }

    function syncTmdbDefaultName() {
        if (selectedKind !== 'tmdb_streaming' || nameEdited || !tmdbProviderSelect) return;
        const selected = tmdbProviderSelect.selectedOptions && tmdbProviderSelect.selectedOptions[0];
        if (selected && selected.textContent) {
            nameInput.value = `Anime on ${selected.textContent}`;
        }
    }

    async function loadTmdbProviders() {
        if (!tmdbProviderSelect || !tmdbMediaSelect) return;
        const reqId = ++tmdbLoadCounter;
        const media = tmdbMediaSelect.value || 'both';
        const region = contentRegionSelect?.value || 'US';
        tmdbProviderSelect.replaceChildren();
        tmdbProviderSelect.disabled = true;
        let hasProviders = false;
        try {
            const url = `/custom-catalog/tmdb-providers?media=${encodeURIComponent(media)}&region=${encodeURIComponent(region)}`;
            const resp = await fetch(url, {headers: {'Accept': 'application/json'}});
            const data = await resp.json();
            if (reqId !== tmdbLoadCounter) return;
            if (!resp.ok || !data.ok || !Array.isArray(data.providers)) {
                showError((data && data.error) || 'Could not load streaming providers.');
                return;
            }
            if (data.providers.length === 0) {
                const emptyOpt = document.createElement('option');
                emptyOpt.value = '';
                emptyOpt.textContent = 'No streaming services with anime in this region';
                tmdbProviderSelect.replaceChildren(emptyOpt);
                showError('No streaming services with anime were found in this region.');
                return;
            }
            hasProviders = true;
            const opts = data.providers.map(provider => {
                const opt = document.createElement('option');
                opt.value = String(provider.provider_id);
                opt.textContent = String(provider.provider_name || '');
                return opt;
            });
            tmdbProviderSelect.replaceChildren(...opts);
            showError('');
            syncTmdbDefaultName();
        } catch {
            if (reqId === tmdbLoadCounter) {
                showError('Network error while loading streaming providers.');
            }
        } finally {
            if (reqId === tmdbLoadCounter) tmdbProviderSelect.disabled = !hasProviders;
        }
    }

    nameInput.addEventListener('input', () => {
        nameEdited = Boolean(nameInput.value.trim());
    });
    if (tmdbProviderSelect) {
        tmdbProviderSelect.addEventListener('change', () => {
            resetPreview();
            syncTmdbDefaultName();
        });
    }
    if (tmdbMediaSelect) {
        tmdbMediaSelect.addEventListener('change', () => {
            resetPreview();
            if (selectedKind === 'tmdb_streaming') loadTmdbProviders();
        });
    }
    if (tmdbRegionSelect) {
        tmdbRegionSelect.addEventListener('change', () => {
            if (contentRegionSelect && contentRegionSelect.value !== tmdbRegionSelect.value) {
                contentRegionSelect.value = tmdbRegionSelect.value;
                contentRegionSelect.dispatchEvent(new Event('change', {bubbles: true}));
                return;
            }
            if (modalEl.classList.contains('show') && selectedKind === 'tmdb_streaming') {
                resetPreview();
                loadTmdbProviders();
            }
        });
    }
    if (contentRegionSelect) {
        contentRegionSelect.addEventListener('change', () => {
            if (tmdbRegionSelect && tmdbRegionSelect.value !== contentRegionSelect.value) {
                tmdbRegionSelect.value = contentRegionSelect.value;
                tmdbRegionSelect.dispatchEvent(new Event('change', {bubbles: true}));
                return;
            }
            if (modalEl.classList.contains('show') && selectedKind === 'tmdb_streaming') {
                resetPreview();
                loadTmdbProviders();
            }
        });
    }

    function syncAnilistDateRange() {
        if (!alDateRange || !alRangeDaysWrap) return;
        const hasRange = Boolean(alDateRange.value);
        alRangeDaysWrap.hidden = !hasRange;
        alSeasonFields.forEach(el => { el.disabled = hasRange; });
    }
    if (alDateRange) {
        alDateRange.addEventListener('change', () => {
            resetPreview();
            syncAnilistDateRange();
        });
    }

    const builtinBindings = [
        ['cc-builtin-discover', 'enable_discovery_catalogs'],
        ['cc-builtin-recs', 'enable_recommendations'],
    ].map(([modalId, realId]) => ({
        modalInput: document.getElementById(modalId),
        realInput: document.getElementById(realId),
    })).filter(pair => pair.modalInput && pair.realInput);

    const builtinRecCustomize = document.getElementById('cc-builtin-rec-customize');
    const builtinRecModalInput = document.getElementById('cc-builtin-recs');

    function syncBuiltinRecCustomize() {
        if (!builtinRecCustomize || !builtinRecModalInput) return;
        builtinRecCustomize.hidden = !builtinRecModalInput.checked;
    }

    function syncBuiltinToggles() {
        builtinBindings.forEach(({modalInput, realInput}) => {
            modalInput.checked = Boolean(realInput.checked);
            modalInput.disabled = Boolean(realInput.disabled);
        });
        syncBuiltinRecCustomize();
    }

    builtinBindings.forEach(({modalInput, realInput}) => {
        modalInput.addEventListener('change', () => {
            if (realInput.checked !== modalInput.checked) {
                realInput.checked = modalInput.checked;
                realInput.dispatchEvent(new Event('change', {bubbles: true}));
            }
            syncBuiltinRecCustomize();
        });
        realInput.addEventListener('change', () => {
            modalInput.checked = Boolean(realInput.checked);
            syncBuiltinRecCustomize();
        });
    });

    if (builtinRecCustomize) {
        builtinRecCustomize.addEventListener('click', () => {
            if (window.bootstrap && window.bootstrap.Modal) {
                window.bootstrap.Modal.getOrCreateInstance(modalEl).hide();
            }
            if (typeof window.switchTab === 'function') {
                window.switchTab('recommendations', {focus: true});
            }
        });
    }

    function openStep1() {
        selectedKind = '';
        step1.hidden = false;
        step2.hidden = true;
        showError('');
        resetPreview();
        syncBuiltinToggles();
    }

    function openStep2(kind) {
        selectedKind = kind;
        step1.hidden = true;
        step2.hidden = false;
        kindLabel.textContent = KIND_LABELS[kind] || kind;
        showError('');
        resetPreview();
        modalEl.querySelectorAll('.cc-kind-fields').forEach(el => {
            el.hidden = el.dataset.ccFields !== kind;
        });
        nameInput.value = '';
        nameEdited = false;
        if (kind === 'tmdb_streaming') {
            if (tmdbRegionSelect && contentRegionSelect && tmdbRegionSelect.value !== contentRegionSelect.value) {
                tmdbRegionSelect.value = contentRegionSelect.value;
                tmdbRegionSelect.dispatchEvent(new Event('change', {bubbles: true}));
            }
            loadTmdbProviders();
        }
        if (kind === 'anilist_search') {
            resetGenrePicker();
            resetTagPicker();
            syncAnilistDateRange();
        }
    }

    if (addBtnTrigger) {
        addBtnTrigger.addEventListener('click', () => {
            openStep1();
            if (window.bootstrap && window.bootstrap.Modal) {
                window.bootstrap.Modal.getOrCreateInstance(modalEl).show();
            }
        });
    }

    modalEl.querySelectorAll('[data-cc-kind]').forEach(btn => {
        btn.addEventListener('click', () => openStep2(btn.dataset.ccKind));
    });
    if (backBtn) backBtn.addEventListener('click', openStep1);

    if (alListMode && alCustomWrap) {
        alListMode.addEventListener('change', () => {
            alCustomWrap.hidden = alListMode.value !== 'custom';
        });
    }

    function bindDialogPicker(pickerId, listRef) {
        const picker = document.getElementById(pickerId);
        if (!picker) return () => {};
        const maxItems = Number(picker.dataset.max || 3);
        const trigger = picker.querySelector('.as-exclusion-trigger');
        const dialog = picker.querySelector('.as-exclusion-dialog');
        const summary = picker.querySelector('.as-exclusion-selection');
        const count = picker.querySelector('.as-exclusion-count');
        const dialogCount = picker.querySelector('.as-exclusion-dialog-count');
        const options = picker.querySelector('.as-exclusion-options');
        const checkboxes = [...options.querySelectorAll('input[type="checkbox"]')];
        const search = picker.querySelector('.as-exclusion-search');
        const noResults = picker.querySelector('.as-exclusion-no-results');
        const limitMsg = picker.querySelector('.as-cc-picker-limit');
        const clearBtn = picker.querySelector('.as-exclusion-clear');
        const closeBtn = picker.querySelector('.as-exclusion-close');
        const doneBtn = picker.querySelector('.as-exclusion-done');

        function syncSelection() {
            const label = `${listRef.length}/${maxItems} selected`;
            summary.textContent = listRef.length ? listRef.join(', ') : picker.dataset.emptyLabel;
            count.textContent = label;
            count.hidden = listRef.length === 0;
            if (dialogCount) {
                dialogCount.textContent = label;
                dialogCount.hidden = listRef.length === 0;
            }
            if (clearBtn) clearBtn.hidden = listRef.length === 0;
        }

        function resetPicker() {
            listRef.length = 0;
            checkboxes.forEach(input => { input.checked = false; });
            if (limitMsg) limitMsg.hidden = true;
            syncSelection();
        }

        function openDialog() {
            if (!dialog || dialog.open) return;
            if (limitMsg) limitMsg.hidden = true;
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
        dialog?.addEventListener('click', event => {
            if (event.target === dialog) closeDialog();
        });

        options.addEventListener('change', event => {
            const input = event.target;
            if (!(input instanceof HTMLInputElement) || input.type !== 'checkbox') return;
            const val = input.value;
            const idx = listRef.indexOf(val);
            if (input.checked) {
                if (idx < 0) {
                    if (listRef.length >= maxItems) {
                        input.checked = false;
                        if (limitMsg) limitMsg.hidden = false;
                        return;
                    }
                    listRef.push(val);
                }
                if (limitMsg) limitMsg.hidden = true;
            } else if (idx >= 0) {
                listRef.splice(idx, 1);
                if (limitMsg) limitMsg.hidden = true;
            }
            resetPreview();
            syncSelection();
        });

        clearBtn?.addEventListener('click', () => {
            if (!listRef.length) return;
            resetPicker();
            resetPreview();
        });

        if (search) {
            search.addEventListener('input', () => {
                const q = search.value.trim().toLowerCase();
                let visible = 0;
                checkboxes.forEach(input => {
                    const chip = input.closest('.as-chip');
                    if (!chip) return;
                    const match = !q || input.value.toLowerCase().includes(q);
                    chip.hidden = !match;
                    if (match) visible += 1;
                });
                if (noResults) noResults.hidden = visible > 0;
            });
        }

        syncSelection();
        return resetPicker;
    }

    const resetGenrePicker = bindDialogPicker('cc-genre-picker', selectedGenres);
    const resetTagPicker = bindDialogPicker('cc-tag-picker', selectedTags);

    function collectParams() {
        if (selectedKind === 'anilist_user') {
            const username = (document.getElementById('cc-al-username')?.value || '').trim();
            const mode = alListMode ? alListMode.value : 'CURRENT';
            const listVal = mode === 'custom'
                ? `custom:${(document.getElementById('cc-al-custom-name')?.value || '').trim()}`
                : mode;
            return {username, list: listVal};
        }
        if (selectedKind === 'mal_user') {
            const username = (document.getElementById('cc-mal-username')?.value || '').trim();
            const status = (document.getElementById('cc-mal-status')?.value || 'watching').trim();
            return {username, status};
        }
        if (selectedKind === 'anilist_search') {
            const p = {
                genres: [...selectedGenres],
                tags: [...selectedTags],
                sort: document.getElementById('cc-al-sort')?.value || 'POPULARITY_DESC',
            };
            const st = document.getElementById('cc-al-status')?.value || '';
            const ms = document.getElementById('cc-al-min-score')?.value || '';
            const rangeKind = alDateRange?.value || '';
            const rangeDays = alRangeDays?.value || '';
            const formats = [...document.querySelectorAll('#cc-al-format input:checked')].map(input => input.value);
            if (st) p.status = st;
            if (ms) p.minScore = Number(ms);
            if (rangeKind) {
                p[rangeKind] = rangeDays ? Number(rangeDays) : '';
            } else {
                const sn = document.getElementById('cc-al-season')?.value || '';
                const yf = document.getElementById('cc-al-year-from')?.value || '';
                const yt = document.getElementById('cc-al-year-to')?.value || '';
                const sy = document.getElementById('cc-al-season-year')?.value || '';
                if (sn) p.season = sn;
                if (yf) p.yearFrom = Number(yf);
                if (yt) p.yearTo = Number(yt);
                if (sy) p.seasonYear = Number(sy);
            }
            if (formats.length) p.format = formats;
            return p;
        }
        if (selectedKind === 'tmdb_streaming') {
            return {
                provider_id: Number(tmdbProviderSelect?.value || 0),
                media: tmdbMediaSelect?.value || 'both',
            };
        }
        return {list_url: (document.getElementById('cc-mdb-target')?.value || '').trim()};
    }

    function previewPayload() {
        const payload = {
            kind: selectedKind,
            params: collectParams(),
        };
        const key = mdbKeyModal.value.trim();
        if (selectedKind === 'mdblist' && key) {
            payload.mdblist_api_key = key;
        }
        if (selectedKind === 'tmdb_streaming') {
            payload.content_region = contentRegionSelect?.value || 'US';
        }
        return payload;
    }

    async function runPreview(payload) {
        if (previewing) return null;
        previewing = true;
        showError('');
        resetPreview();
        const controls = [...modalEl.querySelectorAll('button:not(:disabled), input:not(:disabled), select:not(:disabled)')];
        controls.forEach(control => { control.disabled = true; });
        previewBtn.textContent = 'Loading…';
        try {
            const resp = await fetch('/custom-catalog/preview', {
                method: 'POST',
                headers: {'Content-Type': 'application/json', 'Accept': 'application/json'},
                body: JSON.stringify(payload),
            });
            const data = await resp.json();
            if (!resp.ok || !data.ok) {
                showError((data && data.error) || 'Could not preview this catalog.');
                return null;
            }
            const allPosters = Array.isArray(data.posters) ? data.posters : [];
            const targetCount = 10;
            const shownPosters = allPosters.slice(0, targetCount);
            const rawBase = String(data.base_message || data.message || `Found ${data.count || 0} anime titles.`)
                .replace(/\s*Here are the first \d+\.?$/, '')
                .trim();
            const totalCount = Number(data.count) || 0;
            previewMsg.textContent = (shownPosters.length && shownPosters.length < totalCount)
                ? `${rawBase.replace(/\.$/, '')}. Here are the first ${shownPosters.length}.`
                : rawBase;
            previewPosters.replaceChildren();
            shownPosters.forEach(src => {
                const img = document.createElement('img');
                Object.assign(img, {src, alt: '', loading: 'lazy', referrerPolicy: 'no-referrer'});
                previewPosters.appendChild(img);
            });
            previewBox.hidden = false;
            return data;
        } catch {
            showError('Network error while previewing catalog.');
            return null;
        } finally {
            previewing = false;
            controls.forEach(control => { control.disabled = false; });
            if (selectedKind === 'anilist_search') syncAnilistDateRange();
            previewBtn.textContent = 'Preview';
        }
    }

    if (previewBtn) previewBtn.addEventListener('click', () => runPreview(previewPayload()));

    function labelImportedActions(row, name) {
        for (const [selector, label] of [
            ['.grip-handle', `Drag to reorder ${name}`],
            ['[data-move-catalog="first"]', `Move ${name} to top`],
            ['[data-move-catalog="last"]', `Move ${name} to bottom`],
            ['.catalog-config-btn', `Configure ${name}`],
            ['[data-custom-remove]', `Remove ${name}`],
        ]) {
            row.querySelector(selector).setAttribute('aria-label', label);
        }
    }

    function appendRowToDom(entry) {
        const row = document.createElement('div');
        row.className = 'catalog-order-item as-list-row d-flex align-items-center justify-content-between p-2 mb-2 rounded';
        row.dataset.id = entry.id;
        row.dataset.source = 'custom';
        row.dataset.defaultName = entry.name;
        if (window.defaultCatalogNames) window.defaultCatalogNames[entry.id] = entry.name;

        const safeName = entry.name.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
        row.innerHTML = `
            <div class="d-flex align-items-center flex-grow-1 min-w-0 me-2 as-catalog-row-main">
                <button type="button" class="grip-handle text-secondary" tabindex="-1">
                    <i class="fa-solid fa-grip-vertical" aria-hidden="true"></i>
                </button>
                <input class="form-check-input catalog-checkbox flex-shrink-0" type="checkbox"
                       id="cat_${entry.id}" name="cat_${entry.id}" checked>
                <div class="catalog-content-col flex-grow-1 overflow-hidden min-w-0">
                    <label class="catalog-item-title small fw-medium text-light text-truncate mb-0" for="cat_${entry.id}"
                           style="user-select: none; cursor: pointer;">
                        <span id="label_text_${entry.id}">${safeName}</span>
                    </label>
                    <div class="catalog-badges-wrap as-catalog-meta">
                        <span class="catalog-source-badge">Custom</span>
                        <span id="badge_placement_${entry.id}" class="catalog-discover-badge d-none">Discover only</span>
                        <span id="badge_dub_${entry.id}" class="catalog-dub-badge d-none">Dubbed</span>
                    </div>
                </div>
            </div>`;
        const actions = rowActionsTemplate.content.cloneNode(true);
        actions.querySelector('.catalog-config-btn').id = `cfg_btn_${entry.id}`;
        actions.querySelector('[data-custom-remove]').dataset.customRemove = entry.id;
        row.append(actions);
        labelImportedActions(row, entry.name);
        listEl.appendChild(row);
    }

    if (addBtn) {
        addBtn.addEventListener('click', async () => {
            if (previewing) return;
            showError('');
            const name = (nameInput.value || '').trim();
            if (!name) {
                showError('Enter a name for this catalog.');
                return;
            }
            if (name.length > 60) {
                showError('Catalog name must be 60 characters or fewer.');
                return;
            }
            const entries = readEntries();
            if (entries.length >= MAX_CUSTOM) {
                showError(`You can add at most ${MAX_CUSTOM} imported catalogs.`);
                return;
            }
            const payload = previewPayload();
            const preview = await runPreview(payload);
            if (!preview) return;

            pendingCounter += 1;
            const entry = {
                id: `pending_${pendingCounter}`,
                kind: payload.kind,
                name,
                params: preview.params || payload.params,
            };
            entries.push(entry);
            appendRowToDom(entry);
            writeEntries(entries);

            if (window.bootstrap && window.bootstrap.Modal) {
                window.bootstrap.Modal.getOrCreateInstance(modalEl).hide();
            }
        });
    }

    // Remove action for imported rows
    listEl.addEventListener('click', event => {
        const removeBtn = event.target.closest('[data-custom-remove]');
        if (removeBtn) {
            const cid = removeBtn.dataset.customRemove;
            const entries = readEntries().filter(e => e.id !== cid);
            const row = listEl.querySelector(`.catalog-order-item[data-id="${cid}"]`);
            if (row) row.remove();
            if (window.catalogConfigs) delete window.catalogConfigs[cid];
            if (window.defaultCatalogNames) delete window.defaultCatalogNames[cid];
            writeEntries(entries);
        }
    });

    window.applySavedCustomCatalogs = (result, posted) => {
        const ids = result.custom_catalog_ids || {};
        const realId = id => ids[id] || id;
        const renameEntries = entries => entries.map(entry => ({...entry, id: realId(entry.id)}));
        const remapConfigs = configs => Object.fromEntries(
            Object.entries(configs).map(([id, config]) => [realId(id), config])
        );
        if (Object.keys(ids).length) {
            jsonInput.value = JSON.stringify(renameEntries(readEntries()));
            for (const row of listEl.querySelectorAll('.catalog-order-item[data-source="custom"]')) {
                const oldId = row.dataset.id;
                const newId = realId(oldId);
                if (newId === oldId) continue;
                row.dataset.id = newId;
                if (window.defaultCatalogNames) {
                    window.defaultCatalogNames[newId] = row.dataset.defaultName;
                    delete window.defaultCatalogNames[oldId];
                }
                for (const child of row.querySelectorAll('[id], [name], [for], [data-custom-remove]')) {
                    for (const attr of ['id', 'name', 'for', 'data-custom-remove']) {
                        const value = child.getAttribute(attr);
                        if (value?.includes(oldId)) child.setAttribute(attr, value.replace(oldId, newId));
                    }
                }
                if (window.catalogConfigs && Object.hasOwn(window.catalogConfigs, oldId)) {
                    window.catalogConfigs[newId] = window.catalogConfigs[oldId];
                    delete window.catalogConfigs[oldId];
                }
            }
        }
        if (typeof result.mdblist_key_saved === 'boolean') {
            mdbKeySaved.hidden = !result.mdblist_key_saved;
        }
        if (posted.has('mdblist_api_key') && posted.get('mdblist_api_key') === mdbKeyHidden.value) {
            mdbKeyModal.value = '';
            removeKey = false;
            syncKeyDraft();
        }

        const saved = new FormData();
        for (let [name, value] of posted) {
            if (name === 'mdblist_api_key') continue;
            if (Object.keys(ids).length) {
                if (name === 'custom_catalogs_json') value = JSON.stringify(renameEntries(JSON.parse(value)));
                if (name === 'sorted_catalogs') value = value.split(',').map(realId).join(',');
                if (name === 'catalog_configs') value = JSON.stringify(remapConfigs(JSON.parse(value)));
                if (name.startsWith('cat_')) name = 'cat_' + realId(name.slice(4));
            }
            saved.append(name, value);
        }
        return saved;
    };
});
