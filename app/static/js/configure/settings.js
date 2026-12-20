    document.addEventListener("DOMContentLoaded", function () {

        const defaultSearchQuery = document.getElementById('modalSearchPreviewInput')?.defaultValue || 'Haikyu!!';
        const selectActions = {
            badge_style: () => window.updateArtworkLivePreview?.(),
            poster_provider: syncPosterProviderFields,
            metadata_provider: syncMetadataProviderFields,
            meta_backdrop_provider: syncBackdropProviderFields,
            ai_provider: syncAiProviderFields,
            modal_sort_by: value => window.onModalSortByChange(value),
            modal_dub_language: onModalDubLanguageChange,
        };
        for (const [id, onChange] of Object.entries(selectActions)) {
            document.getElementById(id)?.addEventListener('change', event => onChange(event.target.value));
        }

        // Prevent scroll chaining from preview gallery container on desktop
        const previewGalleryEl = document.querySelector('.preview-gallery-container');
        if (previewGalleryEl) {
            previewGalleryEl.addEventListener("wheel", function (e) {
                if (window.innerWidth < 768) return;
                if (this.scrollHeight <= this.clientHeight) return;
                const scrollTop = this.scrollTop;
                const scrollHeight = this.scrollHeight;
                const height = this.clientHeight;
                const delta = e.deltaY;

                if ((delta > 0 && scrollTop + height >= scrollHeight) || (delta < 0 && scrollTop <= 0)) {
                    e.preventDefault();
                }
            }, { passive: false });
        }

        function syncMetadataProviderFields() {
            const metaProvInput = document.getElementById("metadata_provider");
            const customContainer = document.getElementById("custom_metadata_options_container");
            if (metaProvInput && customContainer) {
                if (metaProvInput.value === "custom") {
                    customContainer.classList.remove("d-none");
                } else {
                    customContainer.classList.add("d-none");
                }
            }
        }
        syncMetadataProviderFields();

        // Catalog only: show the warning and grey out settings for AniSync's own show pages.
        function syncCatalogOnly() {
            const toggle = document.getElementById("catalog_only");
            if (!toggle) return;
            const on = toggle.checked;
            const warning = document.getElementById("catalog_only_warning");
            if (warning) warning.hidden = !on;
            document.querySelectorAll("[data-catalog-only-note]").forEach(note => { note.hidden = !on; });
            document.querySelectorAll("[data-catalog-only-dim]").forEach(area => {
                area.classList.toggle("is-dimmed", on);
                area.inert = on;
            });
            document.querySelectorAll("[data-catalog-only-hide]").forEach(item => { item.hidden = on; });
        }
        document.getElementById("catalog_only")?.addEventListener("change", syncCatalogOnly);
        syncCatalogOnly();

        function syncBackdropProviderFields() {
            const backdropInput = document.getElementById("meta_backdrop_provider");
            const fanartContainer = document.getElementById("fanart-key-container");
            if (backdropInput && fanartContainer) {
                if (backdropInput.value === "fanarttv") {
                    fanartContainer.classList.remove("d-none");
                } else {
                    fanartContainer.classList.add("d-none");
                }
            }
        }
        syncBackdropProviderFields();

        function syncAiProviderFields() {
            const aiProvInput = document.getElementById("ai_provider");
            const val = aiProvInput ? aiProvInput.value : "gemini";
            const geminiContainer = document.getElementById("gemini-provider-container");
            const deepseekContainer = document.getElementById("deepseek-provider-container");
            if (geminiContainer) geminiContainer.classList.toggle("d-none", val !== "gemini");
            if (deepseekContainer) deepseekContainer.classList.toggle("d-none", val !== "deepseek");
        }
        syncAiProviderFields();

        function syncPosterProviderFields() {
            const providerInput = document.getElementById("poster_provider");
            const val = providerInput ? providerInput.value : "none";
            const rpdbContainer = document.getElementById("rpdb-key-container");
            const topContainer = document.getElementById("top-poster-container");

            const customUrls = document.getElementById("custom-image-urls");
            if (customUrls) {
                customUrls.hidden = val !== "custom";
                if (!customUrls.hidden) customUrls.open = true;
            }
            if (rpdbContainer) rpdbContainer.classList.toggle("d-none", val !== "rpdb");
            if (topContainer) topContainer.classList.toggle("d-none", val !== "top_poster");
            if (typeof updatePosterArtSectionAvailability === "function") updatePosterArtSectionAvailability();
            if (typeof updateArtworkLivePreview === "function") updateArtworkLivePreview();
            if (typeof updateModalLivePreview === "function" && typeof activeModalCatalogId !== "undefined" && activeModalCatalogId) {
                updateModalLivePreview();
            }
        }
        syncPosterProviderFields();

        let posterArtInputDebounceTimer = null;
        ['rpdb_api_key', 'top_poster_key', 'custom_poster_pattern'].forEach(id => {
            const el = document.getElementById(id);
            if (el) {
                el.addEventListener('input', () => {
                    if (typeof updatePosterArtSectionAvailability === "function") updatePosterArtSectionAvailability();
                    if (posterArtInputDebounceTimer) clearTimeout(posterArtInputDebounceTimer);
                    posterArtInputDebounceTimer = setTimeout(() => {
                        if (typeof updateArtworkLivePreview === "function") updateArtworkLivePreview();
                        if (typeof updateModalLivePreview === "function" && typeof activeModalCatalogId !== "undefined" && activeModalCatalogId) {
                            updateModalLivePreview();
                        }
                    }, 400);
                });
            }
        });

        // ── Catalog Customization Modal & State Management ─────────────────
        var activeModalCatalogId = null;
        var defaultCatalogNames = window.defaultCatalogNames = {};
        const catalogConfigs = window.catalogConfigs = configureInit.catalogConfigs || {};
        const legacyShapes = configureInit.legacyShapes || {};
        const legacyTitles = configureInit.legacyTitles || {};
        const legacyPlacements = configureInit.legacyPlacements || {};
        const legacySorts = configureInit.legacySorts || {};
        const legacyShuffles = configureInit.legacyShuffles || {};
        const legacyPosterArts = configureInit.legacyPosterArts || {};

        // Extract catalog default names directly from rendered catalog items
        document.querySelectorAll(".catalog-order-item").forEach(item => {
            const id = item.getAttribute("data-id");
            const defName = item.getAttribute("data-default-name");
            if (id && defName) {
                defaultCatalogNames[id] = defName;
            }
        });
        if (!defaultCatalogNames.anisync_search) {
            defaultCatalogNames.anisync_search = 'Search';
        }

        function getAllowedSortsForCatalog(catId) {
            if (!catId) return ['default', 'score', 'release_date', 'episodes', 'title'];
            if (catId === 'anisync_search') {
                return ['default', 'score', 'release_date'];
            }
            if ((['anisync_rec', 'anisync_loved', 'anisync_liked', 'anisync_theme'].includes(catId) || catId.startsWith('anisync_item_') || catId.startsWith('anisync_theme_'))) {
                return ['default', 'score', 'release_date', 'episodes', 'title'];
            }
            if (['anisync_top_airing', 'anisync_seasonal', 'anisync_schedule'].includes(catId)) {
                return ['default', 'score', 'release_date', 'airing_date', 'episodes', 'title'];
            }
            if (catId.startsWith('anisync_')) {
                return ['default', 'score', 'release_date', 'episodes', 'title'];
            }
            if (catId.startsWith('kitsu_') || catId.includes('completed') || catId.includes('dropped')) {
                return ['default', 'score', 'release_date', 'episodes', 'title', 'last_updated'];
            }
            return ['default', 'score', 'release_date', 'airing_date', 'episodes', 'title', 'last_updated'];
        }

        // Ensure all catalogs in defaultCatalogNames have valid config objects
        Object.keys(defaultCatalogNames).forEach(catId => {
            if (!catalogConfigs[catId]) {
                catalogConfigs[catId] = {};
            }
            if (!catalogConfigs[catId].shape) {
                catalogConfigs[catId].shape = legacyShapes[catId] || 'poster';
            }
            if (catalogConfigs[catId].title === undefined) {
                catalogConfigs[catId].title = legacyTitles[catId] || '';
            }
            if (!catalogConfigs[catId].placement) {
                catalogConfigs[catId].placement = legacyPlacements[catId] || 'all';
            }
            if (!catalogConfigs[catId].sort_by) {
                catalogConfigs[catId].sort_by = (legacySorts[catId] && legacySorts[catId].by) || 'default';
                catalogConfigs[catId].sort_order = (legacySorts[catId] && legacySorts[catId].order) || 'desc';
            }
            const allowed = getAllowedSortsForCatalog(catId);
            if (!allowed.includes(catalogConfigs[catId].sort_by)) {
                catalogConfigs[catId].sort_by = 'default';
                delete catalogConfigs[catId].sort_order;
            }
            if (catalogConfigs[catId].shuffle === undefined) {
                catalogConfigs[catId].shuffle = legacyShuffles[catId] !== undefined ? Boolean(legacyShuffles[catId]) : false;
            }
            if (catalogConfigs[catId].poster_art === undefined) {
                catalogConfigs[catId].poster_art = legacyPosterArts[catId] !== undefined ? Boolean(legacyPosterArts[catId]) : true;
            }
        });

        function isPosterProviderConfigured() {
            const providerInput = document.getElementById("poster_provider");
            const prov = providerInput ? providerInput.value : "none";
            if (!prov || prov === "none" || prov === "clean") {
                return false;
            }
            if (prov === "rpdb") {
                const keyEl = document.getElementById("rpdb_api_key");
                return Boolean(keyEl && keyEl.value.trim().length > 0);
            }
            if (prov === "top_poster") {
                const keyEl = document.getElementById("top_poster_key");
                return Boolean(keyEl && keyEl.value.trim().length > 0);
            }
            if (prov === "custom") {
                const patEl = document.getElementById("custom_poster_pattern");
                return Boolean(patEl && patEl.value.trim().length > 0);
            }
            return false;
        }

        function updatePosterArtSectionAvailability() {
            const isConfigured = isPosterProviderConfigured();
            const section = document.getElementById('modalPosterArtSection');
            const note = document.getElementById('modalPosterArtDisabledNote');
            if (section) {
                if (isConfigured) {
                    section.classList.remove('disabled');
                } else {
                    section.classList.add('disabled');
                }
            }
            if (note) {
                if (isConfigured) {
                    note.classList.add('d-none');
                } else {
                    note.classList.remove('d-none');
                }
            }
            if (window.defaultCatalogNames && typeof updateCatalogRowBadge === 'function') {
                Object.keys(window.defaultCatalogNames).forEach(updateCatalogRowBadge);
            }
        }

        function getCatalogOverrideCount(catId) {
            const cfg = catalogConfigs[catId] || {};
            let count = 0;
            if (cfg.shape && cfg.shape !== 'poster') count++;
            if (cfg.title && cfg.title.trim() !== '') count++;
            if (cfg.placement && cfg.placement !== 'all') count++;
            if (!cfg.shuffle && cfg.sort_by && cfg.sort_by !== 'default') count++;
            if (cfg.shuffle) count++;
            if (isPosterProviderConfigured() && cfg.poster_art === false) count++;
            return count;
        }

        const DUB_LANG_CODES = {
            'english': 'EN',
            'spanish': 'ES',
            'german': 'DE',
            'french': 'FR',
            'italian': 'IT',
            'portuguese': 'PT'
        };

        function hasGeneratedCatalogName(catId) {
            return catId.startsWith('anisync_item_') || catId.startsWith('anisync_theme') || catId === 'anisync_liked';
        }

        function updateCatalogRowBadge(catId) {
            const labelText = document.getElementById('label_text_' + catId);
            if (labelText) {
                const customTitle = hasGeneratedCatalogName(catId) ? '' : (catalogConfigs[catId]?.title || '').trim();
                labelText.textContent = customTitle || defaultCatalogNames[catId] || catId;
            }
            const dubBadge = document.getElementById('badge_dub_' + catId);
            if (dubBadge) {
                const cfg = catalogConfigs[catId];
                const isDub = Boolean(cfg && (cfg.dubbed || cfg.audio === 'dubbed'));
                dubBadge.classList.toggle('d-none', !isDub);
                if (isDub) {
                    const lang = (cfg.dub_language || 'english').toLowerCase();
                    const code = DUB_LANG_CODES[lang] || lang.substring(0, 2).toUpperCase();
                    dubBadge.textContent = `Dubbed · ${code}`;
                }
            }
            const placementBadge = document.getElementById('badge_placement_' + catId);
            if (placementBadge) {
                const cfg = catalogConfigs[catId];
                const isDiscoverOnly = Boolean(cfg && cfg.placement === 'discover_only');
                placementBadge.classList.toggle('d-none', !isDiscoverOnly);
                if (isDiscoverOnly) {
                    placementBadge.textContent = 'Discover only';
                }
            }
            if (catId === 'anisync_search') {
                updateSearchCustomizeSummary();
            }
        }

        const SEARCH_SORT_LABELS = {
            score: 'Score',
            release_date: 'Release date',
        };
        const SEARCH_SHAPE_LABELS = {
            landscape: 'Landscape',
            square: 'Square',
        };

        function updateSearchCustomizeSummary() {
            const summaryEl = document.getElementById('search-customize-summary');
            if (!summaryEl) return;
            const cfg = catalogConfigs.anisync_search || {};
            const parts = [];
            const customTitle = (cfg.title || '').trim();
            if (customTitle && customTitle !== (defaultCatalogNames.anisync_search || 'Search')) {
                parts.push(`Title: ${customTitle}`);
            }
            if (cfg.sort_by && cfg.sort_by !== 'default') {
                parts.push(`Sort: ${SEARCH_SORT_LABELS[cfg.sort_by] || cfg.sort_by}`);
            }
            if (cfg.shape && cfg.shape !== 'poster') {
                parts.push(SEARCH_SHAPE_LABELS[cfg.shape] || cfg.shape);
            }
            if (cfg.audio === 'dubbed' || cfg.dubbed) {
                const lang = (cfg.dub_language || 'english').toLowerCase();
                const code = DUB_LANG_CODES[lang] || lang.substring(0, 2).toUpperCase();
                parts.push(`Dubbed (${code})`);
            }
            if (cfg.poster_art === false) {
                parts.push('Textless posters');
            }
            if (cfg.shuffle) {
                parts.push('Shuffled');
            }
            summaryEl.textContent = parts.length ? parts.join(' · ') : 'Sort, title, dub filter, and poster layout.';
        }

        // Initialize all badges on load
        Object.keys(defaultCatalogNames).forEach(updateCatalogRowBadge);
        updateSearchCustomizeSummary();

        let catalogModalDraftBackup = null;
        let applyCatalogModalDraft = false;
        let catalogModalTrigger;
        const catalogModal = document.getElementById('catalogConfigModal');
        // Move to top/bottom from the row's ⋯ dialog; reuses the row's own move buttons (hidden on desktop).
        document.getElementById('modalMoveActions')?.addEventListener('click', event => {
            const where = event.target.closest('[data-modal-move]')?.dataset.modalMove;
            const row = document.getElementById('cfg_btn_' + activeModalCatalogId)?.closest('.catalog-order-item');
            const move = row?.querySelector(`[data-move-catalog="${where}"]`);
            if (!move) return;
            move.click();
            const label = event.target.closest('[data-modal-move]');
            label.querySelector('span').textContent = where === 'first' ? 'Moved to top' : 'Moved to bottom';
            setTimeout(() => {
                label.querySelector('span').textContent = where === 'first' ? 'Move to top' : 'Move to bottom';
            }, 1500);
        });
        const importedActions = document.getElementById('modalImportedActions');
        importedActions?.addEventListener('click', event => {
            const action = event.target.closest('[data-imported-action]')?.dataset.importedAction;
            const row = document.getElementById('cfg_btn_' + activeModalCatalogId)?.closest('.catalog-order-item');
            if (action !== 'remove' || row?.dataset.source !== 'custom') return;
            const button = row.querySelector('[data-custom-remove]');
            bootstrap.Modal.getInstance(catalogModal)?.hide();
            button?.click();
        });
        document.getElementById('btnModalApply')?.addEventListener('click', () => {
            applyCatalogModalDraft = true;
            bootstrap.Modal.getInstance(catalogModal)?.hide();
        });
        catalogModal?.addEventListener('hide.bs.modal', () => {
            if (!activeModalCatalogId) return;
            if (!applyCatalogModalDraft) {
                if (catalogModalDraftBackup === null) delete catalogConfigs[activeModalCatalogId];
                else catalogConfigs[activeModalCatalogId] = catalogModalDraftBackup;
            }
            updateCatalogRowBadge(activeModalCatalogId);
            updateFormValues();
            document.dispatchEvent(new Event('configure:changed'));
            activeModalCatalogId = null;
            catalogModalDraftBackup = null;
            applyCatalogModalDraft = false;
        });

        catalogModal?.addEventListener('hidden.bs.modal', () => {
            if (catalogModalTrigger?.getClientRects().length) catalogModalTrigger.focus({preventScroll: true});
            catalogModalTrigger = null;
        });

        window.openCatalogConfigModal = function (catId, trigger = document.activeElement) {
            catalogModalTrigger = trigger;
            catalogModalDraftBackup = JSON.parse(JSON.stringify(catalogConfigs[catId] || null));
            activeModalCatalogId = catId;
            renderCatalogConfigModal(catId);
            bootstrap.Modal.getOrCreateInstance(catalogModal).show();
        };

        function renderCatalogConfigModal(catId) {
            const cfg = catalogConfigs[catId] || {};
            const defName = defaultCatalogNames[catId] || catId;
            if (importedActions) {
                const row = document.getElementById('cfg_btn_' + catId)?.closest('.catalog-order-item');
                importedActions.hidden = row?.dataset.source !== 'custom';
            }

            // Modal Header
            const titleEl = document.getElementById('modalCatalogName');
            if (titleEl) titleEl.textContent = defName;

            // Name Input: show current catalog name so user can edit or clear it
            const nameInput = document.getElementById('modalInputTitle');
            if (nameInput) {
                nameInput.disabled = hasGeneratedCatalogName(catId);
                nameInput.value = !nameInput.disabled && cfg.title?.trim() || defName;
                nameInput.placeholder = defName;
            }
            // Rows named after their show or theme can't be renamed; say why instead of a dead field.
            const titleReset = document.getElementById('modalResetTitleBtn');
            if (titleReset) titleReset.hidden = hasGeneratedCatalogName(catId);
            const titleNote = document.getElementById('modalTitleNote');
            if (titleNote) {
                titleNote.hidden = !hasGeneratedCatalogName(catId);
                titleNote.textContent = catId.startsWith('anisync_theme')
                    ? 'Named after its theme. It changes when the row refreshes.'
                    : catId === 'anisync_liked'
                        ? 'Named by AniSync from your watchlist.'
                        : 'Named after the show this row is based on. It changes when the row refreshes.';
            }

            // Placement
            const placementSec = document.getElementById('modalPlacementSection');
            if (placementSec) {
                placementSec.style.display = (catId === 'anisync_search') ? 'none' : 'block';
            }
            updatePlacementUI(cfg.placement || 'all');

            if (catId === 'anisync_search') {
                const searchInput = document.getElementById('modalSearchPreviewInput');
                if (searchInput && !searchInput.value.trim()) {
                    searchInput.value = defaultSearchQuery;
                }
            }

            // Poster Shape
            updateShapeUI(cfg.shape || 'poster');

            // Poster Art Toggle & Section availability
            updatePosterArtSectionAvailability();
            updatePosterArtUI(cfg.poster_art !== false);

            // Audio (Sub / Dub) & Dub Language
            const isDubbed = Boolean(cfg.audio === 'dubbed' || cfg.dubbed);
            const dubLang = cfg.dub_language || 'english';
            updateAudioUI(isDubbed ? 'dubbed' : 'all', dubLang);

            // Filter sort options according to catalog type and metadata availability
            const allowedSorts = getAllowedSortsForCatalog(catId);
            const sortSelect = document.getElementById('modal_sort_by');
            for (const option of sortSelect.options) {
                option.hidden = option.disabled = !allowedSorts.includes(option.value);
            }
            if (cfg.sort_by && !allowedSorts.includes(cfg.sort_by)) {
                cfg.sort_by = 'default';
                delete cfg.sort_order;
            }

            // Sort Custom Dropdown & Order
            updateModalSortDropdown(cfg.sort_by || 'default');
            updateSortOrderUI(cfg.sort_order || 'desc', cfg.sort_by || 'default');

            // Shuffle
            const isShuffled = Boolean(cfg.shuffle);
            updateShuffleUI(isShuffled);

            // Load and render actual anime items for this catalog
            loadCatalogPreviewItems(catId);

        }

        function updatePlacementUI(placement) {
            document.querySelectorAll('#modalPlacementGroup .modal-segmented-btn').forEach(btn => {
                const isActive = btn.getAttribute('data-placement') === placement;
                btn.classList.toggle('active', isActive);
                btn.setAttribute('aria-pressed', String(isActive));
            });
        }

        function updateShapeUI(shape) {
            document.querySelectorAll('#modalShapeGroup .modal-segmented-btn').forEach(btn => {
                const isActive = btn.getAttribute('data-shape') === shape;
                btn.classList.toggle('active', isActive);
                btn.setAttribute('aria-pressed', String(isActive));
            });
        }

        function updatePosterArtUI(enabled) {
            document.querySelectorAll('#modalPosterArtGroup .modal-segmented-btn').forEach(btn => {
                const isActive = (btn.getAttribute('data-art') === 'true') === Boolean(enabled);
                btn.classList.toggle('active', isActive);
                btn.setAttribute('aria-pressed', String(isActive));
            });
        }

        function updateAudioUI(audioMode, lang) {
            const isDubbed = (audioMode === 'dubbed');
            document.querySelectorAll('#modalAudioGroup .modal-segmented-btn').forEach(btn => {
                const isActive = (btn.getAttribute('data-audio') === 'dubbed') === isDubbed;
                btn.classList.toggle('active', isActive);
                btn.setAttribute('aria-pressed', String(isActive));
            });
            const dubLangSec = document.getElementById('modalDubLanguageSection');
            if (dubLangSec) {
                dubLangSec.style.display = isDubbed ? 'block' : 'none';
            }
            const curLang = lang || (activeModalCatalogId && catalogConfigs[activeModalCatalogId] ? catalogConfigs[activeModalCatalogId].dub_language : null) || 'english';
            updateModalDubLanguageDropdown(curLang);
        }

        function updateModalDubLanguageDropdown(value) {
            const select = document.getElementById('modal_dub_language');
            const language = (value || 'english').toLowerCase();
            select.value = [...select.options].some(option => option.value === language) ? language : 'english';
        }

        function onModalDubLanguageChange(val) {
            if (!activeModalCatalogId) return;
            if (!catalogConfigs[activeModalCatalogId]) catalogConfigs[activeModalCatalogId] = {};
            catalogConfigs[activeModalCatalogId].dub_language = val;
            updateCatalogRowBadge(activeModalCatalogId);
            const cfg = catalogConfigs[activeModalCatalogId];
            if (cfg && (cfg.dubbed || cfg.audio === 'dubbed')) {
                loadCatalogPreviewItems(activeModalCatalogId);
            }
        }
        window.onModalDubLanguageChange = onModalDubLanguageChange;
        window.updateModalDubLanguageDropdown = updateModalDubLanguageDropdown;

        const SORT_ORDER_TOOLTIPS = {
            'default': { desc: 'Descending (Default order)', asc: 'Ascending' },
            'score': { desc: 'Highest rating first', asc: 'Lowest rating first' },
            'release_date': { desc: 'Newest release first', asc: 'Oldest release first' },
            'airing_date': { desc: 'Latest airing first', asc: 'Soonest airing first' },
            'episodes': { desc: 'Most episodes first', asc: 'Fewest episodes first' },
            'title': { desc: 'Alphabetical (Z-A)', asc: 'Alphabetical (A-Z)' },
            'last_updated': { desc: 'Recently updated first', asc: 'Oldest updated first' }
        };

        function updateSortOrderUI(order, sortByVal) {
            const currentSort = sortByVal || document.getElementById('modal_sort_by')?.value || 'default';
            const tooltips = SORT_ORDER_TOOLTIPS[currentSort] || SORT_ORDER_TOOLTIPS['default'];

            document.querySelectorAll('#modalSortOrderGroup .modal-segmented-btn').forEach(btn => {
                const btnOrder = btn.getAttribute('data-order');
                const isActive = btnOrder === order;
                btn.classList.toggle('active', isActive);
                btn.setAttribute('aria-pressed', String(isActive));
                const textSpan = btn.querySelector('.modal-sort-order-text');
                if (textSpan) {
                    textSpan.textContent = (btnOrder === 'desc') ? 'Desc' : 'Asc';
                }
                if (tooltips && tooltips[btnOrder]) {
                    btn.setAttribute('title', tooltips[btnOrder]);
                }
            });
        }

        function updateShuffleUI(shuffle) {
            document.querySelectorAll('#modalShuffleGroup .modal-segmented-btn').forEach(btn => {
                const isActive = (btn.getAttribute('data-shuffle') === 'true') === shuffle;
                btn.classList.toggle('active', isActive);
                btn.setAttribute('aria-pressed', String(isActive));
            });
            const sortSection = document.getElementById('modalSortSection');
            const sortNote = document.getElementById('modalSortDisabledNote');
            if (sortSection) {
                if (shuffle) {
                    sortSection.classList.add('disabled');
                } else {
                    sortSection.classList.remove('disabled');
                }
            }
            if (sortNote) {
                if (shuffle) {
                    sortNote.classList.remove('d-none');
                } else {
                    sortNote.classList.add('d-none');
                }
            }
        }

        function updateModalSortDropdown(value) {
            const select = document.getElementById('modal_sort_by');
            select.value = [...select.options].some(option => option.value === value && !option.disabled)
                ? value : 'default';
            const order = document.querySelector('#modalSortOrderGroup .modal-segmented-btn.active')?.dataset.order;
            updateSortOrderUI(order || 'desc', select.value);
        }

        const PREVIEW_ANIME_ITEMS = [
            {
                title: "Attack on Titan",
                cover: "https://s4.anilist.co/file/anilistcdn/media/anime/cover/large/bx16498-buvcRTBx4NSm.jpg",
                banner: "https://s4.anilist.co/file/anilistcdn/media/anime/banner/16498-8jpFCOcDmneX.jpg",
                score: "8.9",
                episodes: 75,
                year: 2013,
                imdb_id: "tt2560140"
            },
            {
                title: "Demon Slayer: Kimetsu no Yaiba",
                cover: "https://s4.anilist.co/file/anilistcdn/media/anime/cover/large/bx101922-WBsBl0ClmgYL.jpg",
                banner: "https://s4.anilist.co/file/anilistcdn/media/anime/banner/101922-33MtJGsUSxga.jpg",
                score: "8.5",
                episodes: 26,
                year: 2019,
                imdb_id: "tt9335498"
            },
            {
                title: "JUJUTSU KAISEN",
                cover: "https://s4.anilist.co/file/anilistcdn/media/anime/cover/large/bx113415-LHBAeoZDIsnF.jpg",
                banner: "https://s4.anilist.co/file/anilistcdn/media/anime/banner/113415-jQBSkxWAAk83.jpg",
                score: "8.6",
                episodes: 24,
                year: 2020,
                imdb_id: "tt12343534"
            },
            {
                title: "Death Note",
                cover: "https://s4.anilist.co/file/anilistcdn/media/anime/cover/large/bx1535-kUgkcrfOrkUM.jpg",
                banner: "https://s4.anilist.co/file/anilistcdn/media/anime/banner/1535.jpg",
                score: "9.0",
                episodes: 37,
                year: 2006,
                imdb_id: "tt0877057"
            },
            {
                title: "My Hero Academia",
                cover: "https://s4.anilist.co/file/anilistcdn/media/anime/cover/large/bx21459-nYh85uj2Fuwr.jpg",
                banner: "https://s4.anilist.co/file/anilistcdn/media/anime/banner/21459-yeVkolGKdGUV.jpg",
                score: "8.1",
                episodes: 138,
                year: 2016,
                imdb_id: "tt5626028"
            },
            {
                title: "Hunter x Hunter",
                cover: "https://s4.anilist.co/file/anilistcdn/media/anime/cover/large/bx11061-y5gsT1hoHuHw.png",
                banner: "https://s4.anilist.co/file/anilistcdn/media/anime/banner/11061-8WkkTZ6duKpq.jpg",
                score: "9.1",
                episodes: 148,
                year: 2011,
                imdb_id: "tt2098220"
            },
            {
                title: "One-Punch Man",
                cover: "https://s4.anilist.co/file/anilistcdn/media/anime/cover/large/bx21087-B5DHjqZ3kW4b.jpg",
                banner: "https://s4.anilist.co/file/anilistcdn/media/anime/banner/21087-sHb9zUZFsHe1.jpg",
                score: "8.5",
                episodes: 12,
                year: 2015,
                imdb_id: "tt4508902"
            },
            {
                title: "ONE PIECE",
                cover: "https://s4.anilist.co/file/anilistcdn/media/anime/cover/large/bx21-ELSYx3yMPcKM.jpg",
                banner: "https://s4.anilist.co/file/anilistcdn/media/anime/banner/21-wf37VakJmZqs.jpg",
                score: "8.7",
                episodes: 1100,
                year: 1999,
                imdb_id: "tt0388629"
            },
            {
                title: "Tokyo Ghoul",
                cover: "https://s4.anilist.co/file/anilistcdn/media/anime/cover/medium/b20605-k665mVkSug8D.jpg",
                banner: "https://s4.anilist.co/file/anilistcdn/media/anime/banner/20605-RCJ7M71zLmrh.jpg",
                score: "7.8",
                episodes: 12,
                year: 2014,
                imdb_id: "tt3741634"
            },
            {
                title: "Attack on Titan Season 2",
                cover: "https://s4.anilist.co/file/anilistcdn/media/anime/cover/large/bx20958-HuFJyr54Mmir.jpg",
                banner: "https://s4.anilist.co/file/anilistcdn/media/anime/banner/20958-Y7eQdz9VENBD.jpg",
                score: "8.5",
                episodes: 12,
                year: 2017,
                imdb_id: "tt2560140"
            },
            {
                title: "Fullmetal Alchemist: Brotherhood",
                cover: "https://s4.anilist.co/file/anilistcdn/media/anime/cover/large/bx5114-nSWCgQlmOMtj.jpg",
                banner: "https://s4.anilist.co/file/anilistcdn/media/anime/banner/5114-q0V5URebphSG.jpg",
                score: "9.2",
                episodes: 64,
                year: 2009,
                imdb_id: "tt1374989"
            },
            {
                title: "Naruto",
                cover: "https://s4.anilist.co/file/anilistcdn/media/anime/cover/large/bx20-dE6UHbFFg1A5.jpg",
                banner: "https://s4.anilist.co/file/anilistcdn/media/anime/banner/20-HHxhPj5JD13a.jpg",
                score: "8.2",
                episodes: 220,
                year: 2002,
                imdb_id: "tt0409591"
            },
            {
                title: "Sword Art Online",
                cover: "https://s4.anilist.co/file/anilistcdn/media/anime/cover/large/bx11757-SxYDUzdr9rh2.jpg",
                banner: "https://s4.anilist.co/file/anilistcdn/media/anime/banner/11757-TlEEV9weG4Ag.jpg",
                score: "7.5",
                episodes: 25,
                year: 2012,
                imdb_id: "tt2250192"
            },
            {
                title: "Mob Psycho 100",
                cover: "https://media.kitsu.app/anime/11578/poster_image/large-e969f8a688549dd8e02ffd59f49122e9.jpeg",
                banner: "https://images.metahub.space/background/medium/tt5897304/img",
                score: "8.5",
                episodes: 12,
                year: 2016,
                imdb_id: "tt5897304"
            },
            {
                title: "Cyberpunk: Edgerunners",
                cover: "https://media.kitsu.app/anime/43248/poster_image/large-a9fe312b804fd8067d13c5ca4bef3ae6.jpeg",
                banner: "https://images.metahub.space/background/medium/tt12590266/img",
                score: "8.6",
                episodes: 10,
                year: 2022,
                imdb_id: "tt12590266"
            }
        ];

        let currentPreviewAnimeList = [...PREVIEW_ANIME_ITEMS];
        const catalogItemsCache = {};
        const catalogFetchPromises = {};

        function findPendingCustomCatalog(catId) {
            if (!catId || !catId.startsWith('pending_')) return null;
            const input = document.getElementById('custom_catalogs_json');
            if (!input || !input.value) return null;
            try {
                const list = JSON.parse(input.value);
                if (!Array.isArray(list)) return null;
                return list.find(entry => entry && entry.id === catId) || null;
            } catch {
                return null;
            }
        }

        function fetchCatalogItems(catId, isDubbed = false, dubLang = 'english') {
            if (catId === 'anisync_search') {
                const searchInput = document.getElementById('modalSearchPreviewInput');
                const query = (searchInput ? searchInput.value.trim() : '') || defaultSearchQuery;
                return fetchSearchCatalogItems(query, isDubbed, dubLang);
            }
            const normLang = (dubLang || 'english').toLowerCase();
            const pendingEntry = findPendingCustomCatalog(catId);
            const regionVal = pendingEntry && pendingEntry.kind === 'tmdb_streaming'
                ? (document.getElementById('content_region')?.value || 'US')
                : '';
            const pendingKeySuffix = pendingEntry ? `_${regionVal}_${JSON.stringify(pendingEntry.params || {})}` : '';
            const cacheKey = `${catId}_${isDubbed ? 'dub_' + normLang : 'all'}${pendingKeySuffix}`;
            if (catalogItemsCache[cacheKey]) {
                return Promise.resolve(catalogItemsCache[cacheKey]);
            }
            if (catalogFetchPromises[cacheKey]) {
                return catalogFetchPromises[cacheKey];
            }
            if (!window.currentUserId) {
                return Promise.resolve(PREVIEW_ANIME_ITEMS);
            }

            let requestPromise;
            if (pendingEntry) {
                const payload = {
                    kind: pendingEntry.kind,
                    params: pendingEntry.params || {},
                    include_metas: true,
                    audio: isDubbed ? 'dubbed' : 'all',
                    dub_language: normLang,
                };
                if (pendingEntry.kind === 'tmdb_streaming' && regionVal) {
                    payload.content_region = regionVal;
                }
                if (pendingEntry.kind === 'mdblist') {
                    const keyEl = document.getElementById('mdblist_api_key');
                    if (keyEl && keyEl.value.trim()) payload.mdblist_api_key = keyEl.value.trim();
                }
                requestPromise = fetch('/custom-catalog/preview', {
                    method: 'POST',
                    headers: {'Content-Type': 'application/json', 'Accept': 'application/json'},
                    body: JSON.stringify(payload),
                });
            } else {
                let fetchUrl = `/${window.currentUserId}/catalog/anime/${catId}.json?limit=50&preview=1&_ts=${Date.now()}`;
                if (isDubbed) {
                    fetchUrl += `&audio=dubbed&dub_language=${encodeURIComponent(normLang)}`;
                } else {
                    fetchUrl += `&audio=all`;
                }
                requestPromise = fetch(fetchUrl);
            }
            catalogFetchPromises[cacheKey] = requestPromise
                .then(res => {
                    if (!res.ok) throw new Error(`HTTP ${res.status}`);
                    return res.json();
                })
                .then(data => {
                    const metas = (data && data.metas) || [];
                    if (metas.length === 0) {
                        if (isDubbed) {
                            catalogItemsCache[cacheKey] = [];
                            delete catalogFetchPromises[cacheKey];
                            return [];
                        }
                        const sampleFallback = PREVIEW_ANIME_ITEMS.map(i => ({ ...i, is_sample_fallback: true }));
                        catalogItemsCache[cacheKey] = sampleFallback;
                        catalogItemsCache[catId] = sampleFallback;
                        delete catalogFetchPromises[cacheKey];
                        return sampleFallback;
                    }
                    const items = metas.map(m => {
                        let scoreStr = '';
                        const rawScore = (m.score !== undefined && m.score !== null)
                            ? m.score
                            : (m.average_score !== undefined && m.average_score !== null)
                                ? m.average_score
                                : (m.imdbRating !== undefined && m.imdbRating !== null)
                                    ? m.imdbRating
                                    : (m.rating !== undefined && m.rating !== null)
                                        ? m.rating
                                        : null;
                        if (rawScore !== null && rawScore !== undefined) {
                            let numScore = parseFloat(rawScore);
                            if (!isNaN(numScore) && numScore > 0) {
                                if (numScore > 10) numScore = numScore / 10;
                                scoreStr = numScore.toFixed(1);
                            }
                        }
                        let eps = parseInt(m.episodes) || parseInt(m.total_episodes) || parseInt(m.num_episodes) || 0;
                        if (!eps && m.next_episode) {
                            eps = Math.max(0, parseInt(m.next_episode) - 1);
                        }
                        let yr = parseInt(m.year) || 0;
                        if (!yr && m.releaseInfo) {
                            const matchYr = String(m.releaseInfo).match(/\b(19\d\d|20\d\d)\b/);
                            if (matchYr) yr = parseInt(matchYr[1]);
                        }
                        const hasRealBanner = m.background && m.background !== m.poster && m.background !== m.cover;
                        const defaultLandscape = hasRealBanner
                            ? m.background
                            : (m.imdb_id ? `https://images.metahub.space/background/medium/${m.imdb_id}/img` : (m.background || m.poster || m.cover || ''));
                        const isBadge = !!m.is_badge || (typeof m.poster === 'string' && m.poster.includes('/poster/') && m.poster.includes('badge=new'));
                        return {
                            title: m.name || m.title || '',
                            cover: m.portrait_poster || (m.posterShape === 'landscape' ? (m.clean_poster || m.cover || m.poster) : m.poster) || m.cover || '',
                            landscape_poster: m.landscape_poster || m.background || defaultLandscape,
                            clean_poster: m.clean_poster || m.cover || m.poster || '',
                            art_poster: m.art_poster || '',
                            imdb_id: m.imdb_id || '',
                            banner: defaultLandscape,
                            is_badge: isBadge,
                            score: scoreStr,
                            airing_date: parseInt(m.airing_at) || 0,
                            next_episode: parseInt(m.next_episode) || 0,
                            episodes: eps,
                            year: yr,
                            updated_at: parseInt(m.updated_at) || 0
                        };
                    });
                    catalogItemsCache[cacheKey] = items;
                    if (!isDubbed) {
                        catalogItemsCache[catId] = items;
                    }
                    delete catalogFetchPromises[cacheKey];
                    return items;
                })
                .catch(err => {
                    console.warn(`Could not load preview items for ${catId}:`, err);
                    delete catalogFetchPromises[cacheKey];
                    return isDubbed ? [] : PREVIEW_ANIME_ITEMS;
                });

            return catalogFetchPromises[cacheKey];
        }

        function fetchSearchCatalogItems(query, isDubbed = false, dubLang = 'english') {
            const rawQuery = (query !== null && query !== undefined ? query : '').trim();
            const effectiveQuery = rawQuery || defaultSearchQuery;
            const normLang = (dubLang || 'english').toLowerCase();
            const cacheKey = 'search_' + effectiveQuery.toLowerCase() + '_' + (isDubbed ? 'dub_' + normLang : 'all');
            if (catalogItemsCache[cacheKey]) {
                const cachedItems = catalogItemsCache[cacheKey];
                if (Array.isArray(cachedItems)) {
                    return Promise.resolve(cachedItems);
                }
            }
            if (catalogFetchPromises[cacheKey]) return catalogFetchPromises[cacheKey];
            if (!window.currentUserId) {
                return Promise.resolve(PREVIEW_ANIME_ITEMS);
            }
            let fetchUrl = `/${window.currentUserId}/catalog/anime/anisync_search/search=${encodeURIComponent(effectiveQuery)}.json?_ts=${Date.now()}`;
            if (isDubbed) {
                fetchUrl += `&audio=dubbed&dub_language=${encodeURIComponent(normLang)}`;
            } else {
                fetchUrl += `&audio=all`;
            }
            catalogFetchPromises[cacheKey] = fetch(fetchUrl, { cache: 'no-store' })
                .then(res => {
                    if (!res.ok) throw new Error(`HTTP ${res.status}`);
                    return res.json();
                })
                .then(data => {
                    const metas = (data && data.metas) || [];
                    if (metas.length === 0) {
                        if (isDubbed || rawQuery) {
                            catalogItemsCache[cacheKey] = [];
                            return [];
                        }
                        const sampleFallback = PREVIEW_ANIME_ITEMS.map(i => ({ ...i, is_sample_fallback: true }));
                        catalogItemsCache[cacheKey] = sampleFallback;
                        catalogItemsCache['anisync_search'] = sampleFallback;
                        return sampleFallback;
                    }
                    const items = metas.filter(m => {
                        const sub = (m.subtype || '').toLowerCase();
                        const fmt = (m.format || '').toLowerCase();
                        return sub !== 'music' && fmt !== 'music';
                    }).map(m => {
                        let scoreVal = 0;
                        if (m.score !== undefined && m.score !== null && !isNaN(parseFloat(m.score))) {
                            scoreVal = parseFloat(m.score);
                        } else if (m.imdbRating !== undefined && m.imdbRating !== null && !isNaN(parseFloat(m.imdbRating))) {
                            scoreVal = parseFloat(m.imdbRating);
                        } else if (m.rating !== undefined && m.rating !== null && !isNaN(parseFloat(m.rating))) {
                            scoreVal = parseFloat(m.rating);
                        }
                        const scoreStr = scoreVal > 0 ? (Number.isInteger(scoreVal) ? scoreVal.toFixed(1) : String(scoreVal)) : '0.0';

                        let eps = parseInt(m.episodes) || 0;
                        if (!eps && m.next_episode) {
                            eps = Math.max(0, parseInt(m.next_episode) - 1);
                        }
                        const hasRealBanner = m.background && m.background !== m.poster && m.background !== m.cover;
                        const defaultLandscape = hasRealBanner
                            ? m.background
                            : (m.imdb_id ? `https://images.metahub.space/background/medium/${m.imdb_id}/img` : (m.background || m.poster || m.cover || ''));
                        const isBadge = !!m.is_badge || (typeof m.poster === 'string' && m.poster.includes('/poster/') && m.poster.includes('badge=new'));
                        let yr = parseInt(m.year) || 0;
                        let dateVal = parseInt(m.date_val) || 0;
                        const relDate = m.release_date || (m.start_date ? String(m.start_date) : '');
                        if (!dateVal && relDate) {
                            const p = relDate.split('-');
                            if (p.length >= 1 && !isNaN(parseInt(p[0]))) {
                                const y = parseInt(p[0]);
                                const mo = p.length >= 2 && !isNaN(parseInt(p[1])) ? parseInt(p[1]) : 0;
                                const da = p.length >= 3 && !isNaN(parseInt(p[2])) ? parseInt(p[2]) : 0;
                                dateVal = y * 10000 + mo * 100 + da;
                                if (!yr) yr = y;
                            }
                        }
                        if (!yr && m.releaseInfo) {
                            const match = String(m.releaseInfo).match(/\b(19\d\d|20\d\d)\b/);
                            if (match) yr = parseInt(match[1]);
                        }
                        if (!dateVal && yr) {
                            dateVal = yr * 10000;
                        }

                        return {
                            title: m.name || m.title || '',
                            cover: m.poster || m.cover || '',
                            clean_poster: m.clean_poster || m.cover || m.poster || '',
                            art_poster: m.art_poster || '',
                            imdb_id: m.imdb_id || '',
                            banner: defaultLandscape,
                            is_badge: isBadge,
                            score: scoreStr,
                            airing_date: parseInt(m.airing_at) || 0,
                            next_episode: parseInt(m.next_episode) || 0,
                            episodes: eps,
                            year: yr,
                            date_val: dateVal,
                            release_date: relDate || (yr ? String(yr) : ''),
                            updated_at: parseInt(m.updated_at) || 0
                        };
                    });
                    catalogItemsCache[cacheKey] = items;
                    if (!isDubbed) {
                        catalogItemsCache['search_' + effectiveQuery.toLowerCase()] = items;
                    }
                    return items;
                })
                .catch(err => {
                    console.warn(`Could not load search preview for "${query}":`, err);
                    return isDubbed ? [] : PREVIEW_ANIME_ITEMS;
                })
                .finally(() => { delete catalogFetchPromises[cacheKey]; });
            return catalogFetchPromises[cacheKey];
        }

        window.fetchDefaultSearchPreview = async () => {
            const items = await fetchSearchCatalogItems(defaultSearchQuery);
            return items === PREVIEW_ANIME_ITEMS ? [] : items;
        };

        let searchPreviewDebounceTimer = null;
        function onModalSearchPreviewInput() {
            if (activeModalCatalogId !== 'anisync_search') return;
            clearTimeout(searchPreviewDebounceTimer);
            searchPreviewDebounceTimer = setTimeout(() => {
                if (activeModalCatalogId !== 'anisync_search') return;
                const queryInput = document.getElementById('modalSearchPreviewInput');
                const query = queryInput ? queryInput.value.trim() : '';
                loadCatalogPreviewItems('anisync_search', query);
            }, 300);
        }
        window.onModalSearchPreviewInput = onModalSearchPreviewInput;

        window.clearModalSearchPreview = function() {
            const queryInput = document.getElementById('modalSearchPreviewInput');
            if (queryInput) {
                clearTimeout(searchPreviewDebounceTimer);
                queryInput.value = '';
                queryInput.focus();
                loadCatalogPreviewItems('anisync_search', '');
            }
        };

        function applySortAndShuffle(items, cfg) {
            if (!items || items.length === 0) return [];
            let list = [...items];

            if (cfg && cfg.shuffle) {
                return shuffleArray(list);
            }

            const sortBy = (cfg && cfg.sort_by) || 'default';
            const sortOrder = (cfg && cfg.sort_order) || 'desc';
            const isAsc = sortOrder === 'asc';

            if (sortBy !== 'default') {
                list.sort((a, b) => {
                    let aVal = 0;
                    let bVal = 0;
                    let isNumeric = true;

                    if (sortBy === 'score') {
                        aVal = parseFloat(a.score) || 0;
                        bVal = parseFloat(b.score) || 0;
                    } else if (sortBy === 'release_date' || sortBy === 'year') {
                        aVal = parseInt(a.date_val || (a.year ? a.year * 10000 : 0)) || 0;
                        bVal = parseInt(b.date_val || (b.year ? b.year * 10000 : 0)) || 0;
                    } else if (sortBy === 'airing_date') {
                        aVal = parseInt(a.airing_date) || 0;
                        bVal = parseInt(b.airing_date) || 0;
                    } else if (sortBy === 'episodes') {
                        aVal = parseInt(a.episodes) || 0;
                        bVal = parseInt(b.episodes) || 0;
                    } else if (sortBy === 'last_updated') {
                        aVal = parseInt(a.updated_at) || 0;
                        bVal = parseInt(b.updated_at) || 0;
                    } else if (sortBy === 'title') {
                        isNumeric = false;
                    }

                    if (isNumeric) {
                        const aMissing = aVal <= 0;
                        const bMissing = bVal <= 0;

                        // Missing/zero values ALWAYS go to the very end regardless of Asc or Desc!
                        if (aMissing && bMissing) {
                            const tie = (a.title || '').localeCompare(b.title || '');
                            return isAsc ? tie : -tie;
                        }
                        if (aMissing) return 1;
                        if (bMissing) return -1;

                        const diff = aVal - bVal;
                        if (diff !== 0) {
                            return isAsc ? diff : -diff;
                        }
                    } else if (sortBy === 'title') {
                        const diff = (a.title || '').localeCompare(b.title || '');
                        if (diff !== 0) {
                            return isAsc ? diff : -diff;
                        }
                    }

                    // Deterministic tie-breaker by title (respect sort direction for consistent inversion)
                    const tie = (a.title || '').localeCompare(b.title || '');
                    return isAsc ? tie : -tie;
                });
            }

            return list;
        }

        function renderSkeletonPreview(shape) {
            const previewGrid = document.getElementById('modalPreviewGrid');
            if (!previewGrid) return;
            const count = 12;
            const cardsHtml = Array.from({ length: count }).map(() => `
                <div class="preview-card skeleton"></div>
            `).join('');
            previewGrid.className = `preview-grid ${shape === 'landscape' ? 'landscape' : 'portrait'}`;
            previewGrid.innerHTML = cardsHtml;
        }

        function loadCatalogPreviewItems(catId, searchQuery = null) {
            const cfg = catalogConfigs[catId] || {};
            const isDubbed = Boolean(cfg.audio === 'dubbed' || cfg.dubbed);
            const dubLang = (cfg.dub_language || 'english').toLowerCase();
            const dubLangTitle = dubLang.charAt(0).toUpperCase() + dubLang.slice(1);
            const countEl = document.getElementById('modalPreviewCount');
            const searchBar = document.getElementById('modalSearchPreviewBar');
            const isSearch = (catId === 'anisync_search');

            if (searchBar) {
                searchBar.classList.toggle('d-none', !isSearch);
            }

            if (isSearch) {
                const searchInput = document.getElementById('modalSearchPreviewInput');
                const query = (searchQuery !== null ? searchQuery : searchInput?.value.trim()) || defaultSearchQuery;
                const cacheKey = 'search_' + query.toLowerCase() + '_' + (isDubbed ? 'dub_' + dubLang : 'all');

                if (catalogItemsCache[cacheKey]) {
                    const items = catalogItemsCache[cacheKey];
                    if (countEl) {
                        if (isDubbed) {
                            countEl.textContent = `${items.length} ${dubLangTitle} dubbed result${items.length === 1 ? '' : 's'}`;
                        } else {
                            countEl.textContent = `${items.length} result${items.length === 1 ? '' : 's'}`;
                        }
                    }
                    currentPreviewAnimeList = applySortAndShuffle(items, cfg);
                    updateModalLivePreview();
                    return;
                }

                renderSkeletonPreview(cfg.shape || 'poster');
                if (countEl) {
                    countEl.innerHTML = `<i class="fa-solid fa-circle-notch fa-spin me-1"></i>Searching...`;
                }

                fetchSearchCatalogItems(query, isDubbed, dubLang).then(items => {
                    if (activeModalCatalogId !== catId) return;
                    if (countEl) {
                        if (isDubbed) {
                            countEl.textContent = `${items.length} ${dubLangTitle} dubbed result${items.length === 1 ? '' : 's'}`;
                        } else {
                            countEl.textContent = `${items.length} result${items.length === 1 ? '' : 's'}`;
                        }
                    }
                    const currentCfg = catalogConfigs[catId] || {};
                    currentPreviewAnimeList = applySortAndShuffle(items, currentCfg);
                    updateModalLivePreview(true);
                });
                return;
            }

            // Normal catalog
            const cacheKey = `${catId}_${isDubbed ? 'dub_' + dubLang : 'all'}`;
            if (catalogItemsCache[cacheKey]) {
                const items = catalogItemsCache[cacheKey];
                if (countEl) {
                    if (items.length > 0 && items[0].is_sample_fallback) {
                        const isWatchlist = catId.startsWith('comb_') || catId.startsWith('mal_') || catId.startsWith('anilist_') || catId.startsWith('simkl_') || catId.startsWith('kitsu_');
                        const emptyDesc = isWatchlist ? 'Sample (0 in watchlist)' : 'Sample preview';
                        countEl.innerHTML = `<span class="badge bg-secondary text-light fw-normal py-1 px-2" style="font-size: 0.72rem;"><i class="fa-solid fa-circle-info me-1"></i>${emptyDesc}</span>`;
                    } else {
                        const countText = items.length >= 50
                            ? (isDubbed ? `Showing 50 ${dubLangTitle} dubbed titles` : `Showing 50 titles`)
                            : `${items.length} ${isDubbed ? dubLangTitle + ' dubbed ' : ''}title${items.length === 1 ? '' : 's'}`;
                        countEl.textContent = countText;
                    }
                }
                currentPreviewAnimeList = applySortAndShuffle(items, cfg);
                updateModalLivePreview();
                return;
            }

            // Otherwise, show skeleton loading state in preview
            renderSkeletonPreview(cfg.shape || 'poster');
            if (countEl) {
                countEl.innerHTML = `<i class="fa-solid fa-circle-notch fa-spin me-1"></i>Loading...`;
            }

            fetchCatalogItems(catId, isDubbed, dubLang).then(items => {
                if (activeModalCatalogId !== catId) return;
                if (countEl) {
                    if (items.length > 0 && items[0].is_sample_fallback) {
                        const isWatchlist = catId.startsWith('comb_') || catId.startsWith('mal_') || catId.startsWith('anilist_') || catId.startsWith('simkl_') || catId.startsWith('kitsu_');
                        const emptyDesc = isWatchlist ? 'Sample (0 in watchlist)' : 'Sample preview';
                        countEl.innerHTML = `<span class="badge bg-secondary text-light fw-normal py-1 px-2" style="font-size: 0.72rem;"><i class="fa-solid fa-circle-info me-1"></i>${emptyDesc}</span>`;
                    } else {
                        const countText = items.length >= 50
                            ? (isDubbed ? `Showing 50 ${dubLangTitle} dubbed titles` : `Showing 50 titles`)
                            : `${items.length} ${isDubbed ? dubLangTitle + ' dubbed ' : ''}title${items.length === 1 ? '' : 's'}`;
                        countEl.textContent = countText;
                    }
                }
                const currentCfg = catalogConfigs[catId] || {};
                currentPreviewAnimeList = applySortAndShuffle(items, currentCfg);
                updateModalLivePreview(true);
            }).catch(err => {
                console.error("Failed to load catalog items for preview:", err);
                if (activeModalCatalogId !== catId) return;
                if (countEl) {
                    countEl.innerHTML = `<span class="badge bg-danger text-light fw-normal py-1 px-2" style="font-size: 0.72rem;"><i class="fa-solid fa-triangle-exclamation me-1"></i>Failed to load preview</span>`;
                }
                const fallbackItems = PREVIEW_ANIME_ITEMS.map(i => ({ ...i, is_sample_fallback: true }));
                currentPreviewAnimeList = applySortAndShuffle(fallbackItems, catalogConfigs[catId] || {});
                updateModalLivePreview(true);
            });
        }

        function shuffleArray(array) {
            const arr = [...array];
            for (let i = arr.length - 1; i > 0; i--) {
                const j = Math.floor(Math.random() * (i + 1));
                [arr[i], arr[j]] = [arr[j], arr[i]];
            }
            if (arr.length > 1 && arr[0].title === array[0].title) {
                const tmp = arr[0];
                arr[0] = arr[1];
                arr[1] = tmp;
            }
            return arr;
        }

        const PREVIEW_FALLBACK_SVG_LANDSCAPE = "data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 320 180' width='320' height='180'%3E%3Cdefs%3E%3ClinearGradient id='bgl' x1='0%25' y1='0%25' x2='100%25' y2='100%25'%3E%3Cstop offset='0%25' stop-color='%231e1e2e'/%3E%3Cstop offset='100%25' stop-color='%2311111b'/%3E%3C/linearGradient%3E%3C/defs%3E%3Crect width='100%25' height='100%25' fill='url(%23bgl)'/%3E%3Cg fill='%236c7086' opacity='0.4'%3E%3Cpath d='M160 70c-11 0-20 9-20 20s9 20 20 20 20-9 20-20-9-20-20-20zm-35 60c-8 0-14 6-14 14v6h98v-6c0-8-6-14-14-14h-70z'/%3E%3C/g%3E%3C/svg%3E";
        const PREVIEW_FALLBACK_SVG_PORTRAIT = "data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 300 450' width='300' height='450'%3E%3Cdefs%3E%3ClinearGradient id='bgp' x1='0%25' y1='0%25' x2='100%25' y2='100%25'%3E%3Cstop offset='0%25' stop-color='%231e1e2e'/%3E%3Cstop offset='100%25' stop-color='%2311111b'/%3E%3C/linearGradient%3E%3C/defs%3E%3Crect width='100%25' height='100%25' fill='url(%23bgp)'/%3E%3Cg fill='%236c7086' opacity='0.4'%3E%3Cpath d='M150 180c-16.5 0-30 13.5-30 30s13.5 30 30 30 30-13.5 30-30-13.5-30-30-30zm-50 90c-11 0-20 9-20 20v10h140v-10c0-11-9-20-20-20H100z'/%3E%3C/g%3E%3C/svg%3E";

        window.handlePreviewImgError = function (img) {
            if (!img) return;
            const cleanSrc = img.getAttribute('data-clean-src');
            if (cleanSrc && !img.dataset.fallbackRetried && img.src !== cleanSrc) {
                img.dataset.fallbackRetried = '1';
                img.src = cleanSrc;
            } else if (!img.dataset.cacheBustRetried) {
                img.dataset.cacheBustRetried = '1';
                const targetSrc = cleanSrc || img.src;
                const sep = targetSrc.includes('?') ? '&' : '?';
                img.src = `${targetSrc}${sep}_cb=${Date.now()}`;
            } else {
                img.onerror = null;
                const isLandscape = img.closest('.preview-grid')?.classList.contains('landscape');
                img.src = isLandscape ? PREVIEW_FALLBACK_SVG_LANDSCAPE : PREVIEW_FALLBACK_SVG_PORTRAIT;
            }
        };

        function updateModalLivePreview(animate = false) {
            if (!activeModalCatalogId) return;
            const cfg = catalogConfigs[activeModalCatalogId] || {};
            const shape = cfg.shape || 'poster';
            const count = getCatalogOverrideCount(activeModalCatalogId);

            const providerInput = document.getElementById("poster_provider");
            const curProvider = providerInput ? providerInput.value : "none";
            const rpdbKey = (document.getElementById("rpdb_api_key")?.value || "").trim();
            const topKey = (document.getElementById("top_poster_key")?.value || "").trim();
            const customPattern = (document.getElementById("custom_poster_pattern")?.value || "").trim();

            const isConfigured = isPosterProviderConfigured();
            const isArtEnabled = isConfigured && (cfg.poster_art !== false);

            // Update Multi-Poster Live Grid
            const previewGrid = document.getElementById('modalPreviewGrid');
            if (previewGrid) {
                const listToRender = currentPreviewAnimeList;
                const countEl = document.getElementById('modalPreviewCount');
                const isDubbed = Boolean(cfg.audio === 'dubbed' || cfg.dubbed);
                const dubLang = (cfg.dub_language || 'english').toLowerCase();
                const dubLangTitle = dubLang.charAt(0).toUpperCase() + dubLang.slice(1);

                if (countEl && activeModalCatalogId === 'anisync_search') {
                    if (!listToRender || listToRender.length === 0) {
                        countEl.textContent = isDubbed ? `0 results (${dubLangTitle} dub)` : '0 results';
                    } else if (listToRender[0].is_sample_fallback) {
                        countEl.innerHTML = `<span class="badge bg-secondary text-light fw-normal py-1 px-2" style="font-size: 0.72rem;"><i class="fa-solid fa-circle-info me-1"></i>Sample preview (0 results)</span>`;
                    } else {
                        countEl.textContent = `${listToRender.length} ${isDubbed ? dubLangTitle + ' dubbed ' : ''}result${listToRender.length === 1 ? '' : 's'}`;
                    }
                } else if (countEl && isDubbed) {
                    if (!listToRender || listToRender.length === 0) {
                        countEl.textContent = `0 titles (${dubLangTitle} dub)`;
                    } else if (!listToRender[0].is_sample_fallback) {
                        const countText = listToRender.length >= 50
                            ? `Showing 50 ${dubLangTitle} dubbed titles`
                            : `${listToRender.length} ${dubLangTitle} dubbed title${listToRender.length === 1 ? '' : 's'}`;
                        countEl.textContent = countText;
                    }
                }

                if (!listToRender || listToRender.length === 0) {
                    previewGrid.className = 'preview-grid empty';
                    const isSearch = activeModalCatalogId === 'anisync_search';
                    const emptyIcon = isDubbed ? 'fa-microphone-slash' : (isSearch ? 'fa-magnifying-glass' : 'fa-folder-open');
                    const emptyTitle = isDubbed
                        ? `No ${dubLangTitle} dubs found`
                        : (isSearch ? 'No matches found' : 'Catalog is empty');
                    const emptyDesc = isDubbed
                        ? `No anime in this catalog have a verified ${dubLangTitle} dub`
                        : (isSearch ? 'Try searching for another anime title above' : 'No anime in this catalog yet');
                    previewGrid.innerHTML = `
                        <div class="preview-empty-state">
                            <i class="fa-solid ${emptyIcon}"></i>
                            <span class="preview-empty-title">${emptyTitle}</span>
                            <span class="preview-empty-desc">${emptyDesc}</span>
                        </div>
                    `;
                    return;
                }

                const fallbackCover = shape === 'landscape' ? PREVIEW_FALLBACK_SVG_LANDSCAPE : PREVIEW_FALLBACK_SVG_PORTRAIT;

                const escapeAttr = (str) => String(str || '')
                    .replace(/&/g, '&amp;')
                    .replace(/</g, '&lt;')
                    .replace(/>/g, '&gt;')
                    .replace(/"/g, '&quot;')
                    .replace(/'/g, '&#39;');

                const resolveItemPoster = (item) => {
                    if (shape === 'landscape') {
                        if (item.is_badge) {
                            return item.landscape_poster || item.banner || item.cover || fallbackCover;
                        }
                        return item.landscape_poster || item.banner || item.clean_poster || item.cover || fallbackCover;
                    }

                    // Portrait shape
                    if (item.is_badge) {
                        return item.cover || item.clean_poster || fallbackCover;
                    }
                    if (!isArtEnabled) {
                        return item.clean_poster || item.cover || fallbackCover;
                    }
                    if (item.imdb_id) {
                        if (curProvider === 'rpdb' && rpdbKey) {
                            return `https://api.ratingposterdb.com/${encodeURIComponent(rpdbKey)}/imdb/poster-default/${encodeURIComponent(item.imdb_id)}.jpg?fallback=true`;
                        }
                        if (curProvider === 'top_poster' && topKey) {
                            return `https://top-posters.com/${encodeURIComponent(topKey)}/imdb/poster-default/${encodeURIComponent(item.imdb_id)}.jpg`;
                        }
                        if (curProvider === 'custom' && customPattern) {
                            return customPattern
                                .replace('{imdb_id}', item.imdb_id)
                                .replace('{rpdb_key}', rpdbKey)
                                .replace('{top_key}', topKey);
                        }
                    }
                    if (item.art_poster && item.art_poster !== item.clean_poster) {
                        return item.art_poster;
                    }
                    return item.clean_poster || item.cover || fallbackCover;
                };

                const getCardTooltip = (item) => {
                    const curSort = cfg.sort_by || 'default';
                    let extra = '';
                    if (curSort === 'score') {
                        const num = parseFloat(item.score);
                        extra = (num && num > 0) ? `★ ${item.score}` : 'Unrated';
                    }
                    else if (curSort === 'release_date' || curSort === 'year') extra = `${item.release_date || item.year || 'N/A'}`;
                    else if (curSort === 'episodes') extra = `${item.episodes || 0} eps`;
                    else if (curSort === 'airing_date') {
                        if (item.airing_date) {
                            const d = new Date(item.airing_date * 1000);
                            extra = `Airs ${d.toLocaleDateString(undefined, { month: 'short', day: 'numeric' })}`;
                        } else {
                            extra = 'No upcoming air date';
                        }
                    }
                    return extra ? `${escapeAttr(item.title)} (${extra})` : escapeAttr(item.title);
                };

                if (shape === 'landscape') {
                    previewGrid.className = 'preview-grid landscape';
                    previewGrid.innerHTML = listToRender.slice(0, 50).map((item, index) => {
                        const src = resolveItemPoster(item);
                        const cleanSrc = item.banner || item.landscape_poster || item.clean_poster || fallbackCover;
                        const safeTitle = escapeAttr(item.title);
                        const cardTooltip = getCardTooltip(item);
                        return `
                            <div class="preview-card" title="${cardTooltip}">
                                <img src="${escapeAttr(src)}" alt="${safeTitle}" loading="${index < 12 ? 'eager' : 'lazy'}" referrerpolicy="no-referrer" data-clean-src="${escapeAttr(cleanSrc)}" onerror="handlePreviewImgError(this)" />
                            </div>
                        `;
                    }).join('');
                } else {
                    previewGrid.className = 'preview-grid portrait';
                    previewGrid.innerHTML = listToRender.slice(0, 50).map((item, index) => {
                        const src = resolveItemPoster(item);
                        const cleanSrc = item.clean_poster || item.cover || fallbackCover;
                        const safeTitle = escapeAttr(item.title);
                        const cardTooltip = getCardTooltip(item);
                        return `
                            <div class="preview-card" title="${cardTooltip}">
                                <img src="${escapeAttr(src)}" alt="${safeTitle}" loading="${index < 12 ? 'eager' : 'lazy'}" referrerpolicy="no-referrer" data-clean-src="${escapeAttr(cleanSrc)}" onerror="handlePreviewImgError(this)" />
                            </div>
                        `;
                    }).join('');
                }

                if (animate) {
                    previewGrid.classList.remove('animate-switch');
                    void previewGrid.offsetWidth;
                    previewGrid.classList.add('animate-switch');
                }
            }
        }

        window.setModalShape = function (shape) {
            if (!activeModalCatalogId) return;
            if (!catalogConfigs[activeModalCatalogId]) catalogConfigs[activeModalCatalogId] = {};
            const prevShape = catalogConfigs[activeModalCatalogId].shape || 'poster';
            catalogConfigs[activeModalCatalogId].shape = shape;
            updateShapeUI(shape);
            updateModalLivePreview(prevShape !== shape);
            updateCatalogRowBadge(activeModalCatalogId);
        };

        window.setModalPosterArt = function (enabled) {
            if (!activeModalCatalogId) return;
            if (!isPosterProviderConfigured()) return;
            if (!catalogConfigs[activeModalCatalogId]) catalogConfigs[activeModalCatalogId] = {};
            const val = Boolean(enabled);
            if (val) {
                delete catalogConfigs[activeModalCatalogId].poster_art;
            } else {
                catalogConfigs[activeModalCatalogId].poster_art = false;
            }
            updatePosterArtUI(val);
            updateModalLivePreview(true);
            updateCatalogRowBadge(activeModalCatalogId);
        };

        window.resetModalPosterArt = function () {
            if (!activeModalCatalogId) return;
            if (!isPosterProviderConfigured()) return;
            if (catalogConfigs[activeModalCatalogId]) {
                delete catalogConfigs[activeModalCatalogId].poster_art;
            }
            updatePosterArtUI(true);
            updateModalLivePreview(true);
            updateCatalogRowBadge(activeModalCatalogId);
        };

        window.setModalPlacement = function (placement) {
            if (!activeModalCatalogId) return;
            if (!catalogConfigs[activeModalCatalogId]) catalogConfigs[activeModalCatalogId] = {};
            if (placement === 'all') {
                delete catalogConfigs[activeModalCatalogId].placement;
            } else {
                catalogConfigs[activeModalCatalogId].placement = placement;
            }
            updatePlacementUI(placement);
            updateModalLivePreview();
            updateCatalogRowBadge(activeModalCatalogId);
        };

        window.onModalTitleChange = function (val) {
            if (!activeModalCatalogId) return;
            if (!catalogConfigs[activeModalCatalogId]) catalogConfigs[activeModalCatalogId] = {};
            const defName = defaultCatalogNames[activeModalCatalogId] || activeModalCatalogId;
            const trimmed = (val || '').trim();
            if (trimmed === '' || trimmed === defName) {
                catalogConfigs[activeModalCatalogId].title = '';
            } else {
                catalogConfigs[activeModalCatalogId].title = val;
            }
            updateModalLivePreview();
            updateCatalogRowBadge(activeModalCatalogId);
        };

        window.resetModalTitle = function () {
            if (!activeModalCatalogId) return;
            const defName = defaultCatalogNames[activeModalCatalogId] || activeModalCatalogId;
            const input = document.getElementById('modalInputTitle');
            if (input) input.value = defName;
            if (catalogConfigs[activeModalCatalogId]) {
                catalogConfigs[activeModalCatalogId].title = '';
            }
            updateModalLivePreview();
            updateCatalogRowBadge(activeModalCatalogId);
        };

        function getActiveModalBaseItems() {
            if (!activeModalCatalogId) return PREVIEW_ANIME_ITEMS;
            const cfg = catalogConfigs[activeModalCatalogId] || {};
            const isDubbed = Boolean(cfg.audio === 'dubbed' || cfg.dubbed);
            const dubLang = (cfg.dub_language || 'english').toLowerCase();
            if (activeModalCatalogId === 'anisync_search') {
                const searchInput = document.getElementById('modalSearchPreviewInput');
                const query = (searchInput ? searchInput.value.trim() : '') || defaultSearchQuery;
                const cacheKey = 'search_' + query.toLowerCase() + '_' + (isDubbed ? 'dub_' + dubLang : 'all');
                if (catalogItemsCache[cacheKey] !== undefined) {
                    return catalogItemsCache[cacheKey];
                }
                const baseKey = 'search_' + query.toLowerCase();
                if (catalogItemsCache[baseKey] !== undefined) {
                    return catalogItemsCache[baseKey];
                }
                if (catalogItemsCache['anisync_search'] !== undefined) {
                    return catalogItemsCache['anisync_search'];
                }
                return PREVIEW_ANIME_ITEMS;
            }
            const cacheKey = `${activeModalCatalogId}_${isDubbed ? 'dub_' + dubLang : 'all'}`;
            if (catalogItemsCache[cacheKey] !== undefined) {
                return catalogItemsCache[cacheKey];
            }
            return catalogItemsCache[activeModalCatalogId] !== undefined ? catalogItemsCache[activeModalCatalogId] : PREVIEW_ANIME_ITEMS;
        }

        window.onModalSortByChange = function (val) {
            if (!activeModalCatalogId) return;
            const allowed = getAllowedSortsForCatalog(activeModalCatalogId);
            if (val !== 'default' && !allowed.includes(val)) {
                val = 'default';
            }
            if (!catalogConfigs[activeModalCatalogId]) catalogConfigs[activeModalCatalogId] = {};
            if (val === 'default') {
                delete catalogConfigs[activeModalCatalogId].sort_by;
            } else {
                catalogConfigs[activeModalCatalogId].sort_by = val;
            }
            updateModalSortDropdown(val);
            const curOrder = catalogConfigs[activeModalCatalogId].sort_order || 'desc';
            updateSortOrderUI(curOrder, val);
            const baseItems = getActiveModalBaseItems();
            currentPreviewAnimeList = applySortAndShuffle(baseItems, catalogConfigs[activeModalCatalogId]);
            updateModalLivePreview(true);
            updateCatalogRowBadge(activeModalCatalogId);
        };

        window.setModalSortOrder = function (order) {
            if (!activeModalCatalogId) return;
            if (!catalogConfigs[activeModalCatalogId]) catalogConfigs[activeModalCatalogId] = {};
            catalogConfigs[activeModalCatalogId].sort_order = order;
            const curSort = catalogConfigs[activeModalCatalogId].sort_by || 'default';
            updateSortOrderUI(order, curSort);
            const baseItems = getActiveModalBaseItems();
            currentPreviewAnimeList = applySortAndShuffle(baseItems, catalogConfigs[activeModalCatalogId]);
            updateModalLivePreview(true);
            updateCatalogRowBadge(activeModalCatalogId);
        };

        window.resetModalSort = function () {
            if (!activeModalCatalogId) return;
            if (catalogConfigs[activeModalCatalogId]) {
                delete catalogConfigs[activeModalCatalogId].sort_by;
                delete catalogConfigs[activeModalCatalogId].sort_order;
            }
            updateModalSortDropdown('default');
            updateSortOrderUI('desc', 'default');
            const baseItems = getActiveModalBaseItems();
            currentPreviewAnimeList = applySortAndShuffle(baseItems, catalogConfigs[activeModalCatalogId] || {});
            updateModalLivePreview(true);
            updateCatalogRowBadge(activeModalCatalogId);
        };

        window.setModalShuffle = function (shuffle) {
            if (!activeModalCatalogId) return;
            if (!catalogConfigs[activeModalCatalogId]) catalogConfigs[activeModalCatalogId] = {};
            catalogConfigs[activeModalCatalogId].shuffle = Boolean(shuffle);
            updateShuffleUI(Boolean(shuffle));
            const baseItems = getActiveModalBaseItems();
            currentPreviewAnimeList = applySortAndShuffle(baseItems, catalogConfigs[activeModalCatalogId]);
            updateModalLivePreview(true);
            updateCatalogRowBadge(activeModalCatalogId);
        };

        window.setModalAudio = function (mode) {
            if (!activeModalCatalogId) return;
            if (!catalogConfigs[activeModalCatalogId]) catalogConfigs[activeModalCatalogId] = {};
            catalogConfigs[activeModalCatalogId].audio = mode;
            catalogConfigs[activeModalCatalogId].dubbed = (mode === 'dubbed');
            if (mode === 'dubbed' && !catalogConfigs[activeModalCatalogId].dub_language) {
                catalogConfigs[activeModalCatalogId].dub_language = 'english';
            }
            const curLang = catalogConfigs[activeModalCatalogId].dub_language || 'english';
            updateAudioUI(mode, curLang);
            updateCatalogRowBadge(activeModalCatalogId);
            loadCatalogPreviewItems(activeModalCatalogId);
        };

        window.resetCurrentCatalogConfig = function () {
            if (!activeModalCatalogId) return;
            const defName = defaultCatalogNames[activeModalCatalogId] || 'Catalog';
            catalogConfigs[activeModalCatalogId] = {
                shape: 'poster',
                title: '',
                placement: 'all',
                sort_by: 'default',
                sort_order: 'desc',
                shuffle: false,
                poster_art: true,
                audio: 'all',
                dubbed: false,
                dub_language: 'english'
            };
            renderCatalogConfigModal(activeModalCatalogId);
            updateCatalogRowBadge(activeModalCatalogId);
            showToast(`Reset settings for ${defName}`, 'info');
        };

        window.prefetchVisibleCatalogs = function () {
            const items = document.querySelectorAll('.catalog-order-item:not(.d-none)');
            const ids = Array.from(items).map(el => el.getAttribute('data-id')).filter(Boolean).slice(0, 6);
            ids.forEach(id => {
                if (!catalogItemsCache[id]) {
                    fetchCatalogItems(id);
                }
            });
        };

        // Prefetch on mouse hover over catalog row or configure button
        document.addEventListener('mouseover', function (e) {
            const row = e.target.closest('.catalog-order-item') || e.target.closest('.catalog-config-btn');
            if (row) {
                const catId = row.getAttribute('data-id') || row.id?.replace('cfg_btn_', '');
                if (catId && !catalogItemsCache[catId]) {
                    fetchCatalogItems(catId);
                }
            }
        });

        const list = document.getElementById("drag-drop-catalog-list");

        function updateSortedInput() {
            if (!list) return;
            const items = [...list.querySelectorAll(".catalog-order-item")];
            const ids = items.map(item => item.getAttribute("data-id"));
            document.getElementById("sorted_catalogs").value = ids.join(",");
        }

        // Keep hidden rows in the order that is written to the preferences form.
        updateSortedInput();
        initCatalogEditor(list, updateSortedInput);

        // Handle dynamic show/hide for catalog-dependent settings
        const enableCatalogsCheckbox = document.getElementById("enable_catalogs");
        const watchlistOptionsContainer = document.getElementById("watchlist-options-container");
        const catalogManagementCard = document.getElementById("catalog-management-card");
        const enableRecsCheckbox = document.getElementById("enable_recommendations");
        const enableDiscoveryCheckbox = document.getElementById("enable_discovery_catalogs");
        const combineCheckbox = document.getElementById("combine_watchlists");

        const kitsuActive = configureInit.trackerConnections?.kitsu && !configureInit.trackerExpired?.kitsu;
        const kitsuLinked = configureInit.trackerConnections?.kitsu;
        const kitsuEnabledCheckbox = document.getElementById("kitsu_enabled");
        const kitsuSyncCheckbox = document.getElementById("kitsu_sync_progress");

        function syncCatalogManagement(isInitialLoad = false, anchorEl = null) {
            const anchorRect = !isInitialLoad && anchorEl && anchorEl.getClientRects().length
                ? anchorEl.getBoundingClientRect()
                : null;
            const malToken = configureInit.trackerConnections?.mal;
            const alToken = configureInit.trackerConnections?.anilist;
            const simklToken = configureInit.trackerConnections?.simkl;
            const enableCatalogs = enableCatalogsCheckbox && enableCatalogsCheckbox.checked;
            const enableRecs = enableRecsCheckbox && enableRecsCheckbox.checked;
            const enableDiscovery = enableDiscoveryCheckbox && enableDiscoveryCheckbox.checked;
            const combineEnabled = combineCheckbox && combineCheckbox.checked;

            if (watchlistOptionsContainer) {
                watchlistOptionsContainer.style.display = enableCatalogs ? "block" : "none";
            }
            const optionsDiv = document.getElementById("recommendations-options");
            if (optionsDiv) {
                optionsDiv.style.display = enableRecs ? "block" : "none";
            }
            // The manifest filters inactive groups. Keep their checkboxes in the
            // form so a save while hidden preserves even an all-unchecked group.
            const trackers = {
                mal: malToken && document.getElementById("mal_enabled")?.checked !== false,
                anilist: alToken && document.getElementById("anilist_enabled")?.checked !== false,
                simkl: simklToken && document.getElementById("simkl_enabled")?.checked !== false,
                kitsu: kitsuActive && kitsuEnabledCheckbox?.checked,
            };
            for (const [source, active] of Object.entries(trackers)) {
                document.querySelectorAll(`.catalog-order-item[data-source="${source}"]`).forEach(item => {
                    const extra = item.hasAttribute('data-extra-list');
                    const hidden = extra ? configureInit.trackerExpired?.[source] : combineEnabled;
                    item.classList.toggle('d-none', !enableCatalogs || !active || !!hidden);
                });
            }
            const showCombined = enableCatalogs && combineEnabled && Object.values(trackers).some(Boolean);
            document.querySelectorAll('.catalog-order-item[data-source="combined"]').forEach(item => {
                item.classList.toggle('d-none', !showCombined);
            });

            const recItems = document.querySelectorAll('.catalog-order-item[data-source="rec"]');
            recItems.forEach(item => {
                if (item.dataset.themeNumber || item.dataset.slotNumber || item.dataset.id === 'anisync_theme') return;
                const cb = item.querySelector('.catalog-checkbox');
                const isSlot = item.dataset.id.startsWith('anisync_item_') || item.dataset.id === 'anisync_liked';
                if (!enableRecs) {
                    item.classList.add("d-none");
                    if (cb && !isSlot) cb.checked = false;
                } else {
                    const wasHidden = item.classList.contains("d-none");
                    item.classList.remove("d-none");
                    if (!isInitialLoad && cb && wasHidden && !isSlot) {
                        cb.checked = true;
                    }
                }
            });

            const discoveryItems = document.querySelectorAll('.catalog-order-item[data-source="discovery"]');
            discoveryItems.forEach(item => {
                const cb = item.querySelector('.catalog-checkbox');
                if (!enableDiscovery) {
                    item.classList.add("d-none");
                    if (cb) cb.checked = false;
                } else {
                    const wasHidden = item.classList.contains("d-none");
                    item.classList.remove("d-none");
                    if (!isInitialLoad && cb && wasHidden) {
                        cb.checked = true;
                    }
                }
            });

            const enableSearch = enableSearchCheckbox && enableSearchCheckbox.checked;
            const searchItems = document.querySelectorAll('.catalog-order-item[data-source="search"]');
            searchItems.forEach(item => {
                const cb = item.querySelector('.catalog-checkbox');
                if (!enableSearch) {
                    item.classList.add("d-none");
                    if (cb) cb.checked = false;
                } else {
                    const wasHidden = item.classList.contains("d-none");
                    item.classList.remove("d-none");
                    if (!isInitialLoad && cb && wasHidden) {
                        cb.checked = true;
                    }
                }
            });

            updateSortedInput();

            const shouldShowCard = malToken || alToken || simklToken || kitsuLinked || enableRecs || enableDiscovery || enableSearch;
            if (catalogManagementCard) {
                if (shouldShowCard) {
                    catalogManagementCard.style.display = "block";
                    if (!enableCatalogs && !enableRecs && !enableDiscovery && !enableSearch) {
                        catalogManagementCard.style.opacity = "0.4";
                        catalogManagementCard.style.pointerEvents = "none";
                        catalogManagementCard.style.filter = "grayscale(1)";
                    } else {
                        catalogManagementCard.style.opacity = "1";
                        catalogManagementCard.style.pointerEvents = "auto";
                        catalogManagementCard.style.filter = "none";
                    }
                } else {
                    catalogManagementCard.style.display = "none";
                }
            }

            if (anchorRect) {
                const delta = anchorEl.getBoundingClientRect().top - anchorRect.top;
                if (Math.abs(delta) > 0.5) {
                    window.scrollBy({ top: delta, behavior: "instant" });
                }
            }
        }

        list?.addEventListener('configure:lineup-gates', () => syncCatalogManagement(true));

        if (enableCatalogsCheckbox) {
            enableCatalogsCheckbox.addEventListener("change", () => syncCatalogManagement(false, enableCatalogsCheckbox));
        }

        if (enableDiscoveryCheckbox) {
            enableDiscoveryCheckbox.addEventListener("change", () => syncCatalogManagement(false, enableDiscoveryCheckbox));
        }


        const enableAiCheckbox = document.getElementById("enable_ai_recommendations");
        const aiOptionsContainer = document.getElementById("ai-recommendations-options");
        if (enableAiCheckbox && aiOptionsContainer) {
            enableAiCheckbox.addEventListener("change", function() {
                aiOptionsContainer.style.display = this.checked ? "block" : "none";
            });
        }

        const searchOptionsContainer = document.getElementById("search-options-container");
        const syncSearchCustomizeRow = (enabled) => {
            if (searchOptionsContainer) searchOptionsContainer.hidden = !enabled;
        };
        const enableSearchCheckbox = document.getElementById("enable_search");
        if (enableSearchCheckbox) {
            syncSearchCustomizeRow(enableSearchCheckbox.checked);
            enableSearchCheckbox.addEventListener("change", function() {
                const searchCatCb = document.getElementById("cat_anisync_search");
                if (searchCatCb) searchCatCb.checked = this.checked;
                syncSearchCustomizeRow(this.checked);
                syncCatalogManagement(false, enableSearchCheckbox);
            });
        }
        const searchCatCb = document.getElementById("cat_anisync_search");
        if (searchCatCb) {
            searchCatCb.addEventListener("change", function() {
                if (enableSearchCheckbox) enableSearchCheckbox.checked = this.checked;
                syncSearchCustomizeRow(this.checked);
                syncCatalogManagement(false, searchCatCb);
            });
        }

        // Combined watchlist toggle visibility logic


        function syncCombineWatchlistsState(isInitialLoad = false) {
            const malToken = configureInit.trackerConnections?.mal;
            const alToken = configureInit.trackerConnections?.anilist;
            const simklToken = configureInit.trackerConnections?.simkl;

            const malEnabledCheckbox = document.getElementById("mal_enabled");
            const alEnabledCheckbox = document.getElementById("anilist_enabled");
            const simklEnabledCheckbox = document.getElementById("simkl_enabled");

            const malActive = malToken && (!malEnabledCheckbox || malEnabledCheckbox.checked);
            const alActive = alToken && (!alEnabledCheckbox || alEnabledCheckbox.checked);
            const simklActive = simklToken && (!simklEnabledCheckbox || simklEnabledCheckbox.checked);

            let activeCount = 0;
            if (malActive) activeCount++;
            if (alActive) activeCount++;
            if (simklActive) activeCount++;
            if (kitsuActive && kitsuEnabledCheckbox?.checked) activeCount++;

            const warningText = document.getElementById("combine-warning-text");

            if (combineCheckbox) {
                if (activeCount >= 2) {
                    combineCheckbox.disabled = false;
                    if (warningText) warningText.classList.add("d-none");
                } else {
                    const wasCombined = combineCheckbox.checked;
                    combineCheckbox.disabled = true;
                    combineCheckbox.checked = false;
                    if (warningText) warningText.classList.remove("d-none");
                    syncCatalogManagement(isInitialLoad || !wasCombined);
                }
            }
        }

        function syncTrackerProgressSwitches() {
            const malToken = configureInit.trackerConnections?.mal;
            const alToken = configureInit.trackerConnections?.anilist;
            const simklToken = configureInit.trackerConnections?.simkl;

            const malExpired = configureInit.trackerExpired?.mal;
            const alExpired = configureInit.trackerExpired?.anilist;
            const simklExpired = configureInit.trackerExpired?.simkl;

            const malEnabledCheckbox = document.getElementById("mal_enabled");
            const alEnabledCheckbox = document.getElementById("anilist_enabled");
            const simklEnabledCheckbox = document.getElementById("simkl_enabled");

            const malSyncCheckbox = document.getElementById("mal_sync_progress");
            const alSyncCheckbox = document.getElementById("anilist_sync_progress");
            const simklSyncCheckbox = document.getElementById("simkl_sync_progress");

            const syncUnlistedCheckbox = document.getElementById("sync_unlisted");

            if (malSyncCheckbox) {
                const malDisabled = !malToken || malExpired || (malEnabledCheckbox && !malEnabledCheckbox.checked);
                malSyncCheckbox.disabled = malDisabled;
                const malWrap = document.getElementById("mal_sync_progress_wrap");
                if (malWrap) malWrap.style.opacity = malDisabled ? "0.45" : "1";
            }
            if (alSyncCheckbox) {
                const alDisabled = !alToken || alExpired || (alEnabledCheckbox && !alEnabledCheckbox.checked);
                alSyncCheckbox.disabled = alDisabled;
                const alWrap = document.getElementById("anilist_sync_progress_wrap");
                if (alWrap) alWrap.style.opacity = alDisabled ? "0.45" : "1";
            }
            if (simklSyncCheckbox) {
                const simklDisabled = !simklToken || simklExpired || (simklEnabledCheckbox && !simklEnabledCheckbox.checked);
                simklSyncCheckbox.disabled = simklDisabled;
                const simklWrap = document.getElementById("simkl_sync_progress_wrap");
                if (simklWrap) simklWrap.style.opacity = simklDisabled ? "0.45" : "1";
            }

            if (kitsuSyncCheckbox) {
                kitsuSyncCheckbox.disabled = !kitsuActive || !kitsuEnabledCheckbox?.checked;
            }

            // Sync unlisted anime only matters if at least one connected tracker has active progress sync
            let anySyncActive = kitsuActive && kitsuEnabledCheckbox?.checked && kitsuSyncCheckbox?.checked;
            if (malToken && !malExpired && (!malEnabledCheckbox || malEnabledCheckbox.checked) && (!malSyncCheckbox || malSyncCheckbox.checked)) {
                anySyncActive = true;
            }
            if (alToken && !alExpired && (!alEnabledCheckbox || alEnabledCheckbox.checked) && (!alSyncCheckbox || alSyncCheckbox.checked)) {
                anySyncActive = true;
            }
            if (simklToken && !simklExpired && (!simklEnabledCheckbox || simklEnabledCheckbox.checked) && (!simklSyncCheckbox || simklSyncCheckbox.checked)) {
                anySyncActive = true;
            }

            const playbackEvents = document.getElementById('tracking_events_enabled');
            playbackEvents.disabled = !anySyncActive;
            // Keep the saved threshold in the form when the control is unavailable.
            document.getElementById('tracking_events_threshold').readOnly = !anySyncActive;
            document.getElementById('playback-events-availability').hidden = Boolean(anySyncActive);

            if (syncUnlistedCheckbox) {
                syncUnlistedCheckbox.disabled = !anySyncActive;
                const syncUnlistedParent = syncUnlistedCheckbox.closest('.form-check');
                if (syncUnlistedParent) syncUnlistedParent.style.opacity = !anySyncActive ? "0.45" : "1";
            }
        }

        const malTrackerEnabled = document.getElementById("mal_enabled");
        const alTrackerEnabled = document.getElementById("anilist_enabled");
        const simklTrackerEnabled = document.getElementById("simkl_enabled");

        const malTrackerSync = document.getElementById("mal_sync_progress");
        const alTrackerSync = document.getElementById("anilist_sync_progress");
        const simklTrackerSync = document.getElementById("simkl_sync_progress");

        if (malTrackerEnabled) malTrackerEnabled.addEventListener("change", syncTrackerProgressSwitches);
        if (alTrackerEnabled) alTrackerEnabled.addEventListener("change", syncTrackerProgressSwitches);
        if (simklTrackerEnabled) simklTrackerEnabled.addEventListener("change", syncTrackerProgressSwitches);

        if (malTrackerSync) malTrackerSync.addEventListener("change", syncTrackerProgressSwitches);
        if (alTrackerSync) alTrackerSync.addEventListener("change", syncTrackerProgressSwitches);
        if (simklTrackerSync) simklTrackerSync.addEventListener("change", syncTrackerProgressSwitches);

        kitsuEnabledCheckbox?.addEventListener("change", () => {
            syncTrackerProgressSwitches();
            syncCombineWatchlistsState(false);
            syncCatalogManagement(true);
        });
        kitsuSyncCheckbox?.addEventListener("change", syncTrackerProgressSwitches);
        syncTrackerProgressSwitches();

        if (combineCheckbox) {
            combineCheckbox.addEventListener("change", () => syncCatalogManagement(false, combineCheckbox));

            const malEnabledCheckbox = document.getElementById("mal_enabled");
            const alEnabledCheckbox = document.getElementById("anilist_enabled");
            const simklEnabledCheckbox = document.getElementById("simkl_enabled");
            [malEnabledCheckbox, alEnabledCheckbox, simklEnabledCheckbox].forEach(control => {
                control?.addEventListener('change', () => {
                    syncCombineWatchlistsState(false);
                    syncCatalogManagement(true);
                });
            });

            syncCombineWatchlistsState(true);
            syncCatalogManagement(true); // Run on initial load
        }

        // Recommendations UI Logic
        if (enableRecsCheckbox) {
            enableRecsCheckbox.addEventListener("change", () => syncCatalogManagement(false, enableRecsCheckbox));
        }

        const keyInput = document.getElementById("gemini_api_key");
        const toggleBtn = document.getElementById("toggle-gemini-visibility");
        if (toggleBtn && keyInput) {
            toggleBtn.addEventListener("click", function () {
                if (!keyInput.classList.contains("is-revealed")) {
                    keyInput.classList.add("is-revealed");
                    toggleBtn.innerHTML = '<i class="fa-regular fa-eye-slash"></i>';
                } else {
                    keyInput.classList.remove("is-revealed");
                    toggleBtn.innerHTML = '<i class="fa-regular fa-eye"></i>';
                }
            });
        }

        const validateBtn = document.getElementById("validate-gemini-btn");
        const checkIcon = document.getElementById("gemini-check-icon");
        const geminiStatusSpan = document.getElementById("gemini-validation-status");
        if (validateBtn && checkIcon && geminiStatusSpan && keyInput) {
            validateBtn.addEventListener("click", async function () {
                const apiKey = keyInput.value.trim();
                if (!apiKey) {
                    geminiStatusSpan.textContent = "Key cannot be empty";
                    geminiStatusSpan.className = "small text-danger text-nowrap";
                    checkIcon.className = "fa-solid fa-circle-xmark text-danger";
                    return;
                }
                geminiStatusSpan.textContent = "Verifying...";
                geminiStatusSpan.className = "small text-info text-nowrap";
                checkIcon.className = "fa-solid fa-circle-notch fa-spin text-info";
                validateBtn.disabled = true;
                try {
                    const response = await fetch("/gemini/validation", {
                        method: "POST",
                        headers: {
                            "Content-Type": "application/json"
                        },
                        body: JSON.stringify({ api_key: apiKey })
                    });
                    const result = await response.json();
                    if (response.ok && result.status === "success") {
                        geminiStatusSpan.textContent = "API key verified ✓";
                        geminiStatusSpan.className = "small text-success fw-semibold text-nowrap";
                        checkIcon.className = "fa-solid fa-circle-check text-success";
                    } else {
                        geminiStatusSpan.textContent = result.message || "Invalid API key";
                        geminiStatusSpan.className = "small text-danger text-nowrap";
                        checkIcon.className = "fa-solid fa-circle-xmark text-danger";
                    }
                } catch (err) {
                    geminiStatusSpan.textContent = "Verification failed";
                    geminiStatusSpan.className = "small text-danger text-nowrap";
                    checkIcon.className = "fa-solid fa-circle-xmark text-danger";
                } finally {
                    validateBtn.disabled = false;
                }
            });
        }

        if (keyInput && checkIcon && geminiStatusSpan) {
            keyInput.addEventListener("input", function () {
                checkIcon.className = "fa-solid fa-circle-check text-secondary";
                geminiStatusSpan.textContent = "Not verified";
                geminiStatusSpan.className = "small text-secondary text-nowrap";
            });
        }

        const deepseekKeyInput = document.getElementById("deepseek_api_key");
        const toggleDeepseekBtn = document.getElementById("toggle-deepseek-visibility");
        if (toggleDeepseekBtn && deepseekKeyInput) {
            toggleDeepseekBtn.addEventListener("click", function () {
                if (!deepseekKeyInput.classList.contains("is-revealed")) {
                    deepseekKeyInput.classList.add("is-revealed");
                    toggleDeepseekBtn.innerHTML = '<i class="fa-regular fa-eye-slash"></i>';
                } else {
                    deepseekKeyInput.classList.remove("is-revealed");
                    toggleDeepseekBtn.innerHTML = '<i class="fa-regular fa-eye"></i>';
                }
            });
        }

        const validateDeepseekBtn = document.getElementById("validate-deepseek-btn");
        const deepseekCheckIcon = document.getElementById("deepseek-check-icon");
        const deepseekStatusSpan = document.getElementById("deepseek-validation-status");
        if (validateDeepseekBtn && deepseekCheckIcon && deepseekStatusSpan && deepseekKeyInput) {
            validateDeepseekBtn.addEventListener("click", async function () {
                const apiKey = deepseekKeyInput.value.trim();
                if (!apiKey) {
                    deepseekStatusSpan.textContent = "Key cannot be empty";
                    deepseekStatusSpan.className = "small text-danger text-nowrap";
                    deepseekCheckIcon.className = "fa-solid fa-circle-xmark text-danger";
                    return;
                }
                deepseekStatusSpan.textContent = "Verifying...";
                deepseekStatusSpan.className = "small text-info text-nowrap";
                deepseekCheckIcon.className = "fa-solid fa-circle-notch fa-spin text-info";
                validateDeepseekBtn.disabled = true;
                try {
                    const response = await fetch("/deepseek/validation", {
                        method: "POST",
                        headers: {
                            "Content-Type": "application/json"
                        },
                        body: JSON.stringify({ api_key: apiKey })
                    });
                    const result = await response.json();
                    if (response.ok && result.status === "success") {
                        deepseekStatusSpan.textContent = result.message || "API key verified ✓";
                        deepseekStatusSpan.className = "small text-success fw-semibold text-nowrap";
                        deepseekCheckIcon.className = "fa-solid fa-circle-check text-success";
                    } else {
                        deepseekStatusSpan.textContent = result.message || "Invalid API key";
                        deepseekStatusSpan.className = "small text-danger text-nowrap";
                        deepseekCheckIcon.className = "fa-solid fa-circle-xmark text-danger";
                    }
                } catch (err) {
                    deepseekStatusSpan.textContent = "Verification failed";
                    deepseekStatusSpan.className = "small text-danger text-nowrap";
                    deepseekCheckIcon.className = "fa-solid fa-circle-xmark text-danger";
                } finally {
                    validateDeepseekBtn.disabled = false;
                }
            });
        }

        if (deepseekKeyInput && deepseekCheckIcon && deepseekStatusSpan) {
            deepseekKeyInput.addEventListener("input", function () {
                deepseekCheckIcon.className = "fa-solid fa-circle-check text-secondary";
                deepseekStatusSpan.textContent = "Not verified";
                deepseekStatusSpan.className = "small text-secondary text-nowrap";
            });
        }

        // RPDB API Key Event Listeners
        const rpdbKeyInput = document.getElementById("rpdb_api_key");
        const toggleRpdbBtn = document.getElementById("toggle-rpdb-visibility");
        if (toggleRpdbBtn && rpdbKeyInput) {
            toggleRpdbBtn.addEventListener("click", function () {
                if (!rpdbKeyInput.classList.contains("is-revealed")) {
                    rpdbKeyInput.classList.add("is-revealed");
                    toggleRpdbBtn.innerHTML = '<i class="fa-regular fa-eye-slash"></i>';
                } else {
                    rpdbKeyInput.classList.remove("is-revealed");
                    toggleRpdbBtn.innerHTML = '<i class="fa-regular fa-eye"></i>';
                }
            });
        }

        const validateRpdbBtn = document.getElementById("validate-rpdb-btn");
        const rpdbCheckIcon = document.getElementById("rpdb-check-icon");
        const rpdbStatusSpan = document.getElementById("rpdb-validation-status");
        if (validateRpdbBtn && rpdbCheckIcon && rpdbStatusSpan && rpdbKeyInput) {
            validateRpdbBtn.addEventListener("click", async function () {
                const apiKey = rpdbKeyInput.value.trim();
                if (!apiKey) {
                    rpdbStatusSpan.textContent = "Key cannot be empty";
                    rpdbStatusSpan.className = "small text-danger";
                    rpdbCheckIcon.className = "fa-solid fa-circle-xmark text-danger";
                    return;
                }
                rpdbStatusSpan.textContent = "Verifying...";
                rpdbStatusSpan.className = "small text-info";
                rpdbCheckIcon.className = "fa-solid fa-circle-notch fa-spin text-info";
                validateRpdbBtn.disabled = true;
                try {
                    const response = await fetch("/rpdb/validation", {
                        method: "POST",
                        headers: {
                            "Content-Type": "application/json"
                        },
                        body: JSON.stringify({ api_key: apiKey })
                    });
                    const result = await response.json();
                    if (response.ok && result.status === "success") {
                        rpdbStatusSpan.textContent = result.message;
                        rpdbStatusSpan.className = "small text-success fw-semibold";
                        rpdbCheckIcon.className = "fa-solid fa-circle-check text-success";
                    } else {
                        rpdbStatusSpan.textContent = result.message || "Invalid API key";
                        rpdbStatusSpan.className = "small text-danger";
                        rpdbCheckIcon.className = "fa-solid fa-circle-xmark text-danger";
                    }
                } catch (err) {
                    rpdbStatusSpan.textContent = "Verification failed";
                    rpdbStatusSpan.className = "small text-danger";
                    rpdbCheckIcon.className = "fa-solid fa-circle-xmark text-danger";
                } finally {
                    validateRpdbBtn.disabled = false;
                }
            });
        }

        const topKeyInput = document.getElementById("top_poster_key");
        const toggleTopBtn = document.getElementById("toggle-top-visibility");
        if (topKeyInput && toggleTopBtn) {
            toggleTopBtn.addEventListener("click", function () {
                if (!topKeyInput.classList.contains("is-revealed")) {
                    topKeyInput.classList.add("is-revealed");
                    toggleTopBtn.innerHTML = '<i class="fa-regular fa-eye-slash"></i>';
                } else {
                    topKeyInput.classList.remove("is-revealed");
                    toggleTopBtn.innerHTML = '<i class="fa-regular fa-eye"></i>';
                }
            });
        }

        const validateTopBtn = document.getElementById("validate-top-btn");
        const topCheckIcon = document.getElementById("top-check-icon");
        const topStatusSpan = document.getElementById("top-validation-status");
        if (validateTopBtn && topCheckIcon && topStatusSpan && topKeyInput) {
            validateTopBtn.addEventListener("click", async function () {
                const apiKey = topKeyInput.value.trim();
                if (!apiKey) {
                    topStatusSpan.textContent = "Key cannot be empty";
                    topStatusSpan.className = "small text-danger";
                    topCheckIcon.className = "fa-solid fa-circle-xmark text-danger";
                    return;
                }
                topStatusSpan.textContent = "Verifying...";
                topStatusSpan.className = "small text-info";
                topCheckIcon.className = "fa-solid fa-circle-notch fa-spin text-info";
                validateTopBtn.disabled = true;
                try {
                    const response = await fetch("/top_poster/validation", {
                        method: "POST",
                        headers: {
                            "Content-Type": "application/json"
                        },
                        body: JSON.stringify({ api_key: apiKey })
                    });
                    const result = await response.json();
                    if (response.ok && result.status === "success") {
                        topStatusSpan.textContent = result.message;
                        topStatusSpan.className = "small text-success fw-semibold";
                        topCheckIcon.className = "fa-solid fa-circle-check text-success";
                    } else {
                        topStatusSpan.textContent = result.message || "Invalid API key";
                        topStatusSpan.className = "small text-danger";
                        topCheckIcon.className = "fa-solid fa-circle-xmark text-danger";
                    }
                } catch (err) {
                    topStatusSpan.textContent = "Verification failed";
                    topStatusSpan.className = "small text-danger";
                    topCheckIcon.className = "fa-solid fa-circle-xmark text-danger";
                } finally {
                    validateTopBtn.disabled = false;
                }
            });
        }

        const fanartKeyInput = document.getElementById("fanart_personal_key");
        const toggleFanartBtn = document.getElementById("toggle-fanart-visibility");
        if (fanartKeyInput && toggleFanartBtn) {
            toggleFanartBtn.addEventListener("click", function () {
                if (!fanartKeyInput.classList.contains("is-revealed")) {
                    fanartKeyInput.classList.add("is-revealed");
                    toggleFanartBtn.innerHTML = '<i class="fa-regular fa-eye-slash"></i>';
                } else {
                    fanartKeyInput.classList.remove("is-revealed");
                    toggleFanartBtn.innerHTML = '<i class="fa-regular fa-eye"></i>';
                }
            });
        }

        const validateFanartBtn = document.getElementById("validate-fanart-btn");
        const fanartCheckIcon = document.getElementById("fanart-check-icon");
        const fanartStatusSpan = document.getElementById("fanart-validation-status");
        if (validateFanartBtn && fanartCheckIcon && fanartStatusSpan && fanartKeyInput) {
            validateFanartBtn.addEventListener("click", async function () {
                const apiKey = fanartKeyInput.value.trim();
                if (!apiKey) {
                    fanartStatusSpan.textContent = "Key cannot be empty";
                    fanartStatusSpan.className = "small text-danger";
                    fanartCheckIcon.className = "fa-solid fa-circle-xmark text-danger";
                    return;
                }
                fanartStatusSpan.textContent = "Verifying...";
                fanartStatusSpan.className = "small text-info";
                fanartCheckIcon.className = "fa-solid fa-circle-notch fa-spin text-info";
                validateFanartBtn.disabled = true;
                try {
                    const response = await fetch("/fanart/validation", {
                        method: "POST",
                        headers: {
                            "Content-Type": "application/json"
                        },
                        body: JSON.stringify({ api_key: apiKey })
                    });
                    const result = await response.json();
                    if (response.ok && result.status === "success") {
                        fanartStatusSpan.textContent = result.message;
                        fanartStatusSpan.className = "small text-success fw-semibold";
                        fanartCheckIcon.className = "fa-solid fa-circle-check text-success";
                    } else {
                        fanartStatusSpan.textContent = result.message || "Invalid API key";
                        fanartStatusSpan.className = "small text-danger";
                        fanartCheckIcon.className = "fa-solid fa-circle-xmark text-danger";
                    }
                } catch (err) {
                    fanartStatusSpan.textContent = "Verification failed";
                    fanartStatusSpan.className = "small text-danger";
                    fanartCheckIcon.className = "fa-solid fa-circle-xmark text-danger";
                } finally {
                    validateFanartBtn.disabled = false;
                }
            });

            fanartKeyInput.addEventListener("input", function () {
                fanartCheckIcon.className = "fa-solid fa-circle-check text-secondary";
                fanartStatusSpan.textContent = "Not verified";
                fanartStatusSpan.className = "small text-secondary";
            });
        }

        if (rpdbKeyInput && rpdbCheckIcon && rpdbStatusSpan) {
            rpdbKeyInput.addEventListener("input", function () {
                rpdbCheckIcon.className = "fa-solid fa-circle-check text-secondary";
                rpdbStatusSpan.textContent = "Not verified";
                rpdbStatusSpan.className = "small text-secondary";
            });
        }

        syncCatalogManagement(true);
        document.dispatchEvent(new Event('configure:ready'));

    });
