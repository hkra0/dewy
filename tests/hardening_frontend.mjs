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

    // Cycle 2 Worker hardening: auth before method check, private photo Cache-Control, static 405 & HEAD
    fetchMode = 'ok';
    const unauthWaterGet = await worker.fetch(new Request('https://w.test/api/water', { method: 'GET' }), env, {});
    assert.equal(unauthWaterGet.status, 403, 'unauthenticated GET /api/water must return 403, not 405');
    const authWaterGet = await worker.fetch(new Request('https://w.test/api/water', { method: 'GET', headers: { 'x-water-key': 'water-secret' } }), env, {});
    assert.equal(authWaterGet.status, 405);
    assert.equal(authWaterGet.headers.get('Allow'), 'POST');

    const photoRes = await worker.fetch(new Request('https://w.test/api/photos/2026-12-27', { headers: { 'X-Viewer-Key': 'viewer-secret' } }), env, {});
    assert.equal(photoRes.status, 200);
    assert.equal(photoRes.headers.get('Cache-Control'), 'private, max-age=86400');

    const staticPost = await worker.fetch(new Request('https://w.test/', { method: 'POST' }), env, {});
    assert.equal(staticPost.status, 405);
    assert.equal(staticPost.headers.get('Allow'), 'GET, HEAD');

    const staticHead = await worker.fetch(new Request('https://w.test/', { method: 'HEAD' }), env, {});
    assert.equal(staticHead.status, 200);
    assert.equal(await staticHead.text(), '');
    assert.equal(staticHead.headers.get('ETag'), '"ver-42"');

    // Cycle 3 Worker hardening: /api/photos/export/download always forces Cache-Control: no-store
    const exportDlRes = await worker.fetch(new Request('https://w.test/api/photos/export/download', { headers: { 'X-Viewer-Key': 'viewer-secret' } }), env, {});
    assert.equal(exportDlRes.status, 200);
    assert.equal(exportDlRes.headers.get('Cache-Control'), 'no-store');

    // Cycle 4 Worker hardening: exact /api/photos/* allowlist, encoded traversal rejection, viewer method enforcement
    for (const badPath of [
        '/api/photos/..%2fconfig',
        '/api/photos/%2e%2e%2fwater',
        '/api/photos/x/firmware',
        '/api/maintenance/..%2fconfig',
        '/api/light-plug/main%2f..%2fconfig',
    ]) {
        const res = await worker.fetch(new Request('https://w.test' + badPath, {
            method: 'POST',
            headers: { 'X-Viewer-Key': 'viewer-secret', 'x-water-key': 'water-secret' },
        }), env, {});
        assert.equal(res.status, 404, `traversal/unknown path ${badPath} must return 404`);
    }
    const viewerPostMonitor = await worker.fetch(new Request('https://w.test/api/monitor', {
        method: 'POST',
        headers: { 'X-Viewer-Key': 'viewer-secret' },
    }), env, {});
    assert.equal(viewerPostMonitor.status, 405);
    assert.equal(viewerPostMonitor.headers.get('Allow'), 'GET');

    const viewerGetExportStart = await worker.fetch(new Request('https://w.test/api/photos/export', {
        method: 'GET',
        headers: { 'X-Viewer-Key': 'viewer-secret' },
    }), env, {});
    assert.equal(viewerGetExportStart.status, 405);
    assert.equal(viewerGetExportStart.headers.get('Allow'), 'POST');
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
    let fetchImageCalls = 0;
    let savedPayload = null;
    const scheduledTimers = [];
    const ctx = vm.createContext({
        console,
        setTimeout(fn, ms) { scheduledTimers.push({ fn, ms }); return scheduledTimers.length; },
        clearTimeout() {},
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
        fetchImage() { fetchImageCalls++; },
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

    // 2g. Cycle 2: stopConfigPolling cancels scheduled 1.5s post-save poll & lat/lng=0 is preserved
    let waterPollCalls = 0;
    ctx.apiWater = async () => {
        waterPollCalls++;
        return {
            ok: true, status: 200,
            json: async () => ({
                auto_water: { greenhouse: { enabled: true } },
                auto_light: { greenhouse: { mode: 'sun', lat: 0, lng: 0 } },
            }),
        };
    };
    ctx.state.currentTab = 'settings';
    await vm.runInContext('fetchConfig()', ctx);
    assert.equal(makeEl('cfg-light-lat').value, 0, 'equator lat=0 must not be blanked');
    assert.equal(makeEl('cfg-light-lng').value, 0, 'prime meridian lng=0 must not be blanked');

    scheduledTimers.length = 0;
    waterPollCalls = 0;
    assert.equal(await vm.runInContext('saveConfig()', ctx), true);
    vm.runInContext('stopConfigPolling()', ctx);
    for (const timer of scheduledTimers) {
        if (timer.ms === 1500) await timer.fn();
    }
    assert.equal(waterPollCalls, 0, 'stopConfigPolling must cancel freshly scheduled 1500ms config poll');

    // 2h. Cycle 2: switchHistType while not on history tab must not trigger /api/history
    ctx.getViewerKey = () => 'viewer-secret';
    ctx.state.currentTab = 'environment';
    apiGetCalls = 0;
    vm.runInContext("switchHistType('24h')", ctx);
    assert.equal(apiGetCalls, 0, 'switchHistType off history tab must not fetch /api/history');

    // 2i. Cycle 3: renderDynamicCards(undefined, globals) still renders light card and hides prior node's camera/water blocks
    makeEl('camera-block').classList.remove('hidden');
    makeEl('water-block').classList.remove('hidden');
    ctx.nodeCaps = () => ({ light: true, camera: false, pump: false, daily_photo: false });
    ctx.globals = { lights: { greenhouse: 'ON' } };
    vm.runInContext('renderDynamicCards(undefined, globals)', ctx);
    assert.ok(makeEl('dynamic-cards').innerHTML.includes('id="light-card"'), 'light card must render even before sensor telemetry arrives');
    assert.ok(makeEl('camera-block').classList.contains('hidden'), 'camera-block must be hidden when switching to camera-less node with no telemetry');
    assert.ok(makeEl('water-block').classList.contains('hidden'), 'water-block must be hidden when switching to pump-less node with no telemetry');

    // 2j. Cycle 3: togglePumpEmergencyStop ignores stale response after device switch
    ctx.state.currentDevice = 'plant_a';
    vm.runInContext('wateringSafety = { manual_stop: false };', ctx);
    let resolveStop;
    ctx.apiWaterPost = () => new Promise(r => { resolveStop = r; });
    const stopPromise = vm.runInContext('togglePumpEmergencyStop()', ctx);
    ctx.state.currentDevice = 'plant_b';
    vm.runInContext('wateringSafety = { manual_stop: false };', ctx);
    resolveStop({ ok: true, json: async () => ({ watering_safety: { manual_stop: true } }) });
    await stopPromise;
    assert.equal(vm.runInContext('wateringSafety.manual_stop', ctx), false, 'stale emergency-stop response from plant_a must not flip plant_b safety state');

    // 2k. Cycle 4: failed fetchConfig on new device resets stale wateringSafety so emergency stop fails safe (active: true)
    vm.runInContext('wateringSafety = { manual_stop: true };', ctx);
    ctx.apiWater = async () => ({ ok: false, status: 502, json: async () => ({}) });
    await vm.runInContext('fetchConfig()', ctx);
    assert.equal(vm.runInContext('wateringSafety.manual_stop', ctx), undefined, 'fetchConfig must reset previous node wateringSafety before awaiting');
    assert.equal(makeEl('pump-emergency-btn').disabled, false, 'pump emergency button must remain enabled/fail-safe');

    // 2l. Cycle 6: switching to Environment tab on a camera node loads preview immediately unless skipFetch=true
    ctx.nodeCaps = () => ({ camera: true, light: true, pump: false });
    fetchImageCalls = 0;
    vm.runInContext("switchTab('environment', false, true)", ctx);
    assert.equal(fetchImageCalls, 0, 'skipFetch=true must not call fetchImage');
    vm.runInContext("switchTab('environment', false, false)", ctx);
    assert.equal(fetchImageCalls, 1, 'switching to Environment tab on a camera node must call fetchImage(false)');

    // 2m. Offline light card disables interactive click & 503 offline toggle rolls back without false success toast
    ctx.state.currentDevice = 'greenhouse';
    ctx.getWaterKey = () => 'water-secret';
    ctx.nodeCaps = () => ({ light: true, camera: false, pump: false, daily_photo: false });
    ctx.globals = {
        lights: { greenhouse: 'OFF' },
        light_health: { greenhouse: { online: false, last_feedback_at: null } },
    };
    vm.runInContext('renderDynamicCards({}, globals)', ctx);
    const offlineCardHtml = makeEl('dynamic-cards').innerHTML;
    assert.ok(!offlineCardHtml.includes('onclick="toggleLight()"'), 'offline light card must not expose interactive click');
    assert.ok(offlineCardHtml.includes('data-offline="1"'), 'offline light status should mark data-offline="1"');

    const lightToasts = [];
    let fetchAllCalls = 0;
    ctx.showToast = (msg, type) => lightToasts.push({ msg, type });
    ctx.fetchAllData = () => { fetchAllCalls++; };
    const statusEl = makeEl('light-status');
    statusEl.dataset = { status: 'OFF', offline: '0' };
    statusEl.innerText = 'OFF';
    statusEl.style = { color: 'var(--text-muted)' };
    ctx.apiWaterPost = async () => ({ ok: false, status: 503, json: async () => ({ detail: 'Light plug is offline' }) });
    await vm.runInContext('toggleLight()', ctx);
    assert.equal(statusEl.dataset.status, 'OFF', '503 offline response must roll back optimistic status');
    assert.equal(statusEl.innerText, 'OFF', '503 offline response must roll back optimistic text');
    assert.equal(lightToasts.length, 1, 'failed toggle must not emit a premature green success toast');
    assert.equal(lightToasts[0].type, 'error');
    assert.equal(lightToasts[0].msg, 'light plug is offline');
    assert.equal(fetchAllCalls, 1, '503 offline toggle should trigger fetchAllData refresh');
    ctx.showToast = () => {};
}

// 3. Cycle 2 + Cycle 3: timeline fetchThumb dedup & openExportModal stale-failed toast suppression
{
    let thumbFetchCount = 0;
    let releaseThumb;
    let toastCount = 0;
    let exportStatusMode = 'failed';
    const tlEls = new Map();
    const getTlEl = (id) => {
        if (!tlEls.has(id)) {
            tlEls.set(id, {
                value: '', innerText: '', alt: '', src: '', disabled: false,
                getAttribute() { return ''; },
                classList: {
                    _s: new Set(['hidden']),
                    add(c) { this._s.add(c); },
                    remove(c) { this._s.delete(c); },
                    toggle(c, f) { f === undefined ? (this._s.has(c) ? this._s.delete(c) : this._s.add(c)) : (f ? this._s.add(c) : this._s.delete(c)); },
                    contains(c) { return this._s.has(c); },
                },
                style: {},
            });
        }
        return tlEls.get(id);
    };
    const tlCtx = vm.createContext({
        console, URL: { createObjectURL: () => 'blob:ok', revokeObjectURL() {} },
        setTimeout() {}, clearTimeout() {}, setInterval() {}, clearInterval() {},
        document: { getElementById: getTlEl },
        state: { hdModalGen: 0 },
        t: (k) => k,
        showToast() { toastCount++; },
        getViewerKey: () => 'v',
        nodeCaps: () => ({ daily_photo: true }),
        apiGet: (url) => {
            if (url === '/api/photos/export/status') {
                return Promise.resolve({
                    ok: true,
                    json: async () => ({ status: exportStatusMode, error: 'old boom' }),
                });
            }
            thumbFetchCount++;
            return new Promise(resolve => {
                releaseThumb = () => resolve({ ok: true, blob: async () => ({}) });
            });
        },
        apiViewerPost: async () => ({ ok: true, json: async () => ({}) }),
        bust: (u) => u,
    });
    const tlSrc = fs.readFileSync(new URL('../js/timeline.js', import.meta.url), 'utf8')
        .replace(/^import .*;\r?$/gm, '').replace(/\bexport /g, '');
    vm.runInContext(tlSrc, tlCtx, { filename: 'js/timeline.js' });
    vm.runInContext("tlPhotos = [{ date: '2026-12-27' }]; tlCurrentIdx = 0;", tlCtx);
    const p1 = vm.runInContext("fetchThumb('2026-12-27')", tlCtx);
    const p2 = vm.runInContext("fetchThumb('2026-12-27')", tlCtx);
    assert.equal(thumbFetchCount, 1, 'concurrent fetchThumb must issue exactly one network request');
    let p2Done = false;
    p2.then(() => { p2Done = true; });
    await Promise.resolve();
    assert.equal(p2Done, false, 'second fetchThumb caller must await in-flight preload rather than returning early');
    releaseThumb();
    await Promise.all([p1, p2]);
    assert.equal(vm.runInContext("tlThumbCache.get('2026-12-27')", tlCtx), 'blob:ok');

    // Opening export modal with historical 'failed' job must NOT re-toast old error
    toastCount = 0;
    await vm.runInContext('openExportModal()', tlCtx);
    assert.equal(toastCount, 0, 'openExportModal must not toast stale historical failed export');

    // Cycle 5: renderTimelineFrame(0) with exactly 2 photos must NOT throw TypeError on negative modulo
    vm.runInContext("tlPhotos = [{ date: '2026-12-26' }, { date: '2026-12-27' }]; tlThumbCache.set('2026-12-26', 'blob:1'); tlThumbCache.set('2026-12-27', 'blob:2');", tlCtx);
    await vm.runInContext('renderTimelineFrame(0)', tlCtx);
    assert.equal(getTlEl('timeline-date').innerText, '2026-12-26');
}

// 4. Cycle 3: plug_debug refreshPlugDebug disables buttons, clears GPIO grid, and blocks offline pin writes
{
    const plugEls = new Map();
    const onlineBtns = [{ disabled: false }, { disabled: false }];
    const getPlugEl = (id) => {
        if (!plugEls.has(id)) {
            plugEls.set(id, {
                value: '12', checked: false, disabled: false, textContent: '', innerHTML: '<div>old</div>',
                classList: { toggle() {}, add() {}, remove() {} },
            });
        }
        return plugEls.get(id);
    };
    let postCalls = 0;
    const plugCtx = vm.createContext({
        console, setTimeout() {}, clearTimeout() {},
        document: {
            getElementById: getPlugEl,
            querySelectorAll: () => onlineBtns,
        },
        state: { currentDevice: 'node_b', currentTab: 'settings' },
        nodeCaps: () => ({ plug_maintenance: true }),
        getWaterKey: () => 'water-secret',
        t: (k) => k,
        showToast() {},
        escapeHtml: (s) => String(s),
        apiWater: async () => ({ ok: true, status: 404, json: async () => ({}) }),
        apiWaterPost: async () => { postCalls++; return { ok: true, json: async () => ({}) }; },
    });
    const plugSrc = fs.readFileSync(new URL('../js/plug_debug.js', import.meta.url), 'utf8')
        .replace(/^import .*;\r?$/gm, '').replace(/\bexport /g, '');
    vm.runInContext(plugSrc, plugCtx, { filename: 'js/plug_debug.js' });
    getPlugEl('plug-firmware-upload').disabled = false;
    vm.runInContext('refreshPlugDebug()', plugCtx);
    assert.equal(getPlugEl('plug-firmware-upload').disabled, true, 'refreshPlugDebug must disable upload button');
    assert.ok(onlineBtns.every(b => b.disabled), 'refreshPlugDebug must disable all [data-plug-online-only] buttons');
    assert.equal(getPlugEl('plug-gpio-grid').innerHTML, '', 'refreshPlugDebug must clear previous node GPIO grid');
    await vm.runInContext('plugSavePins()', plugCtx);
    assert.equal(postCalls, 0, 'plugSavePins must not POST while plug is offline');

    // Offline photo fill-light window shown only when photo_en is true
    plugCtx.onlineData = {
        online: true,
        device: {
            fw: 'dewy-plug-1.0.7', board: 'esp12e', build: 'b414b84a12345678',
            rssi: -78, ip: '192.168.1.3', mode: 'online', uptime: 120, free_heap: 35000,
            time_valid: true, reset_reason: 'Software/System restart',
            schedule: { valid: true, enabled: false, on_min: 480, off_min: 1080, photo_en: true, photo_on: 596, photo_off: 604 },
        },
        safe_pins: [4, 12, 13],
    };
    vm.runInContext("renderStatus(onlineData, 'node_b')", plugCtx);
    assert.ok(getPlugEl('plug-debug-status').textContent.includes('plug_photo_window 09:56–10:04'),
        'plug debug status should display cached offline photo window when enabled');
    plugCtx.onlineData.device.schedule = { valid: true, enabled: true, on_min: 420, off_min: 1080 };
    vm.runInContext("renderStatus(onlineData, 'node_b')", plugCtx);
    assert.ok(!getPlugEl('plug-debug-status').textContent.includes('plug_photo_window'),
        'plug debug status must omit offline photo window when not enabled');
}

console.log('PASS: hardening_frontend (Worker + SPA Cycle 1-3 regressions)');
