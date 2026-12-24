// Run with: node tests/settings_slider_frontend.mjs
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';

function makeElement(id, tagName = 'DIV') {
    const listeners = new Map();
    const attrs = new Map();
    const classes = new Set();
    const styleProps = {};
    let capturedPointer = null;
    const el = {
        id,
        tagName,
        value: '0',
        checked: false,
        innerText: '',
        innerHTML: '',
        disabled: false,
        focused: false,
        style: {
            setProperty(k, v) { styleProps[k] = v; },
            getPropertyValue(k) { return styleProps[k] || ''; },
            _props: styleProps,
        },
        classList: {
            add(c) { classes.add(c); },
            remove(c) { classes.delete(c); },
            toggle(c, force) {
                if (force === undefined) classes.has(c) ? classes.delete(c) : classes.add(c);
                else if (force) classes.add(c);
                else classes.delete(c);
            },
            contains(c) { return classes.has(c); },
        },
        setAttribute(k, v) { attrs.set(k, v); },
        getAttribute(k) { return attrs.get(k); },
        addEventListener(type, fn) {
            if (!listeners.has(type)) listeners.set(type, []);
            listeners.get(type).push(fn);
        },
        dispatch(type, event = {}) {
            const ev = { preventDefault() {}, ...event };
            for (const fn of listeners.get(type) || []) fn(ev);
        },
        focus() { el.focused = true; },
        blur() { el.focused = false; el.dispatch('blur'); },
        setPointerCapture(pid) { capturedPointer = pid; },
        hasPointerCapture(pid) { return capturedPointer === pid; },
        releasePointerCapture(pid) { if (capturedPointer === pid) capturedPointer = null; },
        getBoundingClientRect() { return { left: 100, width: 220 }; }, // usable = 220 - 20 = 200 -> 2px per 1%
        querySelector() { return null; },
    };
    return el;
}

const elements = new Map();
function element(id) {
    if (!elements.has(id)) {
        const tag = (id === 'cfg-water-threshold' || id === 'cfg-water-target'
            || id === 'water-thresh-val' || id === 'water-target-val') ? 'INPUT' : 'DIV';
        elements.set(id, makeElement(id, tag));
    }
    return elements.get(id);
}

const sliderContainer = makeElement('dual-slider-container', 'DIV');
element('cfg-water-group').querySelector = (sel) => (sel === '.dual-slider-container' ? sliderContainer : null);

let sent;
const context = vm.createContext({
    console, setTimeout() {}, clearTimeout() {},
    navigator: { language: 'zh-CN' }, localStorage: { getItem() {}, setItem() {} },
    getComputedStyle: () => ({ getPropertyValue: () => '20px' }),
    document: { getElementById: element },
    state: { currentDevice: 'main', availableNodes: { main: {} } },
    getWaterKey: () => 'fixture',
    showToast() {},
    escapeHtml: v => String(v),
    loadPhotoTimeline() {},
    apiWater: async () => ({ ok: true, json: async () => ({}) }),
    apiWaterPost: async (_path, body) => { sent = body; return { ok: true, json: async () => ({}) }; },
});

for (const path of ['js/i18n.js', 'js/settings.js']) {
    const src = fs.readFileSync(new URL('../' + path, import.meta.url), 'utf8')
        .replace(/^import .*;\r?$/gm, '').replace(/^export \{.*\};\r?$/gm, '').replace(/\bexport /g, '');
    vm.runInContext(src, context, { filename: path });
}

// 1. 初始化：同步 range、数字框、aria-valuetext 与 CSS 变量
element('cfg-water-threshold').value = '35';
element('cfg-water-target').value = '60';
vm.runInContext('initDualSlider()', context);
assert.equal(element('water-thresh-val').value, '35');
assert.equal(element('water-target-val').value, '60');
assert.equal(element('cfg-water-threshold').getAttribute('aria-valuetext'), '35%');
assert.equal(element('cfg-water-target').getAttribute('aria-valuetext'), '60%');
assert.equal(sliderContainer.style.getPropertyValue('--slider-min-ratio'), '0.35');
assert.equal(sliderContainer.style.getPropertyValue('--slider-max-ratio'), '0.6');

