// Imported custom catalogs modal & row management (signed-in users only).
document.addEventListener('DOMContentLoaded', () => {
    const modalEl = document.getElementById('customCatalogModal');
    const jsonInput = document.getElementById('custom_catalogs_json');
    const listEl = document.getElementById('drag-drop-catalog-list');
    const addBtnTrigger = document.getElementById('add-custom-catalog-btn');
    if (!modalEl || !jsonInput || !listEl) return;

    const MAX_CUSTOM = 20;
    const KIND_LABELS = {
        anilist_user: 'AniList user list',
        mal_user: 'MAL user list',
        anilist_search: 'AniList search',
        mdblist: 'MDBList',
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

    let selectedKind = '';
    let selectedGenres = [];
    let selectedTags = [];
    let pendingCounter = 0;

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
    }

    if (addBtnTrigger) {
        addBtnTrigger.addEventListener('click', () => {
            if (readEntries().length >= MAX_CUSTOM) {
                if (typeof window.showToast === 'function') {
                    window.showToast(`You can add at most ${MAX_CUSTOM} imported catalogs.`, 'warning');
                }
                return;
            }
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
            const sn = document.getElementById('cc-al-season')?.value || '';
            const yf = document.getElementById('cc-al-year-from')?.value || '';
            const yt = document.getElementById('cc-al-year-to')?.value || '';
            const ms = document.getElementById('cc-al-min-score')?.value || '';
            if (st) p.status = st;
            if (sn) p.season = sn;
            if (yf) p.yearFrom = Number(yf);
            if (yt) p.yearTo = Number(yt);
            if (ms) p.minScore = Number(ms);
            return p;
        }
        return {list_url: (document.getElementById('cc-mdb-target')?.value || '').trim()};
    }

    async function runPreview() {
        showError('');
        resetPreview();
        const userId = window.currentUserId;
        if (!userId) {
            showError('Sign in to preview imported catalogs.');
            return null;
        }
        const payload = {
            kind: selectedKind,
            params: collectParams(),
        };
        if (selectedKind === 'mdblist' && mdbKeyModal) {
            payload.mdblist_api_key = mdbKeyModal.value.trim();
        }
        previewBtn.disabled = true;
        previewBtn.textContent = 'Loading…';
        try {
            const resp = await fetch(`/${encodeURIComponent(userId)}/custom-catalog/preview`, {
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
            previewBtn.disabled = false;
            previewBtn.textContent = 'Preview';
        }
    }

    if (previewBtn) previewBtn.addEventListener('click', runPreview);

    function appendRowToDom(entry, posters) {
        const row = document.createElement('div');
        row.className = 'catalog-order-item as-list-row d-flex align-items-center justify-content-between p-2 mb-2 rounded';
        row.dataset.id = entry.id;
        row.dataset.source = 'custom';
        row.dataset.defaultName = entry.name;

        const stripHtml = (posters && posters.length)
            ? `<div class="as-catalog-strip" aria-hidden="true">${posters.slice(0, 4).map(src =>
                `<img src="${src.replace(/"/g, '&quot;')}" alt="" loading="lazy" referrerpolicy="no-referrer" width="30" height="42">`
            ).join('')}</div>`
            : '';

        const safeName = entry.name.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
        row.innerHTML = `
            <div class="d-flex align-items-center flex-grow-1 min-w-0 me-2 as-catalog-row-main">
                <i class="fa-solid fa-grip-vertical text-secondary grip-handle" aria-hidden="true"></i>
                <input class="form-check-input catalog-checkbox flex-shrink-0" type="checkbox"
                       id="cat_${entry.id}" name="cat_${entry.id}" checked>
                <div class="catalog-content-col flex-grow-1 overflow-hidden min-w-0">
                    <label class="catalog-item-title small fw-medium text-light text-truncate mb-0" for="cat_${entry.id}"
                           style="user-select: none; cursor: pointer;">
                        <span id="label_text_${entry.id}">${safeName}</span>
                    </label>
                    ${stripHtml}
                    <div class="catalog-badges-wrap flex-shrink-0">
                        <span class="badge rounded-pill catalog-source-badge">CUSTOM</span>
                        <span id="badge_placement_${entry.id}" class="badge rounded-pill catalog-discover-badge d-none">DISCOVER ONLY</span>
                        <span id="badge_dub_${entry.id}" class="badge rounded-pill catalog-dub-badge d-none">DUBBED</span>
                    </div>
                </div>
            </div>
            <div class="as-row-actions">
                <div class="as-row-quick-actions">
                    <button type="button" class="as-btn as-icon-btn" data-move-catalog="up" aria-label="Move ${safeName} up">↑</button>
                    <button type="button" class="as-btn as-icon-btn" data-move-catalog="down" aria-label="Move ${safeName} down">↓</button>
                    <button type="button" class="as-btn as-icon-btn catalog-config-btn" id="cfg_btn_${entry.id}"
                            onclick="openCatalogConfigModal('${entry.id}')" aria-label="Configure ${safeName}">
                        <i class="fa-solid fa-gear" aria-hidden="true"></i>
                    </button>
                </div>
                <details class="as-row-menu">
                    <summary class="as-btn as-icon-btn" aria-label="Actions for ${safeName}">⋯</summary>
                    <div class="as-row-menu-actions">
                        <button type="button" class="as-btn as-menu-narrow" data-move-catalog="up">Move up</button>
                        <button type="button" class="as-btn as-menu-narrow" data-move-catalog="down">Move down</button>
                        <button type="button" class="as-btn" data-move-catalog="first">Move to top</button>
                        <button type="button" class="as-btn" data-move-catalog="last">Move to bottom</button>
                        <button type="button" class="as-btn as-menu-narrow" onclick="openCatalogConfigModal('${entry.id}')">Configure</button>
                        <button type="button" class="as-btn" data-custom-rename="${entry.id}">Rename</button>
                        <button type="button" class="as-btn" data-custom-remove="${entry.id}">Remove</button>
                    </div>
                </details>
            </div>`;
        listEl.appendChild(row);
    }

    if (addBtn) {
        addBtn.addEventListener('click', async () => {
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
            const preview = await runPreview();
            if (!preview) return;

            if (selectedKind === 'mdblist' && mdbKeyModal && mdbKeyHidden) {
                mdbKeyHidden.value = mdbKeyModal.value.trim();
            }

            pendingCounter += 1;
            const entry = {
                id: `pending_${pendingCounter}`,
                kind: selectedKind,
                name,
                params: preview.params || collectParams(),
            };
            entries.push(entry);
            appendRowToDom(entry, preview.posters || []);
            writeEntries(entries);

            if (window.bootstrap && window.bootstrap.Modal) {
                window.bootstrap.Modal.getOrCreateInstance(modalEl).hide();
            }
        });
    }

    // Rename & Remove handlers in the ⋯ menu for imported rows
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
            const label = document.getElementById(`label_text_${cid}`);
            if (label) label.textContent = trimmed;
            const row = listEl.querySelector(`.catalog-order-item[data-id="${cid}"]`);
            if (row) row.dataset.defaultName = trimmed;
            writeEntries(entries);
            return;
        }

        const removeBtn = event.target.closest('[data-custom-remove]');
        if (removeBtn) {
            const cid = removeBtn.dataset.customRemove;
            const entries = readEntries().filter(e => e.id !== cid);
            const row = listEl.querySelector(`.catalog-order-item[data-id="${cid}"]`);
            if (row) row.remove();
            writeEntries(entries);
        }
    });
});
