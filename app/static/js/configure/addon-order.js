// Warns when an addon above AniSync in a linked Stremio or Nuvio list also handles AniSync's shows,
// which makes the app show that addon's seasons and episodes, and offers to move AniSync above it.
(() => {
    const OUR_IDS = ['kitsu:1', 'mal:1', 'anilist:1', 'simkl:1'];
    const OUR_TYPES = ['anime', 'series', 'movie'];
    const APPS = {stremio: 'Stremio', nuvio: 'Nuvio'};
    const APP_ICONS = {stremio: '/static/img/stremio.png', nuvio: '/static/img/nuvio.png'};

    // The meta resource's types and id prefixes (same reading as the server's _meta_rules).
    function metaRules(manifest) {
        const rules = [];
        for (const resource of Array.isArray(manifest?.resources) ? manifest.resources : []) {
            const name = typeof resource === 'string' ? resource : resource?.name;
            if (name !== 'meta') continue;
            const own = typeof resource === 'object' && resource ? resource : {};
            const types = own.types?.length ? own.types : manifest.types;
            const prefixes = own.idPrefixes?.length ? own.idPrefixes : manifest.idPrefixes;
            rules.push({types: Array.isArray(types) ? types : [], idPrefixes: Array.isArray(prefixes) && prefixes.length ? prefixes : null});
        }
        return rules;
    }

    // An addon with no id prefixes is asked for every id.
    const takesOurShows = rules => rules.some(rule =>
        rule.types.some(type => OUR_TYPES.includes(type))
        && (!rule.idPrefixes || OUR_IDS.some(id => rule.idPrefixes.some(prefix => prefix && id.startsWith(prefix)))));

    async function nuvioEntry(entry) {
        if (entry.mine) return entry;
        try {
            const response = await fetch(entry.url, {credentials: 'omit', referrerPolicy: 'no-referrer', signal: AbortSignal.timeout?.(8000)});
            const manifest = await response.json();
            return {name: String(manifest?.name || '').slice(0, 80), url: entry.url, meta: metaRules(manifest)};
        } catch {
            return {name: '', url: entry.url, meta: [], unreadable: true};
        }
    }

    function conflicts(entries) {
        const first = entries.findIndex(entry => entry.mine);
        if (first < 0) return null;
        return entries.slice(0, first).filter(entry => !entry.unreadable && takesOurShows(entry.meta));
    }

    const listText = names => names.length === 1 ? names[0]
        : names.slice(0, -1).join(', ') + ' and ' + names.at(-1);

    async function post(path, data = {}) {
        const response = await fetch(path, {
            method: 'POST', headers: {'Content-Type': 'application/json'}, credentials: 'same-origin',
            redirect: 'error', signal: AbortSignal.timeout?.(30000), body: JSON.stringify(data),
        });
        return response.json();
    }

    function render(box, app, culprits, canMove, {inPopup = false, footerSlot = null, onMoved} = {}) {
        const label = APPS[app];
        const names = [...new Set(culprits.map(entry => entry.name || 'An unnamed addon'))];
        const first = culprits[0].name || 'the first one';
        const one = names.length === 1;
        const whose = one ? names[0] + (/s$/i.test(names[0]) ? '’' : '’s') : 'their';
        const explain = subject => `${subject} also ${one ? 'provides' : 'provide'} anime metadata and ${one ? 'is' : 'are'} placed above AniSync, so ${label} shows ${whose} seasons and episodes instead of AniSync’s.${canMove ? ` Move AniSync above ${one ? 'it' : 'them'} to fix this.` : ''}`;
        const descText = explain(listText(names));
        const restartText = `Restart ${label}${app === 'nuvio' ? ' and clear its cache' : ''} so shows reload with AniSync’s seasons and episodes.`;
        const doneText = `AniSync is now above ${first}. ${restartText}`;

        const note = document.createElement('div');
        note.className = inPopup ? 'as-addon-order-item' : 'as-addon-order-warning';
        note.dataset.app = app;

        const copy = document.createElement('div');
        copy.className = 'as-addon-order-copy';

        const text = document.createElement('p');
        text.className = 'as-addon-order-desc mb-0';

        let badge = null;
        if (inPopup) {
            const head = document.createElement('div');
            head.className = 'as-addon-order-app';
            if (APP_ICONS[app]) {
                const icon = document.createElement('img');
                icon.src = APP_ICONS[app];
                icon.width = 18;
                icon.height = 18;
                icon.alt = '';
                head.append(icon);
            }
            const nameEl = document.createElement('strong');
            nameEl.textContent = label;
            head.append(nameEl);
            copy.append(head);
            text.textContent = descText;
            copy.append(text);
            note.append(copy);
        } else {
            const main = document.createElement('div');
            main.className = 'as-addon-order-inline-main';
            badge = document.createElement('span');
            badge.className = 'as-addon-order-badge';
            badge.setAttribute('aria-hidden', 'true');
            badge.innerHTML = '<i class="fa-solid fa-triangle-exclamation"></i>';

            const title = document.createElement('strong');
            title.className = 'as-addon-order-inline-title';
            title.textContent = `${label}: ${listText(names)} ${one ? 'is' : 'are'} overriding AniSync’s metadata`;
            text.textContent = explain(one ? names[0] : 'They');
            copy.append(title, text);
            main.append(badge, copy);
            note.append(main);
        }

        const status = document.createElement('p');
        status.className = 'as-row-help as-addon-order-status mb-0';
        status.setAttribute('role', 'status');
        status.hidden = true;

        if (canMove) {
            const button = document.createElement('button');
            button.type = 'button';
            button.className = inPopup ? 'as-btn as-btn--primary as-btn--compact' : 'as-btn as-btn--compact';
            button.textContent = `Move AniSync above ${first}`;
            button.addEventListener('click', async () => {
                button.disabled = true;
                status.textContent = '';
                status.hidden = true;
                try {
                    const result = await post('/addon-order/move', app === 'nuvio' ? {app, above: culprits[0].url} : {app});
                    if (result.ok) {
                        note.classList.add('is-done');
                        if (badge) {
                            badge.innerHTML = '<i class="fa-solid fa-check"></i>';
                        }
                        const inlineTitle = note.querySelector('.as-addon-order-inline-title');
                        if (inlineTitle) {
                            inlineTitle.textContent = `${label}: AniSync is now above ${first}`;
                        }
                        text.textContent = inlineTitle ? restartText : doneText;
                        button.remove();
                        if (actions && !actions.children.length) actions.remove();
                        onMoved?.();
                        return;
                    }
                    status.textContent = result.result === 'expired'
                        ? `${label} session expired. Reconnect it in Accounts.`
                        : result.result === 'changed' ? `Your ${label} addon list changed. Reload this page and try again.`
                        : `Could not move AniSync. Move it up in ${label}’s addon settings.`;
                    status.hidden = false;
                } catch {
                    status.textContent = `Could not move AniSync. Move it up in ${label}’s addon settings.`;
                    status.hidden = false;
                }
                button.disabled = false;
            });

            let actions = null;
            if (inPopup && footerSlot) {
                copy.append(status);
                footerSlot.append(button);
            } else {
                actions = document.createElement('div');
                actions.className = 'as-addon-order-actions';
                actions.append(button);
                copy.append(status);
                note.append(actions);
            }
        } else {
            text.append(` Move AniSync above ${one ? 'it' : 'them'} in ${label}’s addon settings.`);
        }
        box.append(note);
    }

    let checkSeq = 0;

    // A popup copy of the warnings, opened right after Install or Save.
    function popup(pending, box) {
        const dialog = document.getElementById('addon-order-dialog');
        const body = document.getElementById('addon-order-dialog-body');
        const foot = dialog?.querySelector('.as-addon-order-dialog-foot');
        if (!dialog || !body || !foot || dialog.open) return;
        const dismiss = document.getElementById('addon-order-dialog-dismiss');
        let left = pending.length;
        if (dismiss) dismiss.textContent = 'Not now';
        // Clear any previously appended primary CTA button in the footer
        foot.querySelectorAll('button:not(#addon-order-dialog-dismiss)').forEach(btn => btn.remove());
        body.replaceChildren();
        const singleActionInFooter = pending.length === 1 && pending[0].canMove;
        for (const item of pending) {
            render(body, item.app, item.culprits, item.canMove, {
                inPopup: true,
                footerSlot: singleActionInFooter ? foot : null,
                onMoved: () => { if (--left === 0 && dismiss) dismiss.textContent = 'Done'; },
            });
        }
        dialog.addEventListener('close', () => check(box), {once: true});
        dialog.showModal();
        dialog.querySelector('h2')?.focus();
    }

    function isCatalogOnly() {
        const toggle = document.getElementById('catalog_only');
        if (toggle) return toggle.checked;
        return document.getElementById('catalog_only_val')?.value === 'true';
    }

    async function check(box, {withPopup = false} = {}) {
        const seq = ++checkSeq;
        // Catalog only wants the other addon's details, so an addon above AniSync is no conflict.
        if (isCatalogOnly()) {
            box.replaceChildren();
            return;
        }
        let result;
        try {
            result = await post('/addon-order/status');
        } catch {
            return;
        }
        if (seq !== checkSeq || !result?.ok) return;
        if (isCatalogOnly()) {
            box.replaceChildren();
            return;
        }
        const pending = [];
        for (const app of Object.keys(APPS)) {
            const part = result[app];
            if (!part) continue;
            const entries = app === 'nuvio' ? await Promise.all(part.entries.map(nuvioEntry)) : part.entries;
            if (seq !== checkSeq) return;
            if (isCatalogOnly()) {
                box.replaceChildren();
                return;
            }
            const culprits = conflicts(entries);
            if (culprits?.length) pending.push({app, culprits, canMove: part.can_move});
        }
        box.replaceChildren();
        for (const item of pending) {
            render(box, item.app, item.culprits, item.canMove);
        }
        if (withPopup && pending.length) popup(pending, box);
    }

    // Where a fresh Nuvio install should go, like Stremio: {above: url} for the first addon that would
    // take over AniSync's shows, {last: true} when none does, or null (the server puts it first) when an
    // addon before that point couldn't be read or AniSync is already there (a reinstall keeps its spot).
    window.aniSyncNuvioPlacement = async () => {
        if (isCatalogOnly()) return null;
        try {
            const result = await post('/addon-order/status');
            const entries = result?.ok && result.nuvio?.entries;
            if (!Array.isArray(entries) || entries.some(entry => entry.mine)) return null;
            for (const entry of await Promise.all(entries.map(nuvioEntry))) {
                if (entry.unreadable) return null;
                if (takesOurShows(entry.meta)) return {above: entry.url};
            }
            return {last: true};
        } catch {
            return null;
        }
    };

    document.addEventListener('DOMContentLoaded', () => {
        const area = document.querySelector('[data-addon-order-check]');
        const box = document.getElementById('addon-order-warnings');
        if (!area || !box) return;
        let checked = false;
        // Only when the Install section is on screen: the check asks Stremio and Nuvio for the list.
        const observer = new IntersectionObserver(items => {
            if (checked || !items.some(item => item.isIntersecting)) return;
            checked = true;
            observer.disconnect();
            check(box);
        });
        observer.observe(area);
        const runNow = withPopup => {
            checked = true;
            observer.disconnect();
            check(box, {withPopup});
        };
        // After an install the popup always shows a conflict; after a save, once per visit.
        for (const event of ['configure:stremio-installed', 'configure:nuvio-installed']) {
            document.addEventListener(event, () => runNow(true));
        }
        let shownAfterSave = false;
        let lastCatalogOnly = isCatalogOnly();
        document.getElementById('catalog_only')?.addEventListener('change', () => {
            // Drop any check still in flight, so it can't bring the warning back.
            checkSeq++;
            if (isCatalogOnly()) box.replaceChildren();
        });
        document.addEventListener('configure:saved', () => {
            const nowCatalogOnly = isCatalogOnly();
            const toggled = nowCatalogOnly !== lastCatalogOnly;
            lastCatalogOnly = nowCatalogOnly;
            if (nowCatalogOnly) {
                box.replaceChildren();
                return;
            }
            if (shownAfterSave && !toggled) return;
            const showPopup = !shownAfterSave;
            shownAfterSave = true;
            runNow(showPopup);
        });
        const dialog = document.getElementById('addon-order-dialog');
        dialog?.querySelectorAll('[data-addon-order-close]').forEach(button => button.addEventListener('click', () => dialog.close()));
        dialog?.addEventListener('click', event => { if (event.target === dialog) dialog.close(); });
    });
})();