// 2. 轨道点击与拖拽（Pointer Events）：usable=[110..310], 72% 对应 clientX = 110 + 144 = 254
sliderContainer.dispatch('pointerdown', { pointerType: 'mouse', button: 0, pointerId: 1, clientX: 254 });
assert.equal(element('cfg-water-target').value, '72');
assert.equal(element('water-target-val').value, '72');
assert.equal(element('cfg-water-target').classList.contains('is-active'), true);

// 拖拽到 30%（clientX = 170）：因为抓的是上限，不应越过 35 + 5 = 40
sliderContainer.dispatch('pointermove', { pointerId: 1, clientX: 170 });
assert.equal(element('cfg-water-target').value, '40');
assert.equal(element('cfg-water-threshold').value, '35');

// 拖回 75%（clientX = 260）后松手
sliderContainer.dispatch('pointermove', { pointerId: 1, clientX: 260 });
sliderContainer.dispatch('pointerup', { pointerId: 1 });
assert.equal(element('cfg-water-target').value, '75');
assert.equal(element('cfg-water-target').classList.contains('is-active'), false);

// 3. 触摸拖拽下限：30% 对应 clientX = 170（更靠近 35 而非 75）
sliderContainer.dispatch('pointerdown', { pointerType: 'touch', button: 0, pointerId: 2, clientX: 170 });
assert.equal(element('cfg-water-threshold').value, '30');
sliderContainer.dispatch('pointermove', { pointerId: 2, clientX: 110 }); // 0%
sliderContainer.dispatch('pointerup', { pointerId: 2 });
assert.equal(element('cfg-water-threshold').value, '0');
assert.equal(element('water-thresh-val').value, '0');

// 4. 保存 0% 下限时不应因 falsy 0 回退为 65
element('cfg-water-enabled').checked = true;
element('cfg-water-duration').value = '1';
element('cfg-water-pulse-interval').value = '120';
element('cfg-water-max-pulses').value = '10';
element('cfg-water-min-interval').value = '12';
element('cfg-water-start-hour').value = '6';
element('cfg-water-end-hour').value = '23';
vm.runInContext(`loadedConfig = { auto_water: {
    main: { threshold: 35, sensor_air_threshold: 15 }, fern: { threshold: 50 } } }`, context);
assert.equal(await vm.runInContext('saveConfig()', context), true);
assert.equal(sent.auto_water.main.threshold, 0);
assert.equal(sent.auto_water.main.target_moisture, 75);

// 4b. 浇水按节点分段：只改当前设备，其它植物与没有 UI 的字段原样回传
assert.deepEqual({ ...sent.auto_water.fern }, { threshold: 50 });
assert.equal(sent.auto_water.main.sensor_air_threshold, 15);

// 4c. 当前设备没有水泵（表单隐藏着）时，保存不能给它凭空造出一段浇水配置
vm.runInContext("state.currentDevice = 'aqua'", context);
assert.equal(await vm.runInContext('saveConfig()', context), true);
assert.deepEqual(Object.keys(sent.auto_water), ['main', 'fern']);
vm.runInContext("state.currentDevice = 'main'", context);

// 5. 数字框输入：打字过程中不打断（如先输入 "2" 或清空），合法值即时同步，失焦/保存时自动推开最小间距
element('cfg-water-threshold').value = '35';
element('cfg-water-target').value = '60';
vm.runInContext('initDualSlider()', context);

element('water-target-val').value = '';
element('water-target-val').dispatch('input');
assert.equal(element('water-target-val').value, ''); // 不抢写正在清空的输入框
assert.equal(element('cfg-water-target').value, '60');

