    document.addEventListener("DOMContentLoaded", function () {
        // Handle AJAX form submission for Preferences
        const prefsForm = document.getElementById("prefs-form");
        if (prefsForm) {
            let savedPayload;
            let statusMessage = '';
            let saving = false;
            let unloadWarning = false;
            const saveButtons = [...document.querySelectorAll('[data-preferences-save]')];
            const statuses = [...document.querySelectorAll('[data-save-status]')];

            function beforeUnload(event) {
                event.preventDefault();
                event.returnValue = true;
            }

            function refresh() {
                if (savedPayload === undefined) return;
                const dirty = snapshot(preferencesPayload(prefsForm)) !== savedPayload;
                prefsForm.dataset.dirty = String(dirty);
                if (dirty !== unloadWarning) {
                    unloadWarning = dirty;
                    if (dirty) window.addEventListener('beforeunload', beforeUnload);
                    else window.removeEventListener('beforeunload', beforeUnload);
                }
                saveButtons.forEach(button => {
                    button.disabled = saving;
                    button.dataset.dirty = String(dirty);
                });
                statuses.forEach(status => {
                    status.dataset.dirty = String(dirty);
                    status.textContent = saving || statusMessage === 'Save failed'
                        ? statusMessage : dirty ? 'Unsaved changes' : statusMessage;
                });
            }

            function reportSaveFailure(message, signInUrl) {
                statusMessage = 'Save failed';
                return document.dispatchEvent(new CustomEvent('configure:save-failed', {
                    cancelable: true, detail: {message, signInUrl},
                }));
            }

            document.addEventListener('configure:ready', () => {
                savedPayload = snapshot(preferencesPayload(prefsForm));
                refresh();
            }, {once: true});
            saveButtons.forEach(button => button.addEventListener('click', () => prefsForm.requestSubmit()));
            document.addEventListener('configure:discard-for-setup', () => {
                window.removeEventListener('beforeunload', beforeUnload);
                unloadWarning = false;
            });
            for (const type of ['input', 'change', 'click', 'dragend', 'configure:changed']) {
                document.addEventListener(type, refresh);
            }

            prefsForm.addEventListener("submit", async function (e) {
                e.preventDefault();
                if (saving) return;
                const formData = preferencesPayload(prefsForm);
                saving = true;
                prefsForm.dataset.saving = 'true';
                statusMessage = 'Saving…';
                refresh();

                showToast("Saving preferences...", "info");
                try {
                    const response = await fetch(prefsForm.action, {
                        method: 'POST',
                        body: formData,
                        headers: {
                            'Accept': 'application/json'
                        }
                    });
                    const result = await response.json();
                    if (result.sign_in_url) {
                        if (reportSaveFailure(result.message, result.sign_in_url)) {
                            window.location.assign(result.sign_in_url);
                        }
                        return;
                    }
                    if (result.status === 'success' || result.status === 'warning') {
                        const savedForm = window.applySavedCustomCatalogs?.(result, formData) || formData;
                        savedPayload = snapshot(savedForm);
                        statusMessage = result.status === 'warning' ? 'Saved with warnings' : 'Changes saved';
                        // Dismiss existing "Saving preferences..." toast cleanly so toasts don't stack
                        document.querySelectorAll('.custom-toast').forEach(t => t.remove());

                        // Live update manifest URLs on the spot
                        if (result.manifest_url) {
                            const manifestInput = document.getElementById("manifest_url");
                            if (manifestInput) manifestInput.value = result.manifest_url;
                        }
                        if (result.manifest_magnet) {
                            const directInstallBtn = document.getElementById("direct_install_btn");
                            if (directInstallBtn) directInstallBtn.href = result.manifest_magnet;
                        }

                        if (result.manifest_token) {
                            window.currentUserId = result.manifest_token;
                            prefsForm.elements.manifest_token.value = result.manifest_token;
                        }

                        document.dispatchEvent(new CustomEvent('configure:saved', {detail: savedForm}));
                        if (result.migrated) {
                            showToast(result.message, "info", 7000);
                            if (!document.querySelector('[data-setup-open]')) {
                                if (typeof switchTab === 'function') switchTab('install');
                                document.querySelector('.manifest-wrap')?.scrollIntoView({ behavior: 'smooth', block: 'center' });
                            }
                        } else if (result.status === 'success') {
                            showToast(result.message || "Preferences saved successfully!", "success");
                        } else {
                            showToast(result.message || "Saved with validation warnings", "warning");
                        }

                        try {
                            // Update RPDB status dynamically
                            const rpdbKeyEl = document.getElementById("rpdb_api_key");
                            const rpdbKeyVal = rpdbKeyEl ? rpdbKeyEl.value.trim() : "";
                            const rpdbCheckIcon = document.getElementById("rpdb-check-icon");
                            const rpdbStatusSpan = document.getElementById("rpdb-validation-status");
                            if (rpdbCheckIcon && rpdbStatusSpan) {
                                if (rpdbKeyVal) {
                                    if (result.rpdb_valid) {
                                        rpdbCheckIcon.className = "fa-solid fa-circle-check text-success";
                                        rpdbStatusSpan.className = "small text-success fw-medium";
                                        rpdbStatusSpan.textContent = "API key verified ✓";
                                    } else {
                                        rpdbCheckIcon.className = "fa-solid fa-circle-xmark text-danger";
                                        rpdbStatusSpan.className = "small text-danger";
                                        rpdbStatusSpan.textContent = "Invalid or Expired API Key";
                                    }
                                } else {
                                    rpdbCheckIcon.className = "fa-solid fa-circle-check text-secondary";
                                    rpdbStatusSpan.className = "small text-secondary";
                                    rpdbStatusSpan.textContent = "Not verified";
                                }
                            }

                            // Update TOP Posters status dynamically
                            const topKeyEl = document.getElementById("top_poster_key");
                            const topKeyVal = topKeyEl ? topKeyEl.value.trim() : "";
                            const topCheckIcon = document.getElementById("top-check-icon");
                            const topStatusSpan = document.getElementById("top-validation-status");
                            if (topCheckIcon && topStatusSpan) {
                                if (topKeyVal) {
                                    if (result.top_valid) {
                                        topCheckIcon.className = "fa-solid fa-circle-check text-success";
                                        topStatusSpan.className = "small text-success fw-medium";
                                        topStatusSpan.textContent = "API key verified ✓";
                                    } else {
                                        topCheckIcon.className = "fa-solid fa-circle-xmark text-danger";
                                        topStatusSpan.className = "small text-danger";
                                        topStatusSpan.textContent = "Invalid or Expired API Key";
                                    }
                                } else {
                                    topCheckIcon.className = "fa-solid fa-circle-check text-secondary";
                                    topStatusSpan.className = "small text-secondary";
                                    topStatusSpan.textContent = "Not verified";
                                }
                            }

                            // Update Gemini status dynamically
                            const geminiKeyEl = document.getElementById("gemini_api_key");
                            const geminiKeyVal = geminiKeyEl ? geminiKeyEl.value.trim() : "";
                            const geminiCheckIcon = document.getElementById("gemini-check-icon");
                            const geminiStatusSpan = document.getElementById("gemini-validation-status");
                            if (geminiCheckIcon && geminiStatusSpan) {
                                if (geminiKeyVal) {
                                    if (result.gemini_valid) {
                                        geminiCheckIcon.className = "fa-solid fa-circle-check text-success";
                                        geminiStatusSpan.className = "small text-success fw-medium text-nowrap";
                                        geminiStatusSpan.textContent = "API key verified ✓";
                                    } else {
                                        geminiCheckIcon.className = "fa-solid fa-circle-xmark text-danger";
                                        geminiStatusSpan.className = "small text-danger text-nowrap";
                                        geminiStatusSpan.textContent = "Invalid Gemini API key";
                                    }
                                } else {
                                    geminiCheckIcon.className = "fa-solid fa-circle-check text-secondary";
                                    geminiStatusSpan.className = "small text-secondary text-nowrap";
                                    geminiStatusSpan.textContent = "Not verified";
                                }
                            }

                            function updateKeyBadge(keyId, provider, result, invalidMessage) {
                                const key = document.getElementById(keyId)?.value.trim();
                                const icon = document.getElementById(provider + "-check-icon");
                                const badge = document.getElementById(provider + "-validation-status");
                                if (!icon || !badge) return;
                                if (!key || result == null) {
                                    icon.className = "fa-solid fa-circle-check text-secondary";
                                    badge.className = "small text-secondary";
                                    badge.textContent = "Not verified";
                                } else if (result) {
                                    icon.className = "fa-solid fa-circle-check text-success";
                                    badge.className = "small text-success fw-medium";
                                    badge.textContent = "API key verified ✓";
                                } else {
                                    icon.className = "fa-solid fa-circle-xmark text-danger";
                                    badge.className = "small text-danger";
                                    badge.textContent = invalidMessage;
                                }
                            }
                            updateKeyBadge("deepseek_api_key", "deepseek", result.deepseek_valid, "Invalid DeepSeek API key");
                            updateKeyBadge("fanart_personal_key", "fanart", result.fanart_valid, "Invalid Fanart.tv API key");
                        } catch (statusUpdateErr) {
                            console.warn("Could not update key validation badges post-save:", statusUpdateErr);
                        }
                        document.dispatchEvent(new CustomEvent('configure:save-complete', {detail: result}));
                    } else {
                        const message = result.message || "Failed to save preferences";
                        reportSaveFailure(message);
                        showToast(message, "error");
                    }
                } catch (err) {
                    console.error(err);
                    reportSaveFailure("Failed to save preferences");
                    showToast("Failed to save preferences", "error");
                } finally {
                    saving = false;
                    delete prefsForm.dataset.saving;
                    refresh();
                }
            });
        }

    });

    function updateFormValues() {
        const trackingEvents = document.getElementById('tracking_events_enabled');
        const trackingEventsVal = document.getElementById('tracking_events_enabled_val');
        if (trackingEvents && trackingEventsVal) trackingEventsVal.value = trackingEvents.checked ? 'true' : 'false';

        const syncUnlisted = document.getElementById('sync_unlisted');
        const syncUnlistedVal = document.getElementById('sync_unlisted_val');
        if (syncUnlisted && syncUnlistedVal) syncUnlistedVal.value = syncUnlisted.checked ? 'true' : 'false';

        const rewatchCompleted = document.getElementById('rewatch_completed');
        const rewatchCompletedVal = document.getElementById('rewatch_completed_val');
        if (rewatchCompleted && rewatchCompletedVal) rewatchCompletedVal.value = rewatchCompleted.checked ? 'true' : 'false';

        const enableNewEpBadge = document.getElementById('enable_new_episodes_badge');
        const enableNewEpBadgeVal = document.getElementById('enable_new_episodes_badge_val');
        if (enableNewEpBadge && enableNewEpBadgeVal) enableNewEpBadgeVal.value = enableNewEpBadge.checked ? 'true' : 'false';

        const sortByNew = document.getElementById('sort_by_new_episodes');
        const sortByNewVal = document.getElementById('sort_by_new_episodes_val');
        if (sortByNew && sortByNewVal) sortByNewVal.value = sortByNew.checked ? 'true' : 'false';

        const enableCatalogs = document.getElementById('enable_catalogs');
        const enableCatalogsVal = document.getElementById('enable_catalogs_val');
        if (enableCatalogs && enableCatalogsVal) enableCatalogsVal.value = enableCatalogs.checked ? 'true' : 'false';

        const enableSearch = document.getElementById('enable_search');
        const enableSearchVal = document.getElementById('enable_search_val');
        if (enableSearch && enableSearchVal) enableSearchVal.value = enableSearch.checked ? 'true' : 'false';

        const showFiller = document.getElementById('show_filler_tags');
        const showFillerVal = document.getElementById('show_filler_tags_val');
        const showRecap = document.getElementById('show_recap_tags');
        const showRecapVal = document.getElementById('show_recap_tags_val');
        if (showRecap && showRecapVal) showRecapVal.value = showRecap.checked ? 'true' : 'false';
        for (const field of ['skip_filler_episodes', 'skip_mixed_episodes', 'skip_recap_episodes']) {
            const input = document.getElementById(field);
            const value = document.getElementById(field + '_val');
            if (input && value) value.value = input.checked ? 'true' : 'false';
        }
        if (showFiller && showFillerVal) showFillerVal.value = showFiller.checked ? 'true' : 'false';

        for (const field of [
            'hide_unreleased_series_catalogs', 'hide_unreleased_series_search',
            'hide_unreleased_movies_catalogs', 'hide_unreleased_movies_search',
        ]) {
            const input = document.getElementById(field);
            const value = document.getElementById(field + '_val');
            if (input && value) value.value = input.checked ? 'true' : 'false';
        }

        const hideNsfw = document.getElementById('hide_nsfw');
        const hideNsfwVal = document.getElementById('hide_nsfw_val');
        if (hideNsfw && hideNsfwVal) hideNsfwVal.value = hideNsfw.checked ? 'true' : 'false';

        const catalogOnly = document.getElementById('catalog_only');
        const catalogOnlyVal = document.getElementById('catalog_only_val');
        if (catalogOnly && catalogOnlyVal) catalogOnlyVal.value = catalogOnly.checked ? 'true' : 'false';

        const showWatched = document.getElementById('show_watched_tags');
        const showWatchedVal = document.getElementById('show_watched_tags_val');
        if (showWatched && showWatchedVal) showWatchedVal.value = showWatched.checked ? 'true' : 'false';

        const showTracking = document.getElementById('show_tracking_in_synopsis');
        const showTrackingVal = document.getElementById('show_tracking_in_synopsis_val');
        if (showTracking && showTrackingVal) showTrackingVal.value = showTracking.checked ? 'true' : 'false';

        const showAiring = document.getElementById('show_airing_in_synopsis');
        const showAiringVal = document.getElementById('show_airing_in_synopsis_val');
        if (showAiring && showAiringVal) showAiringVal.value = showAiring.checked ? 'true' : 'false';

        const malEnabledCheckbox = document.getElementById('mal_enabled');
        const malEnabledVal = document.getElementById('mal_enabled_val');
        if (malEnabledCheckbox && malEnabledVal) malEnabledVal.value = malEnabledCheckbox.checked ? 'true' : 'false';

        const malSyncCheckbox = document.getElementById('mal_sync_progress');
        const malSyncVal = document.getElementById('mal_sync_progress_val');
        if (malSyncCheckbox && malSyncVal) malSyncVal.value = malSyncCheckbox.checked ? 'true' : 'false';

        const anilistEnabledCheckbox = document.getElementById('anilist_enabled');
        const anilistEnabledVal = document.getElementById('anilist_enabled_val');
        if (anilistEnabledCheckbox && anilistEnabledVal) anilistEnabledVal.value = anilistEnabledCheckbox.checked ? 'true' : 'false';

        const anilistSyncCheckbox = document.getElementById('anilist_sync_progress');
        const anilistSyncVal = document.getElementById('anilist_sync_progress_val');
        if (anilistSyncCheckbox && anilistSyncVal) anilistSyncVal.value = anilistSyncCheckbox.checked ? 'true' : 'false';

        const combineWatchlistsCheckbox = document.getElementById('combine_watchlists');
        const combineWatchlistsVal = document.getElementById('combine_watchlists_val');
        if (combineWatchlistsCheckbox && combineWatchlistsVal) combineWatchlistsVal.value = combineWatchlistsCheckbox.checked ? 'true' : 'false';

        const simklEnabledCheckbox = document.getElementById('simkl_enabled');
        const simklEnabledVal = document.getElementById('simkl_enabled_val');
        if (simklEnabledCheckbox && simklEnabledVal) simklEnabledVal.value = simklEnabledCheckbox.checked ? 'true' : 'false';

        const simklSyncCheckbox = document.getElementById('simkl_sync_progress');
        const simklSyncVal = document.getElementById('simkl_sync_progress_val');
        if (simklSyncCheckbox && simklSyncVal) simklSyncVal.value = simklSyncCheckbox.checked ? 'true' : 'false';

        for (const id of ['kitsu_enabled', 'kitsu_sync_progress']) {
            const checkbox = document.getElementById(id);
            const field = document.getElementById(id + '_val');
            if (checkbox && field) field.value = checkbox.checked ? 'true' : 'false';
        }

        const enableRecsCheckbox = document.getElementById("enable_recommendations");
        const enableRecsVal = document.getElementById('enable_recommendations_val');
        if (enableRecsCheckbox && enableRecsVal) enableRecsVal.value = enableRecsCheckbox.checked ? 'true' : 'false';

        const filterWatchedCheckbox = document.getElementById("recommendations_filter_watched");
        const filterWatchedVal = document.getElementById('recommendations_filter_watched_val');
        if (filterWatchedCheckbox && filterWatchedVal) filterWatchedVal.value = filterWatchedCheckbox.checked ? 'true' : 'false';

        const enableAiCheckbox = document.getElementById("enable_ai_recommendations");
        const enableAiVal = document.getElementById('enable_ai_recommendations_val');
        if (enableAiCheckbox && enableAiVal) enableAiVal.value = enableAiCheckbox.checked ? 'true' : 'false';

        const enableDiscoveryCheckbox = document.getElementById("enable_discovery_catalogs");
        const enableDiscoveryVal = document.getElementById('enable_discovery_catalogs_val');
        if (enableDiscoveryCheckbox && enableDiscoveryVal) enableDiscoveryVal.value = enableDiscoveryCheckbox.checked ? 'true' : 'false';

        // Ensure sorted list is accurate
        const list = document.getElementById("drag-drop-catalog-list");
        const sortedInput = document.getElementById("sorted_catalogs");
        if (list && sortedInput) {
            const items = [...list.querySelectorAll(".catalog-order-item")];
            const ids = items.map(item => item.getAttribute("data-id"));
            sortedInput.value = ids.join(",");
        }

        // Sync catalog configs JSON payload
        const catalogConfigsVal = document.getElementById('catalog_configs_val');
        const configsToSave = (typeof window !== 'undefined' && window.catalogConfigs) || (typeof catalogConfigs !== 'undefined' ? catalogConfigs : null);
        if (catalogConfigsVal && configsToSave) {
            catalogConfigsVal.value = JSON.stringify(configsToSave);
        }
    }


