// Run with: node tests/aqua_frontend.mjs
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';

const elements = new Map();
function element(id) {
    if (!elements.has(id)) elements.set(id, {
        value: '7', checked: false, innerText: 'Save', innerHTML: '', style: {},
        classList: { add() {}, remove() {}, toggle() {} },
    });
    return elements.get(id);
}
let sent;
const context = vm.createContext({
    console, setTimeout() {}, clearTimeout() {},
    navigator: { language: 'en' }, localStorage: { getItem() {}, setItem() {} },
    document: { getElementById: element },
    state: { currentDevice: 'tank', currentHistType: '24h', availableNodes: { tank: { settings_schema: {
        enabled: { type: 'boolean' }, mode: { type: 'select', options: ['daily', 'temperature_accumulation'] },
        rate: { type: 'number' }, name: { type: 'text' },
    } } } },
    getWaterKey: () => 'fixture', getViewerKey: () => 'fixture', nodeCaps: () => ({}),
    showToast() {}, switchHistType() {},
    escapeHtml: value => String(value).replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('"', '&quot;'),
    apiWaterPost: async (path, body) => { sent = body; return { ok: true, json: async () => ({}) }; },
});
function load(path) {
    const source = fs.readFileSync(new URL('../' + path, import.meta.url), 'utf8')
        .replace(/^import .*;\r?$/gm, '').replace(/^export \{.*\};\r?$/gm, '').replace(/\bexport /g, '');
    vm.runInContext(source, context, { filename: path });
}
load('js/i18n.js'); load('js/ui.js'); load('js/metrics.js'); load('js/settings.js'); load('js/dashboard.js');
context.showToast = () => {};   // ui.js 的真实实现要操作 DOM，测试里只需要它的 fmtNum / escapeHtml
element('cfg-ns-enabled').checked = true;
element('cfg-ns-mode').value = 'temperature_accumulation';
element('cfg-ns-rate').value = '2.25'; element('cfg-ns-name').value = 'Tank';
vm.runInContext('loadedConfig = { node_settings: { tank: { hidden_parameter: 9 } } }', context);
assert.equal(await vm.runInContext('saveConfig()', context), true);
assert.equal(sent.node_settings.tank.enabled, true);
assert.equal(sent.node_settings.tank.mode, 'temperature_accumulation');
assert.equal(sent.node_settings.tank.rate, 2.25);
assert.equal(sent.node_settings.tank.hidden_parameter, 9);

for (const lang of ['en', 'zh']) {
    vm.runInContext(`setLang('${lang}')`, context);
    context.fixture = { water_temp: null, water_temp_valid: false, feeding_state: 'probe_fault',
        fed: 0, feeding_score: 54, next_prompt_date: 20270101, data_version: 2, received_at: 1,
        alarms: [{ kind: 'high', acknowledged: true, silenced: true }] };
    vm.runInContext('renderDynamicCards(fixture, {})', context);
    const html = element('dynamic-cards').innerHTML;
    assert.match(html, /<progress class="feeding-progress feeding-progress--muted" value="54" max="100" aria-label="[^"]*54%">/);
    assert.doesNotMatch(html, /2027-01-01/);
    assert.doesNotMatch(html, /data version|received at|feeding score|feeding progress|feeding_probe_fault|alarm_high/);
    assert.match(html, lang === 'zh' ? /探头异常/ : /Probe unavailable/);
    assert.match(html, lang === 'zh' ? /已确认/ : /Acknowledged/);
}
context.fixture = { fed: 1, fed_time: '07:30' };
vm.runInContext('renderDynamicCards(fixture, {})', context);
assert.match(element('dynamic-cards').innerHTML, /已喂食/);

// 正常状态与主节点卡片同一精度、同样简洁：一位小数，无样本年龄，已喂食只显示时刻且无进度条
const day = offset => {
    const d = new Date(); d.setDate(d.getDate() - offset);
    return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
};
context.fixture = { water_temp: 18.9375, water_temp_valid: true, water_temp_age: 1, time_valid: true,
    temperature: 19.86675, humidity: 61.38166, pressure: 969.3318, alarms: [],
    feeding_state: 'fed', fed: 1, fed_time: `${day(0)} 07:54`, next_prompt_date: 20261027,
    feeding_mode: 'temperature_accumulation', feeding_progress: null, feeding_next: null };