element('water-target-val').value = '7';
element('water-target-val').dispatch('input');
assert.equal(element('water-target-val').value, '7'); // 输入 "72" 的第一位时不被强行改成 40

element('water-target-val').value = '72';
element('water-target-val').dispatch('input');
assert.equal(element('cfg-water-target').value, '72'); // 合法后立刻同步滑轨

// 未失焦直接点保存（模拟 Safari 点击按钮不先触发 blur）且值越过下限时自动推开
element('water-thresh-val').value = '80';
element('water-thresh-val').dispatch('input');
assert.equal(await vm.runInContext('saveConfig()', context), true);
assert.equal(sent.auto_water.main.threshold, 80);
assert.equal(sent.auto_water.main.target_moisture, 85);

// 5b. 季节调节：预览公式必须与 core/logic/season.py 一致（同一组用例）
const season = JSON.parse(fs.readFileSync(new URL('./season_cases.json', import.meta.url), 'utf8'));
for (const c of season.cases) {
    context.__case = { cfg: { ...season.base, ...c.cfg }, temp: c.temp };
    const r = vm.runInContext('seasonLines(__case.cfg, __case.temp)', context);
    assert.deepEqual([r.activity, r.threshold, r.target], c.expect, c.name);
}

// 5c. 预览跟着表单走；选植物类型只填表单；保存时夹紧、非法模式退回"不调节"
vm.runInContext(`loadedConfig = { auto_water: { main: { sensor_air_threshold: 15 } },
    watering_season: { main: { mean_temp: 9.8 } } }`, context);
element('cfg-water-threshold').value = '35';
element('cfg-water-target').value = '60';
vm.runInContext('fillSeasonForm({ season_mode: "auto" })', context);
assert.match(element('cfg-season-preview').innerText, /9\.8℃.*0%.*25%.*50%/);
assert.equal(element('cfg-season-preset').value, 'deciduous');
element('cfg-season-preset').value = 'evergreen';
vm.runInContext('applySeasonPreset()', context);
assert.match(element('cfg-season-preview').innerText, /30%.*55%/);
element('cfg-season-target-drop').value = '7';
vm.runInContext('updateSeasonPreview()', context);
assert.equal(element('cfg-season-preset').value, '');
element('cfg-season-mode').value = 'grow';
vm.runInContext('updateSeasonPreview()', context);
assert.match(element('cfg-season-preview').innerText, /若改为自动.*30%/);
assert.equal(element('cfg-season-drop-row').classList.contains('hidden'), true);
element('cfg-season-mode').value = 'rest';
element('cfg-season-target-drop').value = '900';
assert.equal(await vm.runInContext('saveConfig()', context), true);
assert.equal(sent.auto_water.main.season_mode, 'rest');
assert.equal(sent.auto_water.main.season_target_drop, 50);
element('cfg-season-mode').value = '0';
assert.equal(await vm.runInContext('saveConfig()', context), true);
assert.equal(sent.auto_water.main.season_mode, 'grow');

// 6. 检查 index.html 与 style.css 的关键跨浏览器回归约束
const html = fs.readFileSync(new URL('../index.html', import.meta.url), 'utf8');
assert.match(html, /<input[^>]+type="number"[^>]+id="water-thresh-val"/);
assert.match(html, /<input[^>]+type="number"[^>]+id="water-target-val"/);
// 用 onchange 的话，先冒泡的 input 会让预览把下拉框拨回旧类型，选了没反应
assert.match(html, /<select id="cfg-season-preset"[^>]+oninput="applySeasonPreset\(\)"/);
const css = fs.readFileSync(new URL('../style.css', import.meta.url), 'utf8');
assert.match(css, /::-moz-range-thumb/);
assert.match(css, /touch-action:\s*none/);
assert.doesNotMatch(css, /::-webkit-slider-thumb\s*,\s*[^\n]*::-moz-range-thumb/);

console.log('settings_slider_frontend tests passed');
