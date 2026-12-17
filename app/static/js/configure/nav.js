    // Tracker disconnect handler (dynamic form avoids invalid HTML nested forms)
    window.disconnectTracker = async function(actionUrl, providerName) {
        if (window.disconnectTracker._busy) return;
        window.disconnectTracker._busy = true;
        try {
            const ok = await window.asConfirm({
                title: `Disconnect ${providerName}?`,
                message: 'Progress sync with this tracker will pause.',
                confirmLabel: 'Disconnect',
                danger: true,
            });
            if (!ok) return;
            const form = document.createElement('form');
            form.method = 'POST';
            form.action = actionUrl;
            document.body.appendChild(form);
            form.submit();
        } finally {
            window.disconnectTracker._busy = false;
        }
    };

    // Global user & catalog state
    let configureInit = {};
    window.currentUserId = '';
    window.isGuestUser = false;
    window.isNewUser = false;
    window.hasTrackersConnected = false;
    window.userTrackersList = [];
    window.catalogConfigs = {};

    try {
        const rawInitEl = document.getElementById("catalog-init-data");
        if (rawInitEl) {
            const initData = configureInit = JSON.parse(rawInitEl.textContent || "{}");
            window.currentUserId = initData.userId || '';
            window.isGuestUser = !!initData.isGuest;
            window.isNewUser = !!initData.isNewUser;
            window.hasTrackersConnected = !!initData.hasTrackers;
            window.userTrackersList = Array.isArray(initData.userTrackers) ? initData.userTrackers : [];
            window.catalogConfigs = initData.catalogConfigs || {};
        }
    } catch(e) {
        console.error("Failed to parse catalog-init-data at script start:", e);
    }

    window.jumpToPosterArtConfig = function () {
        const modalEl = document.getElementById('catalogConfigModal');
        if (modalEl) {
            const bsModal = bootstrap.Modal.getInstance(modalEl);
            if (bsModal) bsModal.hide();
        }
        switchTab('appearance');
        const select = document.getElementById('poster_provider');
        select?.focus();
        select?.scrollIntoView({behavior: 'smooth', block: 'center'});
    };


const sectionAliases = {trackers: 'accounts', appearance: 'artwork', search: 'catalogs'};
const mobileSettings = window.matchMedia('(max-width: 767.98px)');
let activeSection;

function sectionButtons() {
    return [...document.querySelectorAll('.as-nav-item[data-tab]')];
}

function sectionFromHash() {
    const name = window.location.hash.slice(1);
    const section = sectionAliases[name] || name;
    return sectionButtons().some(button => button.dataset.tab === section) ? section : null;
}

function normalizeSectionHash(section) {
    if (section && window.location.hash === '#search') {
        window.history.replaceState(null, '', '#' + section);
    }
}

function readStoredSection() {
    try {
        const id = window.currentUserId;
        if (window.isNewUser) {
            localStorage.removeItem('anisync_active_tab');
            if (id) localStorage.removeItem('anisync_active_tab_' + id);
            return null;
        }
        return (id && localStorage.getItem('anisync_active_tab_' + id)) || localStorage.getItem('anisync_active_tab');
    } catch {
        return null;
    }
}

function showSettingsMenu(focus = false) {
    const shell = document.getElementById('settings-shell');
    shell.dataset.mobileMenu = 'true';
    shell.closest('.as-configure').classList.remove('as-in-section');
    updateBottomBar();
    if (focus) document.getElementById('tab-btn-' + activeSection)?.focus();
}

function updateBottomBar() {
    const bar = document.querySelector('.as-bottom-bar');
    if (!bar) return;
    const atInstall = activeSection === 'install' &&
        document.getElementById('settings-shell')?.dataset.mobileMenu === 'false';
    bar.dataset.atInstall = String(atInstall);
    bar.querySelectorAll('[data-open-install]').forEach(button => { button.hidden = atInstall; });
}

