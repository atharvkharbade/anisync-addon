document.addEventListener('DOMContentLoaded', () => {
    const view = document.getElementById('configure-setup');
    if (!view) return;

    const {lineups, syncTrackers, themeRows} = JSON.parse(document.getElementById('starter-lineups').textContent);
    const form = document.getElementById('prefs-form');
    const editor = document.getElementById('drag-drop-catalog-list');
    const choices = document.getElementById('setup-choices');
    const preview = document.getElementById('setup-preview');
    const stepText = document.getElementById('setup-step-text');
    const groups = document.getElementById('setup-preview-rows');
    const summary = document.getElementById('setup-summary');
    const metadata = document.getElementById('setup-metadata-language');
    const playback = document.getElementById('setup-playback');
    const back = document.getElementById('setup-back');
    const next = document.getElementById('setup-next');
    const apply = document.getElementById('setup-apply');
    const skip = document.getElementById('setup-skip');
    const feedback = document.getElementById('setup-feedback');
    const signIn = document.getElementById('setup-sign-in');
    const rerun = document.getElementById('run-setup-again');
    const unsaved = document.getElementById('setup-unsaved');
    const syncInputs = syncTrackers.map(tracker => document.getElementById(tracker + '_sync_progress'))
        .filter(input => input && !input.disabled);
    let firstRun;
    let disabledRows;
    let undoSave;
    let setupAfterSave = false;

    function radio(name) {
        return view.querySelector('input[name="' + name + '"]:checked')?.value;
    }

    function lineup() {
        return lineups.find(item => item.id === radio('setup-lineup'));
    }

    function selection() {
        return lineup().rows.filter(row => !disabledRows.has(row.id));
    }

    function catalogCount(count) {
        return count + (count === 1 ? ' catalog' : ' catalogs');
    }

    function updateSummary() {
        const count = catalogCount(selection().length);
        summary.textContent = lineup().label + ' · ' + count;
        document.getElementById('setup-preview-total').textContent = count + '.';
        apply.textContent = 'Apply ' + count;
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
        for (const row of lineup().rows) {
            if (!sections.has(row.group)) {
                const section = document.createElement('section');
                section.className = 'as-card';
                const heading = document.createElement('h3');
                heading.textContent = row.group;
                section.append(heading);
                groups.append(section);
                sections.set(row.group, section);
            }
            const label = document.createElement('label');
            label.className = 'as-setup-preview-row form-switch';
            const title = document.createElement('span');
            title.textContent = row.label + (row.conditional ? ' (when available)' : '');
            const toggle = document.createElement('input');
            toggle.type = 'checkbox';
            toggle.className = 'form-check-input as-switch';
            toggle.setAttribute('role', 'switch');
            toggle.checked = !disabledRows.has(row.id);
            toggle.addEventListener('change', () => {
                if (toggle.checked) disabledRows.delete(row.id);
                else disabledRows.add(row.id);
                updateSummary();
            });
            label.append(title, toggle);
            sections.get(row.group).append(label);
        }
        setStep(true);
    }

    function setStep(showPreview) {
        view.dataset.step = showPreview ? 'preview' : 'choices';
        stepText.textContent = showPreview ? 'Step 2 of 2 · Review catalogs' : 'Step 1 of 2 · Starting point';
        choices.hidden = showPreview;
        preview.hidden = !showPreview;
        back.hidden = apply.hidden = !showPreview;
        next.hidden = showPreview;
        setFeedback();
        document.getElementById(showPreview ? 'setup-preview-title' : 'setup-title').focus({preventScroll: true});
        window.scrollTo(0, 0);
        updateSummary();
    }

    function start(initial) {
        firstRun = initial;
        disabledRows = new Set();
        if (playback) playback.checked = false;
        metadata.value = form.elements.metadata_language.value;
        view.querySelectorAll('input[name="setup-lineup"]').forEach(input => {
            input.checked = input.value === 'balanced';
        });
        view.querySelectorAll('input[name="setup-title-language"]').forEach(input => {
            input.checked = input.value === form.elements.title_language.value;
        });
        const sync = new Set(syncInputs.map(input => input.checked));
        view.querySelectorAll('input[name="setup-sync"]').forEach(input => {
            input.checked = initial ? input.value === 'yes'
                : sync.size === 1 && (input.value === 'yes') === sync.has(true);
        });
        document.getElementById('setup-replace-notice').hidden = initial;
        view.hidden = false;
        view.parentElement.dataset.setupOpen = '';
        setStep(false);
    }

    function close(section, scrollToPlayback = false) {
        delete view.parentElement.dataset.setupOpen;
        view.hidden = true;
        switchTab(section, {focus: true});
        if (scrollToPlayback) {
            const block = document.getElementById('playback-accounts');
            block?.querySelector('summary')?.focus({preventScroll: true});
            block?.scrollIntoView({block: 'start'});
        }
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
        if (firstRun) set(form.elements.rec_theme_rows, 'value', String(themeRows));
        const title = radio('setup-title-language');
        if (title) set(form.elements.title_language, 'value', title);
        const sync = radio('setup-sync');
        if (sync) {
            for (const input of syncInputs) {
                if (input.id === 'kitsu_sync_progress' && !form.elements.kitsu_prefs_link_id?.value) continue;
                set(input, 'checked', sync === 'yes');
            }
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
    next.addEventListener('click', showPreview);
    back.addEventListener('click', () => setStep(false));
    skip.addEventListener('click', () => close('accounts'));
    apply.addEventListener('click', () => {
        if (undoSave || form.dataset.saving === 'true') return;
        if (!form.checkValidity()) {
            setFeedback('Some settings need attention. Skip setup to review them and try again.');
            return;
        }
        const undoLineup = applyCatalogLineup(editor, selection());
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
    document.addEventListener('configure:save-complete', event => {
        if (setupAfterSave) {
            setupAfterSave = false;
            restartFromSavedSettings();
            return;
        }
        if (!undoSave) return;
        undoSave = null;
        setBusy(false);
        if (event.detail.migrated) {
            close('install');
            document.querySelector('.manifest-wrap')?.scrollIntoView({block: 'center'});
        }
        else if (playback?.checked) close('accounts', true);
        else close(firstRun ? 'install' : 'catalogs');
    });

    function moveFocus(event) {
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
        else start(false);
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
    if (window.location.hash === '#setup') {
        window.history.replaceState(null, '', '#catalogs');
        start(false);
    } else if (view.dataset.firstRun === 'true') {
        start(true);
    }
});
