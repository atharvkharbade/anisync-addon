document.addEventListener('DOMContentLoaded', () => {
    const form = document.getElementById('prefs-form');
    const manifest = document.getElementById('manifest_url');
    const webLink = document.getElementById('stremio-web-install');
    const banners = document.querySelectorAll('[data-reinstall-banner]');
    const key = 'anisync_install_fingerprint_' + form.elements.user_id.value;
    const fields = [
        'enable_catalogs', 'enable_discovery_catalogs', 'enable_recommendations', 'enable_search',
        'combine_watchlists', 'mal_enabled', 'anilist_enabled', 'simkl_enabled', 'kitsu_enabled',
        'rec_item_slots', 'rec_theme_rows', 'title_language', 'hide_nsfw', 'tracking_events_enabled',
    ];
    let installed;
    let saved;

    function fingerprint(payload) {
        const config = JSON.parse(payload.get('catalog_configs') || '{}');
        const importNames = new Map(JSON.parse(payload.get('custom_catalogs_json') || '[]').map(entry => [entry.id, entry.name]));
        const catalogs = (payload.get('sorted_catalogs') || '').split(',').filter(id => payload.has('cat_' + id));
        const values = fields.map(field => payload.get(field));
        // Only when on, so fingerprints saved before this setting existed still match.
        if (payload.get('catalog_only') === 'true') values.push('catalog_only');
        return JSON.stringify([
            values,
            catalogs.map(id => {
                const {title, shape, placement} = config[id] || {};
                const settings = [id, title || '', shape || 'poster', placement || 'all'];
                if (importNames.has(id)) settings.push(importNames.get(id));
                return settings;
            }),
        ]);
    }

    function update(payload) {
        saved = fingerprint(payload);
        try {
            installed = localStorage.getItem(key) || installed || saved;
            localStorage.setItem(key, installed);
        } catch {
            installed ||= saved;
        }
        banners.forEach(banner => { banner.hidden = installed === saved; });
        webLink.href = 'https://web.stremio.com/#/addons?addon=' + encodeURIComponent(manifest.value);
    }

    function recordInstall() {
        if (saved === undefined) return;
        installed = saved;
        try { localStorage.setItem(key, saved); } catch {}
        banners.forEach(banner => { banner.hidden = true; });
    }

    document.addEventListener('configure:ready', () => update(preferencesPayload(form)), {once: true});
    document.addEventListener('configure:saved', event => update(event.detail));
    // A direct install delivered the current link, so that card's link-reset notice is settled.
    const clearDelivery = app => document
        .querySelectorAll(`[data-install-app="${app}"] .as-install-delivery`)
        .forEach(line => line.remove());
    document.addEventListener('configure:stremio-installed', () => { recordInstall(); clearDelivery('stremio'); });
    document.addEventListener('configure:nuvio-installed', () => { recordInstall(); clearDelivery('nuvio'); });
    webLink.addEventListener('click', recordInstall);
    document.getElementById('direct_install_btn').addEventListener('click', recordInstall);
    document.querySelectorAll('[data-copy-install]').forEach(button => {
        button.addEventListener('click', async () => {
            if (await copyToClipboard('manifest_url')) recordInstall();
        });
    });
});