function switchTab(section, {historyEntry = true, focus = false} = {}) {
    section = sectionAliases[section] || section;
    const buttons = sectionButtons();
    const position = buttons.findIndex(button => button.dataset.tab === section);
    if (position < 0) return;

    const changed = activeSection !== undefined && activeSection !== section;
    activeSection = section;
    const shell = document.getElementById('settings-shell');
    shell.dataset.mobileMenu = 'false';
    shell.dataset.section = section;
    shell.closest('.as-configure').classList.add('as-in-section');
    updateBottomBar();
    buttons.forEach(button => {
        const current = button.dataset.tab === section;
        button.classList.toggle('is-active', current);
        if (current) button.setAttribute('aria-current', 'page');
        else button.removeAttribute('aria-current');
    });
    document.querySelectorAll('.as-section').forEach(pane => {
        const visible = pane.id === 'tab-' + section;
        pane.classList.toggle('active', visible);
        pane.hidden = !visible;
    });
    document.querySelectorAll('[data-configure-aux]').forEach(panel => {
        panel.hidden = panel.dataset.configureAux !== section;
    });

    const heading = document.getElementById('settings-heading');
    heading.textContent = buttons[position].dataset.label;
    const description = document.getElementById('settings-description');
    if (description) {
        description.textContent = buttons[position].dataset.description || '';
        description.hidden = !description.textContent;
    }
    for (const [offset, id, arrow] of [[-1, 'settings-previous', '‹'], [1, 'settings-next', '›']]) {
        const button = document.getElementById(id);
        const neighbor = buttons[position + offset];
        button.hidden = !neighbor;
        if (neighbor) {
            const title = neighbor.dataset.label;
            button.textContent = offset < 0 ? arrow + ' ' + title : title + ' ' + arrow;
            button.onclick = () => switchTab(neighbor.dataset.tab, {focus: true});
        }
    }
    if (historyEntry && window.location.hash !== '#' + section) {
        window.history.pushState(null, '', '#' + section);
    }
    try {
        localStorage.setItem('anisync_active_tab', section);
        if (window.currentUserId) localStorage.setItem('anisync_active_tab_' + window.currentUserId, section);
    } catch {}
    if (section === 'catalogs') window.prefetchVisibleCatalogs?.();
    if (section === 'artwork') window.updateArtworkLivePreview?.();
    if (changed && historyEntry) {
        window.scrollTo({top: 0, behavior: 'instant'});
    }
    if (focus) heading.focus({preventScroll: true});
}