// Preserve the legacy wire order while sections are laid out independently.
const preferenceFieldOrder = new Map([
    'tracking_events_threshold',
    'hide_unreleased_series_catalogs', 'hide_unreleased_series_search',
    'hide_unreleased_movies_catalogs', 'hide_unreleased_movies_search', 'content_region',
    'spoiler_protection',
    'excluded_genres__present', 'excluded_genres', 'excluded_tags__present', 'excluded_tags',
    'excluded_keywords__present', 'excluded_keywords',
    'badge_style', 'poster_provider', 'rpdb_api_key', 'top_poster_key', 'custom_poster_pattern',
    'custom_background_pattern', 'custom_landscape_pattern', 'custom_logo_pattern', 'custom_thumbnail_pattern',
    'rec_item_slots', 'rec_theme_rows', 'rec_excluded_movie_genres__present', 'rec_excluded_movie_genres',
    'rec_excluded_series_genres__present', 'rec_excluded_series_genres',
    'ai_provider', 'gemini_api_key', 'deepseek_api_key',
    'sorted_catalogs', 'cat_', 'metadata_provider', 'meta_synopsis_provider', 'meta_episodes_provider',
    'meta_poster_provider', 'meta_backdrop_provider', 'fanart_personal_key', 'meta_airing_provider', 'cast_source',
    'title_language', 'metadata_language',
].map((name, index) => [name, index]));

function fieldOrder(name) {
    return preferenceFieldOrder.get(name.startsWith('cat_') ? 'cat_' : name) ?? -1;
}

function preferencesPayload(form) {
    updateFormValues();
    const entries = [...new FormData(form)].sort(([left], [right]) => fieldOrder(left) - fieldOrder(right));
    const payload = new FormData();
    for (const [name, value] of entries) payload.append(name, value);
    return payload;
}

function snapshot(payload) {
    return JSON.stringify([...payload].filter(([name]) =>
        !['user_id', 'manifest_token', 'kitsu_prefs_link_id'].includes(name)));
}