vm.runInContext('renderDynamicCards(fixture, {})', context);
{
    const html = element('dynamic-cards').innerHTML;
    for (const v of ['18.9 ℃', '19.9 ℃', '61.4 %', '969.3 hPa']) assert.ok(html.includes(v), v);
    assert.doesNotMatch(html, /18\.93|61\.38|969\.33|样本年龄|20261027|今日|今天|<progress|feeding progress/);
    assert.match(html, />已喂食</);
    assert.match(html, /<div class="card-subtitle">07:54<\/div>/);
}

// 土壤卡的下次浇水与喂食卡同一写法：按日历日算，只留短词，含义在悬停提示里
{
    const soilSubtitle = days => {
        context.fixture = { soil_moisture: 69.6 };
        context.globals = { watering_forecast: { [vm.runInContext('state.currentDevice', context)]: days } };
        vm.runInContext('renderDynamicCards(fixture, globals)', context);
        return element('dynamic-cards').innerHTML.match(/<div class="card-subtitle" title="预计下次浇水">([^<]*)<\/div>/)?.[1];
    };
    const now = new Date();
    const atNoon = offset => (new Date(now.getFullYear(), now.getMonth(), now.getDate() + offset, 12) - now) / 86400000;
    assert.equal(soilSubtitle(0), '~今天');
    assert.equal(soilSubtitle(atNoon(1)), '~明天');
    assert.equal(soilSubtitle(atNoon(2)), '~后天');
    assert.equal(soilSubtitle(atNoon(5)), '~5 天后');
    assert.equal(soilSubtitle(undefined), undefined);
}

// 积温模式：未到提醒时极简显示——主值"暂不用喂"，副行仅极简预计时间，底部 3px 细进度条无赘词
context.fixture = { feeding_state: 'waiting', fed: 0, fed_time: `${day(3)} 08:10`,
    feeding_mode: 'temperature_accumulation', feeding_score: 60, feeding_threshold: 120,
    feeding_progress: 50, feeding_next: { days: 1, date: '2026-12-19', time: '07:00', estimated: true } };
vm.runInContext('renderDynamicCards(fixture, {})', context);
{
    const html = element('dynamic-cards').innerHTML;
    assert.match(html, />暂不用喂</);
    assert.match(html, /<div class="card-subtitle">~明天<\/div>/);
    assert.match(html, /<progress class="feeding-progress" value="50" max="100" aria-label="进度 50%"><\/progress>/);
    assert.doesNotMatch(html, /上次|feeding progress|feeding mode/);
}
// 满格待次日评估时去掉估算波浪号；固定间隔每日模式不画进度条、直接显示时刻
context.fixture = { feeding_state: 'waiting', fed: 0, feeding_mode: 'temperature_accumulation',
    feeding_progress: 100, feeding_next: { days: 1, date: '2026-12-19', time: '07:00', estimated: false } };
vm.runInContext('renderDynamicCards(fixture, {})', context);
assert.match(element('dynamic-cards').innerHTML, /<div class="card-subtitle">明天<\/div>/);

context.fixture = { feeding_state: 'waiting', fed: 0, feeding_mode: 'temperature_accumulation',
    feeding_progress: 25, feeding_next: { days: 3, date: '2026-12-21', time: '07:00', estimated: true } };
vm.runInContext('renderDynamicCards(fixture, {})', context);
assert.match(element('dynamic-cards').innerHTML, /<div class="card-subtitle">~3 天后<\/div>/);

vm.runInContext("setLang('en')", context);
vm.runInContext('renderDynamicCards(fixture, {})', context);
assert.match(element('dynamic-cards').innerHTML, /<div class="card-subtitle">~in 3d<\/div>/);
vm.runInContext("setLang('zh')", context);

context.fixture = { feeding_state: 'waiting', fed: 0, feeding_mode: 'daily', feeding_score: 80,
    feeding_progress: null, feeding_next: { days: 0, date: '2026-12-18', time: '07:00', estimated: false } };
vm.runInContext('renderDynamicCards(fixture, {})', context);
{
    const html = element('dynamic-cards').innerHTML;
    assert.match(html, /<div class="card-subtitle">07:00<\/div>/);
    assert.doesNotMatch(html, /<progress/);
}

