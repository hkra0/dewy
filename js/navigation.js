// 设备/标签页/历史子页的切换与 URL 同步。
import { state, STORAGE_KEY, WATER_KEY, getViewerKey, getWaterKey, nodeCaps } from './state.js';
import { setLang, t } from './i18n.js';
import { showToast } from './ui.js';
import { apiGet } from './api.js';
import { clearHistoryCache, loadHistoryData } from './history.js';
import { fetchImage } from './camera.js';
import { loadPhotoTimeline, stopTimelinePlay } from './timeline.js';
import { fetchAllData } from './refresh.js';

const VALID_TABS = new Set(['environment', 'system', 'history', 'settings']);

let _settingsMod = null;
let _settingsPromise = null;
function getSettingsMod() {
    if (_settingsMod) return Promise.resolve(_settingsMod);
    if (!_settingsPromise) {
        _settingsPromise = import('./settings.js')
            .then(m => { _settingsMod = m; return m; })
            .catch(err => { _settingsPromise = null; throw err; });
    }
    return _settingsPromise;
}

let _maintMod = null;
let _maintPromise = null;
function getMaintMod() {
    if (_maintMod) return Promise.resolve(_maintMod);
    if (!_maintPromise) {
        _maintPromise = import('./maintenance.js')
            .then(m => { _maintMod = m; return m; })
            .catch(err => { _maintPromise = null; throw err; });
    }
    return _maintPromise;
}

let _plugMod = null;
let _plugPromise = null;
function getPlugMod() {
    if (_plugMod) return Promise.resolve(_plugMod);
    if (!_plugPromise) {
        _plugPromise = import('./plug_debug.js')
            .then(m => { _plugMod = m; return m; })
            .catch(err => { _plugPromise = null; throw err; });
    }
    return _plugPromise;
}

function loadSettingsAndFetch(reqDev) {
    getSettingsMod().then(m => {
        if (state.currentTab === 'settings' && state.currentDevice === reqDev && hasSettingsTab(reqDev)) {
            m.fetchConfig();
        }
    }).catch(err => {
        console.error(err);
        if (state.currentTab === 'settings' && state.currentDevice === reqDev) {
            document.getElementById('settings-loading')?.classList.add('hidden');
            showToast(t('load_failed'), 'error');
        }
    });
}

function hasSystemTab(dev = state.currentDevice) {
    const nodeInfo = state.availableNodes[dev] || {};
    if (nodeInfo.type === 'local') return true;
    // 纯 MQTT 节点部署（无任何 local 节点）也应能查看树莓派系统状态（CPU/RAM/磁盘）
    const nodes = Object.values(state.availableNodes);
    return nodes.length > 0 && nodes.every(n => n.type !== 'local');
}

function hasSettingsTab(dev = state.currentDevice) {
    const caps = nodeCaps(dev);
    return (caps.pump || caps.light || caps.camera || caps.soil_calibration || caps.node_settings || caps.maintenance || caps.plug_maintenance) && !!getWaterKey();
}

function syncAdminDebugCards() {
    const caps = nodeCaps();
    const onSettings = state.currentTab === 'settings' && !!getWaterKey();
    if ((onSettings && caps.maintenance) || _maintMod) {
        getMaintMod()
            .then(m => m.refreshMaintenance())
            .catch(err => {
                console.error(err);
                if (state.currentTab === 'settings' && nodeCaps().maintenance) showToast(t('load_failed'), 'error');
            });
    } else {
        document.getElementById('cfg-maintenance-card')?.classList.add('hidden');
    }
    if ((onSettings && caps.plug_maintenance) || _plugMod) {
        getPlugMod()
            .then(m => m.refreshPlugDebug())
            .catch(err => {
                console.error(err);
                if (state.currentTab === 'settings' && nodeCaps().plug_maintenance) showToast(t('load_failed'), 'error');
            });
    } else {
        document.getElementById('cfg-plug-debug-card')?.classList.add('hidden');
    }
}

