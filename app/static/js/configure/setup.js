document.addEventListener('DOMContentLoaded', () => {
    const SETUP_DRAFT_VERSION = 2;
    const view = document.getElementById('configure-setup');
    if (!view) return;

    const starter = JSON.parse(document.getElementById('starter-lineups').textContent);
    const {syncTrackers} = starter;
    const form = document.getElementById('prefs-form');
    const userId = form.elements.user_id.value;
    const editor = document.getElementById('drag-drop-catalog-list');
    const choices = document.getElementById('setup-choices');
    const preview = document.getElementById('setup-preview');
    const stepText = document.getElementById('setup-step-text');
    const groups = document.getElementById('setup-preview-rows');
    const summary = document.getElementById('setup-summary');
    const metadata = document.getElementById('setup-metadata-language');
    const back = document.getElementById('setup-back');
    const next = document.getElementById('setup-next');
    const apply = document.getElementById('setup-apply');
    const skip = document.getElementById('setup-skip');
    const feedback = document.getElementById('setup-feedback');
    const signIn = document.getElementById('setup-sign-in');
    const rerun = document.getElementById('run-setup-again');
    const unsaved = document.getElementById('setup-unsaved');
    const syncInputs = syncTrackers.map(tracker => ({
        tracker,
        setting: document.getElementById(tracker + '_sync_progress'),
        choice: view.querySelector('[data-setup-sync="' + tracker + '"]'),
    })).filter(({setting, choice}) => setting && !setting.disabled && choice);
    let currentRows;
    let currentChoices;
    let firstRun;
    let presetOptions = starter;
    let disabledRows;
    let undoSave;
    let setupAfterSave = false;

    function radio(name) {
        return view.querySelector('input[name="' + name + '"]:checked')?.value;
    }

    function restoreRadio(name, value) {
        const option = [...view.querySelectorAll('input[name="' + name + '"]')]
            .find(input => input.value === value && !input.closest('label').hidden);
        if (option) option.checked = true;
    }

    function setupLocation() {
        return /^#setup(-start)?(-review)?$/.exec(window.location.hash);
    }

    function rememberSetup(push = false) {
        if (view.hidden) return;
        const draft = {
            v: SETUP_DRAFT_VERSION,
            userId,
            review: view.dataset.step === 'preview',
            lineup: radio('setup-lineup'),
            title: radio('setup-title-language'),
            metadata: metadata.value,
            destination: radio('setup-destination'),
            sync: Object.fromEntries(syncInputs.map(({tracker, choice}) => [tracker, choice.checked])),
            disabledRows: [...disabledRows],
            currentChoices: [...currentChoices],
            // The initial server render can offer starter theme rows that are not yet saved.
            starter: firstRun ? presetOptions : null,
        };
        window.history[push ? 'pushState' : 'replaceState']({...window.history.state, anisyncSetup: draft}, '', '#setup');
    }

    function lineup() {
        const id = radio('setup-lineup');
        if (id === 'current') return {id, label: 'Current lineup', rows: currentRows};
        const preset = presetOptions.lineups.find(item => item.id === id);
        return {...preset, rows: [...preset.rows, ...currentRows.filter(row => row.imported && row.checkbox.checked)]};
    }

    function rowCheckboxes(row) {
        return row.checkboxes || [row.checkbox];
    }

    function rowEnabled(row, current) {
        if (current) {
            return currentChoices.get(row.id) ?? rowCheckboxes(row).some(cb => cb.checked);
        }
        return !disabledRows.has(row.id);
    }

    function selection() {
        const {id, rows} = lineup();
        return rows.filter(row => rowEnabled(row, id === 'current'));
    }

    function applyCurrentLineup() {
        const previous = new Map();
        for (const row of currentRows) {
            if (!currentChoices.has(row.id)) continue;
            const target = currentChoices.get(row.id);
            for (const checkbox of rowCheckboxes(row)) {
                if (checkbox.checked === target) continue;
                previous.set(checkbox, checkbox.checked);
                checkbox.checked = target;
            }
        }
        if (previous.size) document.dispatchEvent(new Event('configure:changed'));
        return () => {
            previous.forEach((checked, checkbox) => { checkbox.checked = checked; });
            if (previous.size) document.dispatchEvent(new Event('configure:changed'));
        };
    }

    function catalogCount(count) {
        return count + (count === 1 ? ' catalog' : ' catalogs');
    }

    function updateTitleExample() {
        const examples = {
            english: ['Attack on Titan', 'en'],
            romaji: ['Shingeki no Kyojin', 'ja-Latn'],
            japanese: ['進撃の巨人', 'ja'],
        };
        const [title, language] = examples[radio('setup-title-language')] || examples.english;
        const example = document.getElementById('setup-title-example');
        if (!example) return;
        example.lang = language;
        example.textContent = title;
    }

    function updateSaveButton() {
        const dest = view.querySelector('input[name="setup-destination"]:checked');
        apply.textContent = dest?.dataset.cta || 'Save setup';
    }

    function updateRecap() {
        const container = document.getElementById('setup-recap-pills');
        if (!container) return;
        const titleLabels = {english: 'English', romaji: 'Romaji', japanese: 'Japanese'};
        const selectedTitle = titleLabels[radio('setup-title-language')] || 'English';
        const selectedMeta = metadata.selectedOptions[0]?.textContent?.trim() || 'English';
        const items = [
            ['Lineup', lineup().label],
            ['Titles', selectedTitle],
            ['Synopses', selectedMeta],
        ];
        container.replaceChildren(...items.map(([k, v]) => {
            const cell = document.createElement('div');
            cell.className = 'as-setup-recap-item';
            const keyEl = document.createElement('span');
            keyEl.className = 'as-setup-recap-key';
            keyEl.textContent = k;
            const valEl = document.createElement('strong');
            valEl.className = 'as-setup-recap-val';
            valEl.textContent = v;
            cell.append(keyEl, valEl);
            return cell;
        }));
    }

    function updateSummary() {
        const count = catalogCount(selection().length);
        summary.textContent = lineup().label + ' · ' + count;
        document.getElementById('setup-preview-total').textContent = lineup().id === 'current'
            ? count + '. Turn catalogs on or off. Your catalog order stays the same.'
            : count + '. Switch off any catalogs you don’t want.';
        updateSaveButton();
        updateRecap();
    }

    function setFeedback(message, signInUrl) {
        feedback.textContent = message || '';
        feedback.hidden = !message;
        signIn.hidden = !signInUrl;
        if (signInUrl) signIn.href = signInUrl;
    }

    function setBusy(busy) {
        view.querySelectorAll('button, input, select').forEach(control => { control.disabled = busy; });
        view.setAttribute('aria-busy', String(busy));
    }

    function restartFromSavedSettings() {
        window.history.replaceState(null, '', '#setup');
        window.location.reload();
    }

    function showPreview() {
        const sections = new Map();
        groups.replaceChildren();
        const {id, rows} = lineup();
        for (const row of rows) {
            if (!sections.has(row.group)) {
                const section = document.createElement('section');
                section.className = 'as-card';
                const heading = document.createElement('h3');
                heading.className = 'as-setup-group-head';
                heading.textContent = row.group;
                section.append(heading);
                groups.append(section);
                sections.set(row.group, section);
            }
            const label = document.createElement('label');
            label.className = 'as-setup-preview-row form-switch';
            const title = document.createElement('span');
            title.textContent = row.label;
            const toggle = document.createElement('input');
            toggle.type = 'checkbox';
            toggle.className = 'form-check-input as-switch';
            toggle.setAttribute('role', 'switch');
            toggle.checked = rowEnabled(row, id === 'current');
            toggle.addEventListener('change', () => {
                if (id === 'current') currentChoices.set(row.id, toggle.checked);
                else if (toggle.checked) disabledRows.delete(row.id);
                else disabledRows.add(row.id);
                updateSummary();
            });
            label.append(title, toggle);
            sections.get(row.group).append(label);
        }
        setStep(true);
    }

    function setStep(showPreview, push = false) {
        view.dataset.step = showPreview ? 'preview' : 'choices';
        stepText.textContent = showPreview ? 'Step 2 of 2 · Review catalogs' : 'Step 1 of 2 · Starting point';
        choices.hidden = showPreview;
        preview.hidden = !showPreview;
        back.hidden = apply.hidden = !showPreview;
        next.hidden = showPreview;
        setFeedback();
        const title = document.getElementById('setup-title');
        const previewTitle = document.getElementById('setup-preview-title');
        title.hidden = showPreview;
        previewTitle.hidden = !showPreview;
        const heading = showPreview ? previewTitle : title;
        view.setAttribute('aria-labelledby', heading.id);
        heading.focus({preventScroll: true});
        window.scrollTo(0, 0);
        updateSummary();
        rememberSetup(push);
    }

    function start(initial, draft, showReview = false, push = false) {
        firstRun = initial;
        presetOptions = initial && draft?.starter ? draft.starter : starter;
        const groupsBySource = {search: 'Search', rec: 'Recommendations', discovery: 'Discover', custom: 'Imported catalogs'};
        currentRows = [];
        const groupedCurrent = new Map();
        for (const row of editor.querySelectorAll('.catalog-order-item:not(.d-none)')) {
            const {id, source} = row.dataset;
            const checkbox = row.querySelector('.catalog-checkbox');
            const group = groupsBySource[source] || 'Your lists';
            const groupKey = id.startsWith('anisync_item_') ? 'group:slots'
                : id.startsWith('anisync_theme_') ? 'group:themes' : null;
            if (groupKey) {
                let entry = groupedCurrent.get(groupKey);
                if (!entry) {
                    entry = {
                        id: groupKey,
                        checkboxes: [],
                        label: groupKey === 'group:slots' ? 'Because You Watched' : 'Theme Picked for You',
                        group,
                        imported: false,
                    };
                    groupedCurrent.set(groupKey, entry);
                    currentRows.push(entry);
                }
                entry.checkboxes.push(checkbox);
            } else {
                currentRows.push({
                    id,
                    checkbox,
                    label: row.querySelector('.catalog-item-title').textContent.trim(),
                    group,
                    imported: source === 'custom',
                });
            }
        }
        disabledRows = new Set();
        currentChoices = new Map(draft?.currentChoices);
        document.getElementById('setup-title').textContent = initial ? 'Let’s set up AniSync' : 'Set up your lineup';
        document.getElementById('setup-intro').textContent = initial
            ? 'Choose the anime rows you want to see in your app.'
            : 'Keep your current catalogs or review what a preset would change.';
        document.getElementById('setup-keep-lineup').hidden = initial;
        const keepCount = document.getElementById('setup-keep-count');
        if (keepCount) {
            const activeCount = currentRows.filter(row => rowCheckboxes(row).some(cb => cb.checked)).length;
            keepCount.textContent = catalogCount(activeCount) + ' · unchanged';
        }
        view.querySelector('input[name="setup-destination"][value="default"]').checked = true;
        metadata.value = form.elements.metadata_language.value;
        view.querySelectorAll('input[name="setup-lineup"]').forEach(input => {
            input.checked = input.value === (initial ? 'balanced' : 'current');
        });
        for (const preset of presetOptions.lineups) {
            const card = view.querySelector('input[name="setup-lineup"][value="' + preset.id + '"]').closest('label');
            const discoverOnly = preset.catalogs - preset.home - 1;
            card.querySelector('.as-setup-counts').textContent =
                preset.home + (preset.home === 1 ? ' home row' : ' home rows') + ' · Search' +
                (discoverOnly ? ' · ' + discoverOnly + ' Discover only' : '');
            card.querySelector('.as-row-help').textContent = preset.rows.slice(0, 3).map(row => row.label).join(', ');
        }
        view.querySelectorAll('input[name="setup-title-language"]').forEach(input => {
            input.checked = input.value === form.elements.title_language.value;
        });
        syncInputs.forEach(({setting, choice}) => { choice.checked = setting.checked; });
        view.hidden = false;
        view.parentElement.dataset.setupOpen = '';
        if (draft) {
            restoreRadio('setup-lineup', draft.lineup);
            restoreRadio('setup-title-language', draft.title);
            restoreRadio('setup-destination', draft.destination);
            if ([...metadata.options].some(option => option.value === draft.metadata)) metadata.value = draft.metadata;
            syncInputs.forEach(({tracker, choice}) => {
                if (typeof draft.sync[tracker] === 'boolean') choice.checked = draft.sync[tracker];
            });
            disabledRows = new Set(draft.disabledRows);
        }
        updateTitleExample();
        if (showReview) showPreview();
        else setStep(false, push);
    }

    function hideSetup() {
        delete view.parentElement.dataset.setupOpen;
        view.hidden = true;
    }

    function close(section) {
        hideSetup();
        window.history.replaceState(null, '', '#' + section);
        switchTab(section, {historyEntry: false, focus: true});
    }

    function applyPreferences() {
        const previous = [];
        function set(control, property, value) {
            if (!control || control.disabled || control[property] === value) return;
            previous.push([control, property, control[property]]);
            control[property] = value;
            control.dispatchEvent(new Event('change', {bubbles: true}));
        }

        set(form.elements.metadata_language, 'value', metadata.value);
        const chosenLineup = lineup();
        const themeOffered = chosenLineup.rows.some(
            r => r.id === 'group:themes' || r.id === 'anisync_theme' || r.id.startsWith('anisync_theme_')
        );
        const themeOn = selection().some(
            r => r.id === 'group:themes' || r.id === 'anisync_theme' || r.id.startsWith('anisync_theme_')
        );
        if (firstRun) {
            set(form.elements.rec_theme_rows, 'value', String(themeOn ? (presetOptions.themeRows || 2) : 0));
        } else if (themeOffered && !themeOn) {
            set(form.elements.rec_theme_rows, 'value', '0');
        }
        const title = radio('setup-title-language');
        if (title) set(form.elements.title_language, 'value', title);
        for (const {tracker, setting, choice} of syncInputs) {
            if (tracker === 'kitsu' && !form.elements.kitsu_prefs_link_id?.value) continue;
            set(setting, 'checked', choice.checked);
        }
        return () => {
            previous.forEach(([control, property, value]) => { control[property] = value; });
            previous.forEach(([control]) => control.dispatchEvent(new Event('change', {bubbles: true})));
        };
    }

    view.querySelectorAll('input[name="setup-lineup"]').forEach(input => {
        input.addEventListener('change', () => {
            disabledRows.clear();
            updateSummary();
        });
    });
    view.addEventListener('change', event => {
        if (event.target.name === 'setup-title-language') updateTitleExample();
        if (event.target.name === 'setup-destination') updateSaveButton();
        rememberSetup();
    });
    next.addEventListener('click', showPreview);
    back.addEventListener('click', () => setStep(false));
    document.getElementById('setup-recap-edit')?.addEventListener('click', () => setStep(false));
    skip.addEventListener('click', () => close('accounts'));
    apply.addEventListener('click', () => {
        if (undoSave || form.dataset.saving === 'true') return;
        if (!form.checkValidity()) {
            setFeedback('Some settings need attention. Skip setup to review them and try again.');
            return;
        }
        const undoLineup = lineup().id === 'current' ? applyCurrentLineup() : applyCatalogLineup(editor, selection());
        if (!undoLineup) {
            setFeedback('Your catalogs changed. Reload settings and try again.');
            return;
        }
        const undoPreferences = applyPreferences();
        undoSave = () => {
            undoPreferences();
            undoLineup();
        };
        setBusy(true);
        setFeedback('Saving…');
        form.requestSubmit();
    });

    document.addEventListener('configure:save-failed', event => {
        setupAfterSave = false;
        if (!undoSave) return;
        if (event.detail.signInUrl) event.preventDefault();
        undoSave();
        undoSave = null;
        setBusy(false);
        setFeedback(event.detail.message, event.detail.signInUrl);
        apply.focus();
    });
    document.addEventListener('configure:save-complete', () => {
        if (setupAfterSave) {
            setupAfterSave = false;
            restartFromSavedSettings();
            return;
        }
        if (!undoSave) return;
        undoSave = null;
        setBusy(false);
        const destination = view.querySelector('input[name="setup-destination"]:checked');
        if (destination.value === 'default') close('catalogs');
        else if (destination.value === 'install') close('install');
        else if (destination.dataset.connected === 'true') {
            close('install');
            const target = destination.value === 'stremio'
                ? (document.getElementById('stremio-install-btn') || document.getElementById('direct_install_btn'))
                : document.getElementById('nuvio-install-dialog');
            target?.focus();
        } else {
            close('accounts');
            const trigger = document.querySelector('.as-playback-trigger[data-provider="' + destination.value + '"]');
            trigger?.focus();
            trigger?.click();
        }
    });

    function moveFocus(event) {
        if (event.defaultPrevented) return;
        if (event.currentTarget === view && event.key === 'Escape' && !undoSave) {
            event.preventDefault();
            close('accounts');
            return;
        }
        if (event.key === 'Enter' && event.target.matches('input[type="checkbox"], input[type="radio"]')) {
            event.preventDefault();
            event.target.click();
            return;
        }
        if (!['ArrowUp', 'ArrowDown', 'ArrowLeft', 'ArrowRight'].includes(event.key)) return;
        if (event.target.matches('input[type="radio"]')) return;
        if (event.target.matches('select') && ['ArrowUp', 'ArrowDown'].includes(event.key)) return;
        const controls = [...event.currentTarget.querySelectorAll('button, input, select, a[href]')]
            .filter(control => !control.disabled && control.getClientRects().length);
        const current = controls.indexOf(event.target);
        const offset = ['ArrowUp', 'ArrowLeft'].includes(event.key) ? -1 : 1;
        if (current >= 0 && controls[current + offset]) {
            event.preventDefault();
            controls[current + offset].focus();
        }
    }
    view.addEventListener('keydown', moveFocus);
    unsaved.addEventListener('keydown', moveFocus);

    rerun.addEventListener('click', () => {
        if (form.dataset.saving === 'true') return;
        if (form.dataset.dirty === 'true') unsaved.showModal();
        else start(false, null, false, true);
    });
    document.getElementById('setup-save-first').addEventListener('click', () => {
        unsaved.close();
        if (!form.reportValidity()) return;
        setupAfterSave = true;
        form.requestSubmit();
    });
    document.getElementById('setup-discard-first').addEventListener('click', () => {
        document.dispatchEvent(new Event('configure:discard-for-setup'));
        restartFromSavedSettings();
    });
    document.getElementById('setup-keep-editing').addEventListener('click', () => unsaved.close());
    function openFromLocation() {
        const match = setupLocation();
        if (!match) return false;
        const draft = window.history.state?.anisyncSetup;
        const ownDraft = draft?.userId === userId && draft?.v === SETUP_DRAFT_VERSION ? draft : null;
        const initial = Boolean(ownDraft?.starter || view.dataset.firstRun === 'true');
        start(initial, ownDraft, ownDraft?.review ?? Boolean(match[2]));
        return true;
    }

    window.addEventListener('hashchange', () => {
        if (!undoSave && !openFromLocation()) hideSetup();
    });
    if (!openFromLocation() && view.dataset.firstRun === 'true') {
        start(true);
    }
});
