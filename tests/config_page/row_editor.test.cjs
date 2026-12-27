const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

class Element {
    constructor() {
        this.handlers = new Map();
        this.attributes = new Map();
        this.dataset = {};
        this.children = [];
        this.value = '';
    }
    addEventListener(type, callback) { this.handlers.set(type, callback); }
    trigger(type, event = {}) { return this.handlers.get(type)?.(event); }
    querySelector() { return new Element(); }
    querySelectorAll() { return this.children; }
    replaceChildren() { this.children = []; }
    append(...nodes) { this.children.push(...nodes); }
    appendChild(child) { this.children.push(child); }
    getAttribute(key) { return this.attributes.get(key); }
    setAttribute(key, value) { this.attributes.set(key, value); }
}

function editorContext(fetch) {
    const elements = {};
    const element = id => elements[id] ??= new Element();
    const document = new Element();
    const window = {
        catalogConfigs: {},
        bootstrap: {Modal: {getOrCreateInstance: () => ({hide() {}, show() {}})}},
    };
    Object.assign(document, {
        getElementById: element,
        createElement: () => new Element(),
        dispatchEvent: event => document.trigger(event.type, event),
    });
    const context = vm.createContext({window, document, FormData, fetch, CustomEvent});
    const run = script => vm.runInContext(
        fs.readFileSync(path.join(__dirname, '../../app/static/js/configure', script), 'utf8'), context,
    );
    return {window, document, element, run, context};
}

test('preview uses captured search options and disables navigation; save remaps all row identifiers', async () => {
    let complete;
    let request;
    const {window, document, element, run} = editorContext((url, options) => {
        request = {url, body: JSON.parse(options.body)};
        return new Promise(resolve => { complete = resolve; });
    });
    const modal = element('customCatalogModal');
    element('imported-catalog-row-actions').content = {cloneNode: () => new Element()};
    const kind = new Element();
    kind.dataset.ccKind = 'anilist_search';
    const back = element('cc-back-btn');
    const add = element('cc-add-btn');
    modal.querySelectorAll = selector => {
        if (selector === '[data-cc-kind]') return [kind];
        if (selector.startsWith('button:not')) return [back, add];
        return [];
    };
    run('custom-catalogs.js');
    document.trigger('DOMContentLoaded');
    kind.trigger('click');
    element('cc-name').value = 'A new row';
    element('cc-al-season-year').value = '2026';
    document.querySelectorAll = selector => (
        selector === '#cc-al-format input:checked' ? [{value: 'TV'}, {value: 'MOVIE'}] : []
    );
    const adding = add.trigger('click');
    assert.equal(request.url, '/custom-catalog/preview');
    assert.deepEqual(request.body.params.format, ['TV', 'MOVIE']);
    assert.equal(request.body.params.seasonYear, 2026);
    assert.equal(add.disabled, true);
    assert.equal(back.disabled, true);
    let blocked = false;
    modal.trigger('hide.bs.modal', {preventDefault() { blocked = true; }});
    assert.equal(blocked, true);
    complete({ok: true, json: async () => ({ok: true, params: request.body.params})});
    await adding;
    assert.equal(add.disabled, false);
    assert.equal(back.disabled, false);

    const real = 'anisync_custom_a1b2c3d4';
    const json = element('custom_catalogs_json');
    const [row] = element('drag-drop-catalog-list').children;
    assert.equal(row.dataset.id, 'pending_1');
    const control = new Element();
    control.attributes.set('id', 'cat_pending_1');
    control.attributes.set('name', 'cat_pending_1');
    control.attributes.set('for', 'cat_pending_1');
    row.children.push(control);
    window.catalogConfigs.pending_1 = {shape: 'landscape'};
    const posted = new FormData();
    posted.set('custom_catalogs_json', json.value);
    posted.set('sorted_catalogs', 'anisync_search,pending_1');
    posted.set('catalog_configs', JSON.stringify(window.catalogConfigs));
    posted.set('cat_pending_1', 'on');
    const saved = window.applySavedCustomCatalogs({custom_catalog_ids: {pending_1: real}}, posted);
    assert.equal(JSON.parse(json.value)[0].id, real);
    assert.equal(JSON.parse(saved.get('custom_catalogs_json'))[0].id, real);
    assert.equal(saved.get('sorted_catalogs'), 'anisync_search,' + real);
    assert.equal(row.dataset.id, real);
    assert.equal(control.getAttribute('name'), 'cat_' + real);
    assert.equal(control.getAttribute('for'), 'cat_' + real);
    assert.equal(saved.get('cat_' + real), 'on');
    assert.equal(window.catalogConfigs[real].shape, 'landscape');
    assert.equal(window.catalogConfigs.pending_1, undefined);
});

test('cancelled removal preserves the key and an explicit removal is posted once', () => {
    const {window, document, element, run} = editorContext();
    run('custom-catalogs.js');
    document.trigger('DOMContentLoaded');
    const remove = element('cc-mdb-remove-key');
    const hidden = element('mdblist_api_key');
    remove.trigger('click');
    assert.equal(hidden.disabled, false);
    assert.equal(hidden.value, '');
    remove.trigger('click');
    assert.equal(hidden.disabled, true);
    remove.trigger('click');
    const posted = new FormData();
    posted.set('mdblist_api_key', '');
    const saved = window.applySavedCustomCatalogs({mdblist_key_saved: false}, posted);
    assert.equal(saved.has('mdblist_api_key'), false);
    assert.equal(hidden.disabled, true);
    assert.equal(element('cc-mdb-saved').hidden, true);
});

test('an imported rename with a stable ID changes the reinstall fingerprint', () => {
    const {document, element, run, context} = editorContext();
    const form = element('prefs-form');
    form.elements = {user_id: {value: 'owner'}};
    const banner = new Element();
    document.querySelectorAll = selector => selector === '[data-reinstall-banner]' ? [banner] : [];
    const store = new Map();
    context.localStorage = {getItem: key => store.get(key), setItem: (key, value) => store.set(key, value)};
    const id = 'anisync_custom_a1b2c3d4';
    const payload = new FormData();
    payload.set('sorted_catalogs', id);
    payload.set('cat_' + id, 'on');
    payload.set('custom_catalogs_json', JSON.stringify([{id, name: 'Old name'}]));
    context.preferencesPayload = () => payload;
    run('install.js');
    document.trigger('DOMContentLoaded');
    document.trigger('configure:ready');
    assert.equal(banner.hidden, true);
    payload.set('custom_catalogs_json', JSON.stringify([{id, name: 'New name'}]));
    document.trigger('configure:saved', {detail: payload});
    assert.equal(banner.hidden, false);
});