/** 取节点列表。
 *
 *  返回 { ok, reason, status }，由调用方（app.js）决定是进主界面还是停在
 *  加载层报错。这里刻意不自己弹 toast：首屏还没露出来，toast 会飘在一片
 *  空白上，而且用户此刻需要的是一个能重试的落点，不是一条会自己消失的提示。
 *
 *  reason 取值：
 *    'ok'           成功
 *    'no-key'       没有 viewer key —— 访客路径，不算错误
 *    'network'      fetch 直接失败：断网 / DNS / Worker 不可达
 *    'unauthorized' 404，密钥不匹配（Worker 对只读端点一律回 404）
 *    'pi'           5xx，Worker 通了但树莓派或隧道没通
 *    'http'         其它非 2xx
 */
export async function initNodes() {
    const wrapper = document.getElementById('device-select-wrapper');

    // 无密钥是被设计成"什么都不发生"的访客路径：不发注定 404 的请求，
    // 也不要留下 "Loading..." 这种"有东西没加载出来"的痕迹。
    if (!getViewerKey()) {
        if (wrapper) wrapper.classList.add('hidden');
        return { ok: false, reason: 'no-key' };
    }

    let res;
    try {
        res = await apiGet('/api/nodes');
    } catch (e) {
        // 已有有效节点列表时（如 saveConfigAndRefresh 期间偶发 502/断网），不要把设备切换器永久藏掉
        if (wrapper && Object.keys(state.availableNodes).length === 0) wrapper.classList.add('hidden');
        return { ok: false, reason: 'network' };
    }

    try {
        if (!res.ok) {
            if (wrapper && Object.keys(state.availableNodes).length === 0) wrapper.classList.add('hidden');
            const reason = res.status === 404 ? 'unauthorized' : (res.status >= 500 ? 'pi' : 'http');
            return { ok: false, reason, status: res.status };
        }
        state.availableNodes = await res.json();
        const select = document.getElementById('device-select');
        select.innerHTML = '';
        for (let node_id in state.availableNodes) {
            let opt = document.createElement('option');
            opt.value = node_id;
            opt.innerText = node_id;
            select.appendChild(opt);
        }
        if (state.availableNodes[state.currentDevice]) select.value = state.currentDevice;
        else if (Object.keys(state.availableNodes).length > 0) state.currentDevice = Object.keys(state.availableNodes)[0];

        if (wrapper) wrapper.classList.remove('hidden');
        return { ok: true, reason: 'ok' };
    } catch (e) {
        // 走到这里只剩 json() 解析失败：响应是 200 但不是 JSON，
        // 通常是中间有东西（门户、代理）把响应换掉了。
        if (wrapper && Object.keys(state.availableNodes).length === 0) wrapper.classList.add('hidden');
        return { ok: false, reason: 'http', status: res.status };
    }
}

export function updateURL() {
    let newPath = '/';
    if (state.currentTab === 'system') newPath = `/${state.currentDevice}/system`;
    else if (state.currentTab === 'history') newPath = `/${state.currentDevice}/history`;
    else if (state.currentTab === 'settings') newPath = `/${state.currentDevice}/settings`;
    else newPath = `/${state.currentDevice}`;
    history.pushState({ tab: state.currentTab, dev: state.currentDevice }, '', newPath);
}

/** 切换设备。
 *
 *  skipFetch 供启动路径使用：parseURLAndNavigate 里 switchDevice 与 switchTab
 *  会连着调用，若两边各自取一次数，首屏就会打两轮 /api/monitor，其中一轮还带
 *  live=true、白白让树莓派跑一次 rpicam。启动时由 app.js 统一取一次。
 */
