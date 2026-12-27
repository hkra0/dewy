// Run with: node tests/hardening_frontend.mjs
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';

// 1. Worker hardening: weak ETag 304, constant-time empty-secret rejection, /favicon.ico 204,
//    /robots.txt, PI_BASE_URL trailing slash, 502/504 JSON + Cache-Control: no-store.
{
    const source = fs.readFileSync(new URL('../worker.js', import.meta.url), 'utf8')
        .replace(/^import .*;\r?$/gm, '').replace('export default', 'globalThis.worker =');
    const constants = [...source.matchAll(/:\s*(M_[A-Z0-9_]+|JS_TEMPLATE),/g)].map(x => x[1]);

    let lastFetchUrl = '';
    let fetchMode = 'ok';
    const workerCtx = vm.createContext({
        Response, Request, Headers, URL,
        HTML_TEMPLATE: '<html><link rel="stylesheet" href="/style.css"><body>dewy</body></html>',
        CSS_TEMPLATE: 'body { content: "$&"; }',
        ...Object.fromEntries(constants.map(name => [name, 'export const x = 1;'])),
        fetch: async (url) => {
            lastFetchUrl = url;
            if (fetchMode === 'timeout') {
                const err = new Error('timed out');
                err.name = 'TimeoutError';
                throw err;
            }
            if (fetchMode === 'network') {
                throw new Error('ECONNREFUSED');
            }
            return Response.json({ ok: true });
        },
    });
    vm.runInContext(source, workerCtx);
    const worker = workerCtx.worker;
    const env = {
        PI_BASE_URL: 'https://pi.test///',
        PI_SECRET_TOKEN: 'pi-token',
        VIEWER_MAGIC_KEY: 'viewer-secret',
        WATER_MAGIC_KEY: 'water-secret',
        CF_VERSION_METADATA: { id: 'ver-42' },
    };

    // Empty env secrets must NEVER grant access even with empty header
    const emptyEnv = { PI_BASE_URL: 'https://pi.test', VIEWER_MAGIC_KEY: '', WATER_MAGIC_KEY: '' };
    assert.equal((await worker.fetch(new Request('https://w.test/api/monitor', { headers: { 'X-Viewer-Key': '' } }), emptyEnv, {})).status, 404);
    assert.equal((await worker.fetch(new Request('https://w.test/api/config', { headers: { 'x-water-key': '' } }), emptyEnv, {})).status, 403);
    assert.equal((await worker.fetch(new Request('https://w.test/api/monitor'), {}, {})).status, 404);

    // Weak ETag W/"ver-42", comma-separated list, and "*" all return 304
    const firstHtml = await worker.fetch(new Request('https://w.test/'), env, {});
    assert.equal(firstHtml.status, 200);
    assert.equal(firstHtml.headers.get('ETag'), '"ver-42"');
    const htmlBody = await firstHtml.text();
    // Function replacer preserves literal "$&" inside CSS without corrupting it to '<link ...>'
    assert.ok(htmlBody.includes('content: "$&";'));
    assert.ok(!htmlBody.includes('<link rel="stylesheet"'));

    for (const inm of ['W/"ver-42"', '"other", W/"ver-42"', '*']) {
        const res304 = await worker.fetch(new Request('https://w.test/', { headers: { 'If-None-Match': inm } }), env, {});
        assert.equal(res304.status, 304, `expected 304 for If-None-Match: ${inm}`);
        assert.equal(await res304.text(), '');
    }

    // /favicon.ico returns 204 (not 101KB HTML) & /robots.txt returns 200 text/plain
    const fav = await worker.fetch(new Request('https://w.test/favicon.ico'), env, {});
    assert.equal(fav.status, 204);
    const robots = await worker.fetch(new Request('https://w.test/robots.txt'), env, {});
    assert.equal(robots.status, 200);
    assert.match(await robots.text(), /Disallow:\s*\//);

    // PI_BASE_URL trailing slashes stripped + Cache-Control: no-store on JSON endpoints
    const mon = await worker.fetch(new Request('https://w.test/api/monitor', { headers: { 'X-Viewer-Key': 'viewer-secret' } }), env, {});
    assert.equal(mon.status, 200);
    assert.equal(lastFetchUrl, 'https://pi.test/api/monitor');
    assert.equal(mon.headers.get('Cache-Control'), 'no-store');

    // Upstream timeout -> 504 JSON; unreachable -> 502 JSON
    fetchMode = 'timeout';
    const r504 = await worker.fetch(new Request('https://w.test/api/monitor', { headers: { 'X-Viewer-Key': 'viewer-secret' } }), env, {});
    assert.equal(r504.status, 504);
    assert.equal(r504.headers.get('Content-Type'), 'application/json');
    assert.equal(r504.headers.get('Cache-Control'), 'no-store');

    fetchMode = 'network';
    const r502 = await worker.fetch(new Request('https://w.test/api/monitor', { headers: { 'X-Viewer-Key': 'viewer-secret' } }), env, {});
    assert.equal(r502.status, 502);
    assert.equal(r502.headers.get('Content-Type'), 'application/json');
}

// 2. Frontend XSS escaping, read-only light card, silent guest history, settings start_hour=0 & load-failure guard, parseURL generalization
{
    const elements = new Map();
    function makeEl(id) {
        if (!elements.has(id)) {
            elements.set(id, {
                id, value: '', checked: false, innerText: '', innerHTML: '', textContent: '',
                disabled: false, style: {}, dataset: {},
                classList: {
                    _s: new Set(),
                    add(c) { this._s.add(c); },
                    remove(c) { this._s.delete(c); },
                    toggle(c, f) { f === undefined ? (this._s.has(c) ? this._s.delete(c) : this._s.add(c)) : (f ? this._s.add(c) : this._s.delete(c)); },
                    contains(c) { return this._s.has(c); },
                },
                setAttribute() {}, removeAttribute() {},
                querySelector() { return null; }, querySelectorAll() { return []; },
            });
        }
        return elements.get(id);
    }

    let apiGetCalls = 0;
    let savedPayload = null;
    const ctx = vm.createContext({
        console, setTimeout() {}, clearTimeout() {},
        navigator: { language: 'en' },
        localStorage: { getItem() { return ''; }, setItem() {} },
        window: { location: { pathname: '/greenhouse/invalid_tab', hash: '', search: '' }, history: { pushState() {}, replaceState() {} }, addEventListener() {} },
        document: { getElementById: makeEl, querySelectorAll: () => [], documentElement: { lang: 'en' } },
        state: {
            currentDevice: 'greenhouse',
            currentTab: 'environment',
            currentHistType: '24h',
            availableNodes: { greenhouse: { type: 'mqtt_node', capabilities: { light: true, pump: true } } },
        },
        STORAGE_KEY: 'robin_viewer_key', WATER_KEY: 'robin_water_key',
        getViewerKey: () => '',
        getWaterKey: () => '',
        nodeCaps: () => ({ light: true, pump: true }),
        showToast() {},
        clearHistoryCache() {},
        loadPhotoTimeline() {},
        invalidatePhotoTimeline() {},
        stopTimelinePlay() {},
        fetchAllData() {},
        ensureChart: async () => false,
        apiGet: async () => { apiGetCalls++; return { ok: true, status: 200, json: async () => [] }; },
        apiWater: async () => ({ ok: false, status: 500, json: async () => ({}) }),
        apiWaterPost: async (_p, body) => { savedPayload = body; return { ok: true, json: async () => ({}) }; },
    });

    function loadMod(path) {
        const src = fs.readFileSync(new URL('../' + path, import.meta.url), 'utf8')
            .replace(/^import .*;\r?$/gm, '')
            .replace(/^export \{.*\};\r?$/gm, '')
            .replace(/\bexport /g, '');
        vm.runInContext(src, ctx, { filename: path });
    }
    loadMod('js/i18n.js');
    loadMod('js/ui.js');
    loadMod('js/metrics.js');
    loadMod('js/history.js');
    loadMod('js/dashboard.js');
    loadMod('js/settings.js');
    loadMod('js/navigation.js');
    ctx.showToast = () => {};

    // 2a. Guest history path must stay completely silent (zero fetches)
    await vm.runInContext('loadHistoryData(true)', ctx);
    assert.equal(apiGetCalls, 0, 'keyless guest must not call /api/history');

    // 2b. Dashboard escapes untrusted HTML in temperature/soil & hides interactive role on light card for viewers
    ctx.fixture = { temperature: '<img src=x onerror=alert(1)>', soil_moisture: '<b>42</b>', soil_adc_raw: 15000 };
    ctx.globals = { lights: { greenhouse: 'ON' } };
    vm.runInContext('renderDynamicCards(fixture, globals)', ctx);
    const cardsHtml = makeEl('dynamic-cards').innerHTML;
    assert.ok(!cardsHtml.includes('<img src=x'), 'XSS payload must be escaped in card HTML');
    assert.ok(cardsHtml.includes('&lt;img src=x'), 'escaped HTML entity should appear');
    assert.ok(!cardsHtml.includes('onclick="toggleLight()"'), 'viewer without water key should not get interactive light card');

    // 2c. Watering log table escapes HTML
    await vm.runInContext("renderHistoryUI([{ duration: '<script>x</script>', soil: 40, pulses: 1, soil_after: 60, time: '10:00' }], 'watering')", ctx);
    const tableHtml = makeEl('watering-log-wrapper').innerHTML;
    assert.ok(!tableHtml.includes('<script>x</script>'));
    assert.ok(tableHtml.includes('&lt;script&gt;x&lt;/script&gt;'));

    // 2d. Settings blocks saveConfig() after failed fetchConfig() so Pi config cannot be overwritten with blank defaults
    ctx.getWaterKey = () => 'water-secret';
    await vm.runInContext('fetchConfig()', ctx);
    assert.equal(makeEl('save-cfg-btn').disabled, true, 'save button must stay disabled when fetchConfig fails');
    assert.equal(await vm.runInContext('saveConfig()', ctx), false, 'saveConfig must refuse to submit after fetchConfig failure');
    assert.equal(savedPayload, null);

    // 2e. Settings preserves start_hour=0 / end_hour=0 and retains watering_season after successful load & save
    ctx.apiWater = async () => ({
        ok: true, status: 200,
        json: async () => ({
            auto_water: { greenhouse: { enabled: true, threshold: 30, target_moisture: 60, start_hour: 0, end_hour: 0 } },
            auto_light: {},
            watering_season: { greenhouse: { mean_temp: 14.2 } },
        }),
    });
    await vm.runInContext('fetchConfig()', ctx);
    assert.equal(makeEl('save-cfg-btn').disabled, false);
    makeEl('cfg-water-start-hour').value = '0';
    makeEl('cfg-water-end-hour').value = '0';
    assert.equal(await vm.runInContext('saveConfig()', ctx), true);
    assert.equal(savedPayload.auto_water.greenhouse.start_hour, 0);
    assert.equal(savedPayload.auto_water.greenhouse.end_hour, 0);
    assert.equal(vm.runInContext('loadedConfig.watering_season.greenhouse.mean_temp', ctx), 14.2);

    // 2f. parseURL clamps invalid tab and falls back to non-'main' node
    const parsed = vm.runInContext('parseURL()', ctx);
    assert.equal(parsed.dev, 'greenhouse');
    assert.equal(parsed.tab, 'environment');

    ctx.window.location.pathname = '/';
    const parsedRoot = vm.runInContext('parseURL()', ctx);
    assert.equal(parsedRoot.dev, 'greenhouse');
    assert.equal(parsedRoot.tab, 'environment');
}

console.log('PASS: hardening_frontend (Worker ETag/auth/502/504, XSS escaping, guest history, settings 0h/load-guard, parseURL)');