context.fixture = { feeding_state: 'due', fed: 0, fed_time: `${day(1)} 08:10`,
    feeding_mode: 'temperature_accumulation', feeding_progress: 100 };
vm.runInContext('renderDynamicCards(fixture, {})', context);
{
    const html = element('dynamic-cards').innerHTML;
    assert.match(html, /该喂食了[\s\S]*<div class="card-subtitle">昨天<\/div>/);
    assert.match(html, /<progress class="feeding-progress feeding-progress--due" value="100" max="100"/);
    assert.doesNotMatch(html, /上次/);
}
// 节点设置按 schema 元数据分组：每组一张卡片、同 row 排一行、条件项带 show_if、高级项折叠
{
    const acc = { feeding_mode: 'temperature_accumulation' };
    const html = vm.runInContext('renderNodeSettings', context)({
        temp_alarm_low: { type: 'number', unit: '℃', group: 'alarm', row: 'alarm_range' },
        temp_alarm_high: { type: 'number', unit: '℃', group: 'alarm', row: 'alarm_range' },
        feeding_mode: { type: 'select', options: ['daily', 'temperature_accumulation'], group: 'feeding' },
        feed_threshold: { type: 'number', group: 'feeding', show_if: acc },
        feed_rate_1: { type: 'number', unit: '/h', group: 'feeding', show_if: acc, advanced: true },
    }, { temp_alarm_low: 10, temp_alarm_high: 30, feeding_mode: 'daily' }, 'tank 设置');
    assert.equal((html.match(/class="card full-width form-card"/g) || []).length, 2);
    assert.match(html, /水温报警[\s\S]*报警范围[\s\S]*value="10"[\s\S]*~[\s\S]*value="30"/);
    assert.match(html, /喂食提醒[\s\S]*按固定天数在提醒时段内提醒/);
    assert.match(html, /data-show-if="\{&quot;feeding_mode&quot;:&quot;temperature_accumulation&quot;\}"/);
    assert.match(html, /<details class="form-advanced"><summary>高级<\/summary>[\s\S]*cfg-ns-feed_rate_1/);
    assert.equal((html.match(/id="node-config-status"/g) || []).length, 1);
    // 没有 group 的旧 schema：一张卡片，标题用节点名
    const legacy = vm.runInContext('renderNodeSettings', context)(
        { feed_reset_hour: { type: 'number', label: 'cfg_feed_reset_hour' } }, {}, 'tank 设置');
    assert.match(legacy, /tank 设置[\s\S]*每日喂食重置时刻/);
}
// 预设：组卡片顶部一个下拉框；选中只填表单；表单对不上任何预设时显示"自定义"；速率旁显示折算周期
{
    const presets = {
        koi: { group: 'feeding', values: { feeding_mode: 'temperature_accumulation', feed_rate_1: 1.5, skip_cycle: false } },
        heated: { group: 'feeding', values: { feeding_mode: 'daily' } },
    };
    const html = vm.runInContext('renderNodeSettings', context)({
        feeding_mode: { type: 'select', options: ['daily', 'temperature_accumulation'], group: 'feeding' },
        feed_threshold: { type: 'number', group: 'feeding' },
        feed_rate_1: { type: 'number', unit: '/h', group: 'feeding', rate_toward: 'feed_threshold' },
    }, {}, 'tank 设置', presets);
    assert.match(html, /预设[\s\S]*data-preset-group="feeding"[\s\S]*自定义[\s\S]*koi[\s\S]*cfg-ns-feeding_mode/);
    assert.match(html, /data-rate-of="cfg-ns-feed_rate_1" data-rate-toward="cfg-ns-feed_threshold"/);
    assert.doesNotMatch(html, /id="cfg-ns-(koi|heated)/);
    // 主区域有提醒间隔一览（速率常收在"高级"里，换预设要看得出变化）
    assert.match(html, /提醒间隔[\s\S]*ns-period-list[\s\S]*data-rate-of="cfg-ns-feed_rate_1"/);   // 下拉框不能被 saveConfig 当成设置项

    element('cfg-ns-feeding_mode').value = 'daily';
    element('cfg-ns-feed_rate_1').value = '9';
    const skip = element('cfg-ns-skip_cycle'); skip.type = 'checkbox'; skip.checked = true;
    vm.runInContext('applyNodeSettingsPreset', context)({ dataset: { presetGroup: 'feeding' }, value: 'koi' }, presets);
    assert.equal(element('cfg-ns-feeding_mode').value, 'temperature_accumulation');
    assert.equal(element('cfg-ns-feed_rate_1').value, '1.5');
    assert.equal(skip.checked, false);
    // 别的控件的 change 不能误触发预设
    vm.runInContext('applyNodeSettingsPreset', context)({ dataset: {}, value: 'heated' }, presets);
    assert.equal(element('cfg-ns-feeding_mode').value, 'temperature_accumulation');

    // 下拉框跟随表单
    context.state.availableNodes.tank.settings_presets = presets;
    element('cfg-ns-feed_threshold').value = '100';
    const sel = { dataset: { presetGroup: 'feeding' }, id: 'cfg-nsp-feeding', value: '' };
    const desc = { textContent: '' }, period = { dataset: { rateOf: 'cfg-ns-feed_rate_1', rateToward: 'cfg-ns-feed_threshold' }, textContent: '' };
    const root = { querySelector: () => desc,
        querySelectorAll: q => q === '[data-preset-group]' ? [sel] : q === '[data-rate-of]' ? [period] : [] };
    const refresh = () => vm.runInContext('applyNodeSettingsVisibility', context)(root);
    refresh();
    assert.equal(sel.value, 'koi');
    assert.equal(period.textContent, '≈ 每 3 天');
    element('cfg-ns-feed_rate_1').value = '5';
    refresh();
    assert.equal(sel.value, '');
    assert.match(desc.textContent, /手动调整/);
    assert.equal(period.textContent, '≈ 每 20 小时');
    element('cfg-ns-feeding_mode').value = 'daily';
    refresh();
    assert.equal(sel.value, 'heated');

    // 真实浏览器的顺序：先 input 再 change。input 不能把下拉框按旧表单拨回旧预设
    element('cfg-ns-feeding_mode').value = 'temperature_accumulation';
    element('cfg-ns-feed_rate_1').value = '5';
    refresh();
    assert.equal(sel.value, '');
    sel.value = 'koi';
    const onEvent = vm.runInContext('onNodeSettingsEvent', context);
    onEvent({ type: 'input', target: sel }, root, presets);
    onEvent({ type: 'change', target: sel }, root, presets);
    assert.equal(sel.value, 'koi');
    assert.equal(element('cfg-ns-feed_rate_1').value, '1.5');

    const fmt = vm.runInContext('formatPeriod', context);
    assert.equal(fmt(0, 100), '不提醒');
    assert.equal(fmt(2.25, 100), '≈ 每 2 天');
    assert.equal(fmt(0.75, 100), '≈ 每 5.5 天');
}

// 喂食卡片交互：有 water key 且节点支持 feeding 时，点击可记录喂食、点击可撤销当日已喂食/跳过
{
    let lastReq = null;
    const toasts = [];
    context.nodeCaps = () => ({ feeding: true });
    context.showToast = (msg, type) => toasts.push({ msg, type });
    context.setTimeout = (fn) => fn();

    // 1. 该喂食了 -> 可点击记录，也可长按/右键跳过（仅悬停 title 提示，不占卡片内行数）
    context.fixture = { feeding_state: 'due', fed: 0, feeding_score: 100, feeding_threshold: 100 };
    vm.runInContext('renderDynamicCards(fixture, {})', context);
    let html = element('dynamic-cards').innerHTML;
    assert.match(html, /id="feeding-card"/);
    assert.match(html, /data-feeding-action="feed"/);
    assert.match(html, /data-feeding-can-skip="1"/);
    assert.match(html, /title="点击记录 · 长按\/右键跳过"/);
    assert.doesNotMatch(html, /card-hint/);

    element('feeding-card').dataset = { feedingAction: 'feed', feedingStatus: 'due', feedingCanSkip: '1' };
    context.apiWaterPost = async (path, body) => {
        lastReq = { path, body };
        return {
            ok: true,
            json: async () => ({
                status: 'success',
                confirmed: true,
                snapshot: { feeding_state: 'fed', fed: 1, fed_time: `${day(0)} 08:30`, feeding_score: 0 },
            }),
        };
    };
    await vm.runInContext('toggleFeeding()', context);
    assert.equal(lastReq.path, '/api/feeding');
    assert.equal(lastReq.body.node_id, 'tank');
    assert.equal(lastReq.body.action, 'feed');
    assert.equal(toasts.at(-1).msg, '已记录喂食');
    html = element('dynamic-cards').innerHTML;
    assert.match(html, />已喂食</);
    assert.match(html, /data-feeding-action="undo"/);
    assert.match(html, /title="点击撤销"/);

    // 1b. 该喂食了 -> 长按/右键触发跳过
    context.fixture = { feeding_state: 'due', fed: 0, feeding_score: 100, feeding_threshold: 100 };
    vm.runInContext('renderDynamicCards(fixture, {})', context);
    element('feeding-card').dataset = { feedingAction: 'feed', feedingStatus: 'due', feedingCanSkip: '1' };
    context.apiWaterPost = async (path, body) => {
        lastReq = { path, body };
        return {
            ok: true,
            json: async () => ({
                status: 'success',
                confirmed: true,
                snapshot: { feeding_state: 'skipped', fed: 0, skipped: 1, feeding_score: 100 },
            }),
        };
    };
    await vm.runInContext("toggleFeeding('skip')", context);
    assert.equal(lastReq.path, '/api/feeding');
    assert.equal(lastReq.body.node_id, 'tank');
    assert.equal(lastReq.body.action, 'skip');
    assert.equal(toasts.at(-1).msg, '已跳过今日喂食');

    // 1c. 暂不用喂 -> 只可记录喂食，不可跳过
    context.fixture = { feeding_state: 'waiting', fed: 0, feeding_score: 50, feeding_threshold: 100 };
    vm.runInContext('renderDynamicCards(fixture, {})', context);
    html = element('dynamic-cards').innerHTML;
    assert.match(html, /data-feeding-can-skip="0"/);
    assert.match(html, /title="点击记录喂食"/);

    // 2. 已跳过 -> 点击撤销
    context.fixture = { feeding_state: 'skipped', fed: 0, skipped: 1, feeding_score: 100, feeding_threshold: 100 };
    vm.runInContext('renderDynamicCards(fixture, {})', context);
    html = element('dynamic-cards').innerHTML;
    assert.match(html, /data-feeding-action="undo"/);
    assert.match(html, /title="点击撤销"/);

    element('feeding-card').dataset = { feedingAction: 'undo', feedingStatus: 'skipped', feedingCanSkip: '0' };
    context.apiWaterPost = async (path, body) => {
        lastReq = { path, body };
        return {
            ok: true,
            json: async () => ({
                status: 'success',
                confirmed: true,
                snapshot: { feeding_state: 'due', fed: 0, skipped: 0, feeding_score: 100 },
            }),
        };
    };
    await vm.runInContext('toggleFeeding()', context);
    assert.equal(lastReq.path, '/api/feeding');
    assert.equal(lastReq.body.node_id, 'tank');
    assert.equal(lastReq.body.action, 'undo');
    assert.equal(toasts.at(-1).msg, '已撤销跳过记录');
    assert.match(element('dynamic-cards').innerHTML, /该喂食了/);

    // 3. 节点离线 / 仅 viewer key -> 不可点击
    context.fixture = { feeding_state: 'due', stale: true, fed: 0 };
    vm.runInContext('renderDynamicCards(fixture, {})', context);
    assert.doesNotMatch(element('dynamic-cards').innerHTML, /id="feeding-card"/);

    context.getWaterKey = () => '';
    context.fixture = { feeding_state: 'due', fed: 0 };
    vm.runInContext('renderDynamicCards(fixture, {})', context);
    assert.doesNotMatch(element('dynamic-cards').innerHTML, /id="feeding-card"/);

    // 4. 多顿模式卡片副标题 + 不应把 meals_* 渲染成额外指标卡片 + 条件预设排在提醒模式下方
    context.fixture = { feeding_state: 'waiting', fed: 1, meals_fed: 1, meals_skipped: 0, meals_target: 3, next_meal_time: '14:00' };
    vm.runInContext('renderDynamicCards(fixture, {})', context);
    assert.match(element('dynamic-cards').innerHTML, /<div class="card-subtitle">1\/3 · 14:00<\/div>/);
    assert.doesNotMatch(element('dynamic-cards').innerHTML, /meals fed|meals skipped|meals target|<progress/);

    const condPresets = {
        koi: { group: 'feeding', show_if: { feeding_mode: 'temperature_accumulation' }, values: { feeding_mode: 'temperature_accumulation' } },
    };
    const placed = vm.runInContext('renderNodeSettings', context)({
        feeding_mode: { type: 'select', options: ['daily', 'temperature_accumulation'], group: 'feeding' },
        feed_interval_days: { type: 'number', group: 'feeding', show_if: { feeding_mode: 'daily' } },
    }, { feeding_mode: 'daily', feed_interval_days: 2 }, 'tank 设置', condPresets);
    assert.ok(placed.indexOf('cfg-ns-feeding_mode') < placed.indexOf('data-preset-group="feeding"'));
    assert.match(placed, /data-show-if="\{&quot;feeding_mode&quot;:&quot;temperature_accumulation&quot;\}"[\s\S]*data-preset-group="feeding"/);
}

// 系统视图：2×2 逻辑分组结构（供电+温度 / 内存+存储）与 fetchSensorData 渲染
{
    const indexHtml = fs.readFileSync(new URL('../index.html', import.meta.url), 'utf8');
    const sysMatch = indexHtml.match(/<div[^>]*id="view-system"[^>]*>([\s\S]*?)<\/div>\s*\n\s*<!-- History View -->/);
    assert.ok(sysMatch, 'view-system section exists');
    const sysHtml = sysMatch[1];
    assert.doesNotMatch(sysHtml, /\bfull-width\b/, '2x2 system cards must not span full-width');
    const ids = ['power-status', 'sys-temp', 'sys-ram', 'sys-disk'].map(id => sysHtml.indexOf(`id="${id}"`));
    assert.ok(ids.every(i => i >= 0), 'all 4 system cards present');
    assert.deepEqual(ids, [...ids].sort((a, b) => a - b), 'logical 2x2 order: power, cpu temp, ram, disk');

    context.getViewerKey = () => 'viewer';
    context.state.currentDevice = 'main';
    context.apiGet = async () => ({
        ok: true,
        status: 200,
        json: async () => ({
            timestamp: 1700000000,
            nodes: { main: { voltage: 4.124, current: -2.4 } },
            system_health: { cpu_temperature: 29.5, ram_usage_percent: 41.4, disk_usage_percent: 11.1 },
        }),
    });
    await vm.runInContext('fetchSensorData()', context);
    assert.equal(element('power-voltage').textContent, '4.12 V');
    assert.equal(element('power-current').textContent, '-2 mA');
    assert.equal(element('sys-temp').innerText, '29.5 ℃');
    assert.equal(element('sys-ram').innerText, '41.4 %');
    assert.equal(element('sys-disk').innerText, '11.1 %');

    context.apiGet = async () => ({
        ok: true,
        status: 200,
        json: async () => ({
            timestamp: 1700000000,
            nodes: { main: { voltage: 4.1, current: 150.2 } },
            system_health: { cpu_temperature: 30, ram_usage_percent: 40, disk_usage_percent: 12 },
        }),
    });
    await vm.runInContext('fetchSensorData()', context);
    assert.equal(element('power-voltage').textContent, '4.1 V');
    assert.equal(element('power-current').textContent, '+150 mA');

    context.apiGet = async () => ({
        ok: true,
        status: 200,
        json: async () => ({
            timestamp: 1700000000,
            nodes: { main: { voltage: null, current: null } },
            system_health: { cpu_temperature: 30, ram_usage_percent: 40, disk_usage_percent: 12 },
        }),
    });
    await vm.runInContext('fetchSensorData()', context);
    assert.equal(element('power-voltage').textContent, '-- V');
    assert.equal(element('power-current').textContent, '-- mA');
}
console.log('PASS: boolean/select serialization, retained settings, bilingual status, metadata filtering, legacy card, presets, feeding click/undo, system 2x2');