export function switchDevice(dev, pushState = false, skipFetch = false) {
    const prevDev = state.currentDevice;
    const knownNodes = Object.keys(state.availableNodes);
    if (knownNodes.length > 0 && !state.availableNodes[dev]) {
        dev = knownNodes[0];
    }
    state.currentDevice = dev;
    const devSel = document.getElementById('device-select');
    if (devSel) devSel.value = dev;

    // 切换设备后历史缓存失效，并停止时间轴播放与旧配置轮询；
    // 同设备重算能力（如 saveConfigAndRefresh）不得中断刚排队的配置回报轮询。
    clearHistoryCache();
    stopTimelinePlay();
    if (dev !== prevDev) {
        _settingsMod?.stopConfigPolling?.();
        const cards = document.getElementById('dynamic-cards');
        if (cards) cards.innerHTML = '';
    }

    const caps = nodeCaps(dev);
    const hasSystem = hasSystemTab(dev);
    const hasPump = caps.pump;
    const hasSettings = hasSettingsTab(dev);

    const hasKey = !!getViewerKey();
    const hasCamera = caps.camera;
    // "照片"看 daily_photo 而不是 camera：关掉每日照片的开关，历史里的照片
    // 栏目也一起收起来——同一个开关既管拍、也管看（服务端已把 enabled
    // 叠进这个能力位）。实时画面不受影响，那个仍看 camera。
    const hasPhotos = hasKey && caps.daily_photo;

    if (hasSystem) document.getElementById('tab-system').classList.remove('hidden');
    else document.getElementById('tab-system').classList.add('hidden');

    if (hasSettings) document.getElementById('tab-settings').classList.remove('hidden');
    else document.getElementById('tab-settings').classList.add('hidden');

    if (hasPump) document.getElementById('hist-watering').classList.remove('hidden');
    else document.getElementById('hist-watering').classList.add('hidden');

    if (hasPhotos) document.getElementById('hist-photos').classList.remove('hidden');
    else document.getElementById('hist-photos').classList.add('hidden');

    // 切设备时立刻按新节点能力同步实时预览与手动浇水块，避免在 /api/monitor 返回前残留上一设备的画面/水泵按钮
    const cameraBlock = document.getElementById('camera-block');
    if (cameraBlock) cameraBlock.classList.toggle('hidden', !(hasKey && hasCamera));
    const waterBlock = document.getElementById('water-block');
    if (waterBlock) waterBlock.classList.toggle('hidden', !(!!getWaterKey() && hasPump));

    // 自动浇水卡：仅当当前节点拥有水泵时显示
    const waterCard = document.getElementById('cfg-water-card');
    if (waterCard) {
        if (hasPump) waterCard.classList.remove('hidden');
        else waterCard.classList.add('hidden');
    }

    // 补光灯卡：仅当当前节点拥有补光灯执行器时显示
    const lightCard = document.getElementById('cfg-light-card');
    if (lightCard) {
        if (caps.light) lightCard.classList.remove('hidden');
        else lightCard.classList.add('hidden');
    }

    // 没有相机就没有拍照设置可言，"重新拍摄"点了也必然失败
    if (hasCamera) document.getElementById('cfg-photo-card').classList.remove('hidden');
    else document.getElementById('cfg-photo-card').classList.add('hidden');

    // 补光开关要相机和灯**同时**在场：只有灯没相机时这个开关无从生效，
    // 只有相机没灯时它切了也没有灯可点。隐藏不影响保存——设置页提交的是
    // fetchConfig 填进来的原值，看不见的字段原样回传，不会被清成 false。
    if (hasCamera && caps.light) document.getElementById('cfg-photo-fill-light-row').classList.remove('hidden');
    else document.getElementById('cfg-photo-fill-light-row').classList.add('hidden');

    // 土壤自动校准卡：只看硬件有没有支持校准的传感器，不看 enabled 开关
    // 本身——这条规则已经在服务端 node_capabilities() 里定好了，这里只读。
    if (caps.soil_calibration) document.getElementById('cfg-calib-card').classList.remove('hidden');
    else document.getElementById('cfg-calib-card').classList.add('hidden');

    // 节点远程设置卡：当该节点声明了 settings_schema 时显示
    const nodeCard = document.getElementById('cfg-node-settings-card');
    if (nodeCard) {
        if (caps.node_settings) nodeCard.classList.remove('hidden');
        else nodeCard.classList.add('hidden');
    }

    // 若当前正在设置页，切换设备时重新拉取/刷新对应节点的设置表单
    if (state.currentTab === 'settings' && hasSettings && !skipFetch) {
        loadSettingsAndFetch(dev);
    }

    if ((state.currentTab === 'system' && !hasSystem) || (state.currentTab === 'settings' && !hasSettings)) {
        switchTab('environment', false, true);
    }

    if (state.currentHistType === 'watering' && !hasPump) {
        switchHistType('24h', true);
    }
    if (state.currentHistType === 'photos' && !hasPhotos) {
        switchHistType('24h', true);
    }

    syncAdminDebugCards();
    if (pushState) updateURL();
    if (!skipFetch) fetchAllData(false);
}

