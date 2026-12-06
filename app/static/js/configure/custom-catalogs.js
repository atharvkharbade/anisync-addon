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
        const media = tmdbMediaSelect.value || 'series';
        const region = contentRegionSelect?.value || 'US';
        tmdbProviderSelect.replaceChildren();
        tmdbProviderSelect.disabled = true;
        try {
            const url = `/custom-catalog/tmdb-providers?media=${encodeURIComponent(media)}&region=${encodeURIComponent(region)}`;
            const resp = await fetch(url, {headers: {'Accept': 'application/json'}});
            const data = await resp.json();
            if (reqId !== tmdbLoadCounter) return;
            if (!resp.ok || !data.ok || !Array.isArray(data.providers)) {
                showError((data && data.error) || 'Could not load streaming providers.');
                return;
            }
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
            if (reqId === tmdbLoadCounter) tmdbProviderSelect.disabled = false;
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
    if (contentRegionSelect) {
        contentRegionSelect.addEventListener('change', () => {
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

    function openStep1() {
        selectedKind = '';
        step1.hidden = false;
        step2.hidden = true;
        showError('');
        resetPreview();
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
        if (kind === 'tmdb_streaming') loadTmdbProviders();
        if (kind === 'anilist_search') syncAnilistDateRange();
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

    function bindChipPicker(filterId, boxId, attrName, listRef) {
        const filterInput = document.getElementById(filterId);
        const box = document.getElementById(boxId);
        if (!box) return;
        if (filterInput) {
            filterInput.addEventListener('input', () => {
                const q = filterInput.value.trim().toLowerCase();
                box.querySelectorAll('.as-cc-chip').forEach(chip => {
                    const label = (chip.getAttribute(attrName) || '').toLowerCase();
                    chip.hidden = Boolean(q && !label.includes(q));
                });
            });
        }
        box.addEventListener('click', event => {
            const chip = event.target.closest('.as-cc-chip');
            if (!chip) return;
            const val = chip.getAttribute(attrName);
            const idx = listRef.indexOf(val);
            if (idx >= 0) {
                listRef.splice(idx, 1);
                chip.setAttribute('aria-pressed', 'false');
            } else {
                if (listRef.length >= 3) {
                    showError('Pick at most 3 items in each filter.');
                    return;
                }
                showError('');
                listRef.push(val);
                chip.setAttribute('aria-pressed', 'true');
            }
        });
    }

    bindChipPicker('cc-genre-filter', 'cc-genre-chips', 'data-cc-genre', selectedGenres);
    bindChipPicker('cc-tag-filter', 'cc-tag-chips', 'data-cc-tag', selectedTags);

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
            const formats = [...document.getElementById('cc-al-format').selectedOptions].map(option => option.value);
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
                media: tmdbMediaSelect?.value || 'series',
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
            previewMsg.textContent = data.message || `Found ${data.count || 0} anime titles.`;
            previewPosters.replaceChildren();
            (data.posters || []).forEach(src => {
                const img = document.createElement('img');
                Object.assign(img, {src, alt: '', loading: 'lazy', width: 48, height: 68, referrerPolicy: 'no-referrer'});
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
            ['[data-custom-rename]', `Rename ${name}`],
            ['[data-custom-remove]', `Remove ${name}`],
        ]) {
            row.querySelector(selector).setAttribute('aria-label', label);
        }
    }

    function appendRowToDom(entry, posters) {
        const row = document.createElement('div');
        row.className = 'catalog-order-item as-list-row d-flex align-items-center justify-content-between p-2 mb-2 rounded';
        row.dataset.id = entry.id;
        row.dataset.source = 'custom';
        row.dataset.defaultName = entry.name;
        if (window.defaultCatalogNames) window.defaultCatalogNames[entry.id] = entry.name;

        const stripHtml = (posters && posters.length)
            ? `<div class="as-catalog-strip" aria-hidden="true">${posters.slice(0, 4).map(src =>
                `<img src="${src.replace(/"/g, '&quot;')}" alt="" loading="lazy" referrerpolicy="no-referrer" width="30" height="42">`
            ).join('')}</div>`
            : '';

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
                    ${stripHtml}
                </div>
            </div>
            <div class="catalog-badges-wrap flex-shrink-0">
                <span class="badge rounded-pill catalog-source-badge">CUSTOM</span>
                <span id="badge_placement_${entry.id}" class="badge rounded-pill catalog-discover-badge d-none">DISCOVER ONLY</span>
                <span id="badge_dub_${entry.id}" class="badge rounded-pill catalog-dub-badge d-none">DUBBED</span>
            </div>`;
        const actions = rowActionsTemplate.content.cloneNode(true);
        actions.querySelector('.catalog-config-btn').id = `cfg_btn_${entry.id}`;
        actions.querySelector('[data-custom-rename]').dataset.customRename = entry.id;
        actions.querySelector('[data-custom-remove]').dataset.customRemove = entry.id;
        row.querySelector('.catalog-badges-wrap').before(actions);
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
            appendRowToDom(entry, preview.posters || []);
            writeEntries(entries);

            if (window.bootstrap && window.bootstrap.Modal) {
                window.bootstrap.Modal.getOrCreateInstance(modalEl).hide();
            }
        });
    }

    // Rename and remove actions for imported rows
    listEl.addEventListener('click', event => {
        const renameBtn = event.target.closest('[data-custom-rename]');
        if (renameBtn) {
            const cid = renameBtn.dataset.customRename;
            const entries = readEntries();
            const entry = entries.find(e => e.id === cid);
            if (!entry) return;
            const nextName = window.prompt('Rename catalog (up to 60 characters):', entry.name);
            if (nextName === null) return;
            const trimmed = nextName.trim();
            if (!trimmed || trimmed.length > 60) return;
            entry.name = trimmed;
            if (window.defaultCatalogNames) window.defaultCatalogNames[cid] = trimmed;
            const label = document.getElementById(`label_text_${cid}`);
            if (label) label.textContent = trimmed;
            const row = listEl.querySelector(`.catalog-order-item[data-id="${cid}"]`);
            if (row) {
                row.dataset.defaultName = trimmed;
                labelImportedActions(row, trimmed);
            }
            writeEntries(entries);
            return;
        }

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
                for (const child of row.querySelectorAll('[id], [name], [for], [data-custom-rename], [data-custom-remove]')) {
                    for (const attr of ['id', 'name', 'for', 'data-custom-rename', 'data-custom-remove']) {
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