document.addEventListener('DOMContentLoaded', () => {
    const bottomBar = document.querySelector('.as-bottom-bar');
    if (bottomBar && window.ResizeObserver) {
        const updateBarHeight = () => document.documentElement.style.setProperty(
            '--as-bottom-bar-height', bottomBar.offsetHeight + 'px'
        );
        updateBarHeight();
        new ResizeObserver(updateBarHeight).observe(bottomBar);
    }

    const kitsuDisconnectForm = document.getElementById('disconnect-kitsu-form');
    kitsuDisconnectForm?.addEventListener('submit', async event => {
        event.preventDefault();
        if (kitsuDisconnectForm.dataset.submitting === 'true') return;
        const ok = await window.asConfirm({
            title: 'Disconnect Kitsu?',
            message: 'Progress sync with this tracker will pause.',
            confirmLabel: 'Disconnect',
            danger: true,
        });
        if (!ok) return;
        kitsuDisconnectForm.dataset.submitting = 'true';
        const btn = document.querySelector('button[form="disconnect-kitsu-form"]');
        if (btn) btn.disabled = true;
        try {
            const res = await fetch(kitsuDisconnectForm.action, {
                method: 'POST',
                credentials: 'same-origin',
                redirect: 'manual',
            });
            if (res.type === 'opaqueredirect' || res.ok) {
                window.location.reload();
                return;
            }
            if (typeof showToast === 'function') showToast('Could not disconnect Kitsu. Please refresh and try again.', 'danger');
        } catch (err) {
            if (typeof showToast === 'function') showToast('Could not disconnect Kitsu. Please try again.', 'danger');
        } finally {
            delete kitsuDisconnectForm.dataset.submitting;
            if (btn) btn.disabled = false;
        }
    });
    const buttons = sectionButtons();
    const hash = sectionFromHash();
    const stored = readStoredSection();
    const initial = hash || sectionAliases[stored] || stored;
    const valid = buttons.some(button => button.dataset.tab === initial);
    switchTab(valid ? initial : 'accounts', {historyEntry: false});
    normalizeSectionHash(hash);
    if (mobileSettings.matches && !hash) showSettingsMenu();
    const pendingClaim = document.querySelector('.as-tracker-claim');
    if (pendingClaim && !pendingClaim.hidden) {
        requestAnimationFrame(() => pendingClaim.scrollIntoView({block: 'start'}));
    }

    buttons.forEach(button => {
        button.addEventListener('click', () => switchTab(button.dataset.tab, {focus: mobileSettings.matches}));
    });
    const navItems = [...document.querySelectorAll('#settings-menu .as-nav-item')];
    navItems.forEach(button => {
        button.addEventListener('keydown', event => {
            if (event.key === 'ArrowUp' || event.key === 'ArrowDown') {
                event.preventDefault();
                const offset = event.key === 'ArrowUp' ? -1 : 1;
                const visible = navItems.filter(item => item.getClientRects().length);
                const at = visible.indexOf(button);
                visible[(at + offset + visible.length) % visible.length]?.focus();
            } else if (event.key === 'ArrowRight') {
                event.preventDefault();
                if (!button.dataset.tab) {
                    button.click();
                    return;
                }
                if (mobileSettings.matches || activeSection !== button.dataset.tab) {
                    switchTab(button.dataset.tab, {focus: true});
                }
                const controls = document.getElementById('tab-' + activeSection)
                    .querySelectorAll('button, a[href], input:not([type=hidden]), select, summary, textarea');
                const first = [...controls].find(control => !control.disabled && control.getClientRects().length);
                (first || document.getElementById('settings-heading')).focus();
            }
        });
    });
    document.getElementById('settings-content').addEventListener('keydown', event => {
        if (event.key !== 'ArrowLeft' || event.defaultPrevented || document.querySelector('.modal.show')) return;
        if (event.target.closest('input:not([type=checkbox]), textarea, select, [contenteditable]')) return;
        event.preventDefault();
        if (mobileSettings.matches) document.getElementById('settings-back').click();
        else document.getElementById('tab-btn-' + activeSection)?.focus();
    });
    document.getElementById('settings-back').addEventListener('click', () => {
        window.history.pushState(null, '', window.location.pathname + window.location.search);
        showSettingsMenu(true);
    });
    document.querySelectorAll('[data-open-install]').forEach(button => {
        button.addEventListener('click', () => switchTab('install', {focus: true}));
    });
    window.addEventListener('hashchange', () => {
        const section = sectionFromHash();
        normalizeSectionHash(section);
        if (section) switchTab(section, {historyEntry: false});
        else if (mobileSettings.matches) showSettingsMenu();
    });
    mobileSettings.addEventListener('change', () => {
        if (mobileSettings.matches && !sectionFromHash()) showSettingsMenu();
        else switchTab(activeSection, {historyEntry: false});
    });
});

// Sidebar lists scroll with a hidden scrollbar: mark which edges have more, so CSS fades them.
document.addEventListener('DOMContentLoaded', () => {
    const lists = document.querySelectorAll('.as-sidebar > nav, .as-sidebar > .as-search-results');
    const update = list => {
        list.toggleAttribute('data-more-above', list.scrollTop > 2);
        list.toggleAttribute('data-more-below', list.scrollTop + list.clientHeight < list.scrollHeight - 2);
    };
    const observer = new ResizeObserver(entries => entries.forEach(entry => update(entry.target)));
    lists.forEach(list => {
        list.addEventListener('scroll', () => update(list), {passive: true});
        observer.observe(list);
        // Content changes (search results, starter rows) don't resize the box itself.
        new MutationObserver(() => update(list)).observe(list, {childList: true, subtree: true});
        update(list);
    });
});