/** 设置页"保存配置"按钮的实际处理器。
 *
 *  保存本身在 settings.js，这里只多做一件事：**保存成功后重新取一次能力并
 *  重算显隐**。每日照片的开关会改变 `capabilities.daily_photo`，也就是"照片"
 *  子页签在不在——不重算的话，用户关掉开关、保存，页签要等到下次刷新页面
 *  才消失，看起来像没生效。
 *
 *  组合放在这里而不是 settings.js：显隐一直是本模块的职责，反过来让
 *  settings.js 去 import navigation.js 会造出一个新的循环引用
 *  （navigation → settings 这条边已经存在）。
 */
export async function saveConfigAndRefresh() {
    let settingsMod;
    try {
        settingsMod = await getSettingsMod();
    } catch (err) {
        console.error(err);
        showToast(t('load_failed'), 'error');
        return;
    }
    const saved = await settingsMod.saveConfig();
    if (!saved) return;
    await initNodes();
    switchDevice(state.currentDevice, false, true);
}

export function switchTab(tabName, pushState = true, skipFetch = false) {
    if (!VALID_TABS.has(tabName)) tabName = 'environment';
    const hasSystem = hasSystemTab();
    const hasSettings = hasSettingsTab();

    if (tabName === 'system' && !hasSystem) tabName = 'environment';
    if (tabName === 'settings' && !hasSettings) tabName = 'environment';

    if (tabName !== 'history') stopTimelinePlay();
    if (tabName !== 'settings') _settingsMod?.stopConfigPolling?.();

    state.currentTab = tabName;
    if (pushState) updateURL();

    // aria-current 与 .active 同步：视觉上的高亮对屏幕阅读器不存在，
    // 需要显式告诉它当前在哪个视图
    document.querySelectorAll('.nav-btn').forEach(btn => {
        btn.classList.remove('active');
        btn.removeAttribute('aria-current');
    });
    const activeTab = document.getElementById('tab-' + tabName);
    if (activeTab) {
        activeTab.classList.add('active');
        activeTab.setAttribute('aria-current', 'page');
    }

    document.getElementById('view-environment').classList.add('hidden');
    document.getElementById('view-system').classList.add('hidden');
    document.getElementById('view-history').classList.add('hidden');
    document.getElementById('view-settings').classList.add('hidden');

    document.getElementById('view-' + tabName).classList.remove('hidden');

    if (tabName === 'environment' && !skipFetch && nodeCaps().camera) fetchImage(false);
    if (tabName === 'history' && !skipFetch) loadHistoryData(false);
    if (tabName === 'settings' && hasSettings) loadSettingsAndFetch(state.currentDevice);
    syncAdminDebugCards();
}

export function switchHistType(type, skipFetch = false) {
    if (type !== 'photos') stopTimelinePlay();
    state.currentHistType = type;
    document.querySelectorAll('.sub-nav-btn').forEach(btn => btn.classList.remove('active'));
    const activeBtn = document.getElementById('hist-' + type);
    if (activeBtn) activeBtn.classList.add('active');

    if (type === 'watering') {
        document.getElementById('chart-container-wrapper').classList.add('hidden');
        document.getElementById('watering-log-wrapper').classList.remove('hidden');
        document.getElementById('photo-timeline-wrapper').classList.add('hidden');
    } else if (type === 'photos') {
        document.getElementById('chart-container-wrapper').classList.add('hidden');
        document.getElementById('watering-log-wrapper').classList.add('hidden');
        document.getElementById('photo-timeline-wrapper').classList.remove('hidden');
    } else {
        document.getElementById('chart-container-wrapper').classList.remove('hidden');
        document.getElementById('watering-log-wrapper').classList.add('hidden');
        document.getElementById('photo-timeline-wrapper').classList.add('hidden');
    }
    if (!skipFetch && state.currentTab === 'history') {
        if (type === 'photos') {
            loadPhotoTimeline(false);
        } else {
            loadHistoryData(false);
        }
    }
}

/** 魔法链接：把密钥与语言偏好从 URL 收进 localStorage，然后把 URL 擦干净。
 *
 *  **密钥一律用片段**：`https://…/#key=xxx&water_key=yyy`
 *
 *  片段不随请求上行，所以密钥不会进 Cloudflare 的边缘访问日志，也不会出现在
 *  发往第三方 CDN/字体服务的 Referer 里。query 形式（?key=）两处都会泄漏，
 *  而 replaceState 只能擦掉地址栏，擦不掉已经写下的日志。
 *  仍然接受 ?key=，否则已经分享出去的旧链接会全部失效；但不要再用它生成新链接。
 *
 *  `lang` 不是机密，`?lang=zh` 与 `#lang=zh` 都行。它是界面语言的唯一覆盖入口——
 *  刻意不做界面控件，理由见 i18n.js。发一次链接即长期生效。
 *
 *  本函数必须在 applyTranslations() 之前调用（app.js 里就是这个顺序），
 *  这样语言在首屏渲染前就定下来了，不需要任何重绘。
 *
 *  返回是否消费到了参数，供 initMagicLinkNav 判断要不要重载。
 */
export function checkMagicLink() {
    const fromHash = new URLSearchParams(window.location.hash.replace(/^#/, ''));
    const fromQuery = new URLSearchParams(window.location.search);
    const pick = (name) => fromHash.get(name) || fromQuery.get(name);

    let updated = false;
    const viewer = pick('key');
    const water = pick('water_key');
    const lang = pick('lang');
    if (viewer) { try { localStorage.setItem(STORAGE_KEY, viewer); } catch {} updated = true; }
    if (water) { try { localStorage.setItem(WATER_KEY, water); } catch {} updated = true; }
    // 即使 lang 与当前值相同（setLang 返回 false），也要把 URL 擦掉，
    // 否则参数会一直挂在地址栏上
    if (lang) { setLang(lang); updated = true; }

    // pathname 不含 search 也不含 hash，一次擦掉两者
    if (updated) window.history.replaceState({}, document.title, window.location.pathname);
    return updated;
}

/** 片段变化时重新消费魔法链接。
 *
 *  只改 hash 的导航**不会重新加载文档**，window.onload 也就不会再触发——
 *  用户已经开着页面时再点一条 `#key=` 链接，会什么都不发生。密钥挪进片段后
 *  这条路径才出现，query 形式不受影响（换 query 一定是整页导航）。
 *
 *  消费完直接 reload：此时参数已经落进 localStorage、URL 也擦干净了，
 *  重载会以新密钥走一遍正常启动流程，不必在这里复刻一遍初始化。
 *  replaceState 不触发 hashchange，所以不会自我循环。
 */
export function initMagicLinkNav() {
    window.addEventListener('hashchange', () => {
        if (checkMagicLink()) window.location.reload();
    });
}

export function parseURL() {
    const pathParts = window.location.pathname.split('/').filter(p => p);
    const knownNodes = Object.keys(state.availableNodes);
    let dev = state.availableNodes[state.currentDevice]
        ? state.currentDevice
        : (knownNodes[0] || 'main');
    let tab = 'environment';
    if (pathParts.length > 0) {
        if (['system', 'history', 'settings'].includes(pathParts[0])) { tab = pathParts[0]; }
        else {
            dev = pathParts[0];
            if (pathParts.length > 1) tab = pathParts[1];
        }
    }
    if (!VALID_TABS.has(tab)) tab = 'environment';
    if (knownNodes.length > 0 && !state.availableNodes[dev]) dev = knownNodes[0];
    return { dev, tab };
}

/** 启动时按地址栏定位视图。两个 switch 都不取数——
 *  取数由 app.js 在导航就位后统一发起一次。 */
export function parseURLAndNavigate() {
    const { dev, tab } = parseURL();
    switchDevice(dev, false, true);
    switchTab(tab, false, true);
}

/** 浏览器前进/后退。updateURL() 在 pushState，没人监听 popstate 的话
 *  就是地址栏变了、界面不变。 */
export function initHistoryNav() {
    window.addEventListener('popstate', () => {
        const { dev, tab } = parseURL();
        // 先切设备（不拉数）再切视图（校验新设备能力、设置页拉一次配置），最后统一拉数，
        // 避免新旧设备各触发一轮重复请求。
        switchDevice(dev, false, true);
        switchTab(tab, false, true);
        fetchAllData(false);
    });
}
