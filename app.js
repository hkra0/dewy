// dewy 前端入口。
//
// 以 ES 模块加载（index.html 里是 <script type="module" src="/app.js">）。
// 模块作用域不是全局作用域，而 index.html 与 dashboard.js 生成的 HTML 里
// 用了 onclick="xxx()" 这类内联处理器——它们只认 window 上的函数，
// 所以下面必须把用到的函数显式挂到 window，缺一个就是运行时报错。
//
// 管理端模块（settings / maintenance / plug_debug）按需动态导入，
// 只读访客不会在首屏下载约 50KB 的配置与远程刷机代码。
// 新增内联处理器时记得同步这里。

import { applyTranslations, t } from './js/i18n.js';
import {
    initNodes,
    switchTab,
    switchDevice,
    switchHistType,
    checkMagicLink,
    initMagicLinkNav,
    saveConfigAndRefresh,
    parseURLAndNavigate,
    initHistoryNav,
} from './js/navigation.js';
import { triggerWatering, toggleLight, toggleSoilView, toggleFeeding, initFeedingCardControls } from './js/dashboard.js';
import { fetchHDImage, closeHD, initModalDismiss } from './js/camera.js';
import { initKeyboardActivation, showToast } from './js/ui.js';
import {
    toggleTimelinePlay,
    seekTimeline,
    navTimeline,
    setTimelineSpeed,
    exportTimelineGIF,
    openExportModal,
    closeExportModal,
    onExportFormatChange,
    submitExport,
    downloadLatestExport,
    resetExportForm,
    initExportModalDismiss,
    viewFullPhoto,
} from './js/timeline.js';
import { fetchAllData } from './js/refresh.js';

let _settingsMod = null;
let _settingsPromise = null;
function loadSettings() {
    if (_settingsMod) return Promise.resolve(_settingsMod);
    if (!_settingsPromise) {
        _settingsPromise = import('./js/settings.js')
            .then(m => { _settingsMod = m; return m; })
            .catch(err => { _settingsPromise = null; throw err; });
    }
    return _settingsPromise;
}
function callSettings(fnName, ...args) {
    if (_settingsMod) return _settingsMod[fnName](...args);
    return loadSettings()
        .then(m => m[fnName](...args))
        .catch(err => { console.error(err); showToast(t('load_failed'), 'error'); });
}

let _maintMod = null;
let _maintPromise = null;
function callMaint(fnName, ...args) {
    if (_maintMod) return _maintMod[fnName](...args);
    if (!_maintPromise) {
        _maintPromise = import('./js/maintenance.js')
            .then(m => { _maintMod = m; return m; })
            .catch(err => { _maintPromise = null; throw err; });
    }
    return _maintPromise
        .then(m => m[fnName](...args))
        .catch(err => { console.error(err); showToast(t('load_failed'), 'error'); });
}

let _plugMod = null;
let _plugPromise = null;
function callPlug(fnName, ...args) {
    if (_plugMod) return _plugMod[fnName](...args);
    if (!_plugPromise) {
        _plugPromise = import('./js/plug_debug.js')
            .then(m => { _plugMod = m; return m; })
            .catch(err => { _plugPromise = null; throw err; });
    }
    return _plugPromise
        .then(m => m[fnName](...args))
        .catch(err => { console.error(err); showToast(t('load_failed'), 'error'); });
}

// —— 供 index.html 的内联事件处理器调用 ——
Object.assign(window, {
    uploadFirmware: () => callMaint('uploadFirmware'),
    refreshMaintenance: () => callMaint('refreshMaintenance'),
    refreshPlugDebug: () => callPlug('refreshPlugDebug'),
    plugReadGpio: () => callPlug('plugReadGpio'),
    plugPulseGpio: (pin, high) => callPlug('plugPulseGpio', pin, high),
    plugSavePins: () => callPlug('plugSavePins'),
    plugAction: (op) => callPlug('plugAction', op),
    uploadPlugFirmware: () => callPlug('uploadPlugFirmware'),
    switchTab,
    switchDevice,
    switchHistType,
    toggleLightMode: () => callSettings('toggleLightMode'),
    toggleSettingsGroup: (switchId, groupId) => callSettings('toggleSettingsGroup', switchId, groupId),
    saveConfigAndRefresh,   // 保存 + 重算显隐（见 navigation.js），不是裸的 saveConfig
    retakeTodayPhoto: () => callSettings('retakeTodayPhoto'),
    togglePumpEmergencyStop: () => callSettings('togglePumpEmergencyStop'),
    updateSeasonPreview: () => callSettings('updateSeasonPreview'),
    applySeasonPreset: () => callSettings('applySeasonPreset'),
    triggerWatering,
    toggleLight,          // 由 dashboard.js 生成的卡片 HTML 内联调用
    toggleFeeding,        // 点击鱼缸喂食卡片记录喂食 / 撤销当日喂食或跳过
    toggleSoilView,       // 点击土壤湿度卡片翻转百分比/原始 ADC
    fetchAllData,
    fetchHDImage,
    closeHD,
    toggleTimelinePlay,
    seekTimeline,
    navTimeline,
    setTimelineSpeed,
    exportTimelineGIF,
    openExportModal,
    closeExportModal,
    onExportFormatChange,
    submitExport,
    downloadLatestExport,
    resetExportForm,
    viewFullPhoto,
});

const REFRESH_INTERVAL_MS = 30000;

// initNodes 的失败原因 → 文案。别在这里把它们合并成一句"加载失败"：
// 这四种情况要做的事完全不同（等网络 / 看树莓派 / 换链接 / 报 bug），
// 用户唯一能从界面上得到的线索就是这句话。
const BOOT_ERROR_KEYS = {
    network: 'boot_err_network',
    pi: 'boot_err_pi',
    unauthorized: 'boot_err_key',
    http: 'boot_err_http',
};

/** 拆掉首屏加载层，露出主界面。 */
function revealApp() {
    document.getElementById('app-boot')?.remove();
    document.getElementById('app-root')?.classList.remove('hidden');
}

/** 把加载层切到报错态：停下转圈、给出人话、给一个能点的出口。 */
function showBootError(result) {
    const boot = document.getElementById('app-boot');
    if (!boot) { revealApp(); return; }

    boot.classList.add('is-error');
    document.getElementById('boot-spinner').classList.add('hidden');

    const textEl = document.getElementById('boot-text');
    // 去掉 data-i18n：这句是运行时算出来的，留着的话下一次
    // applyTranslations() 会把它改回 "加载中..."。
    textEl.removeAttribute('data-i18n');
    textEl.innerText = t(BOOT_ERROR_KEYS[result.reason] || 'boot_err_http', { status: result.status ?? '' });

    document.getElementById('boot-actions').classList.remove('hidden');
}

/** 收起报错态，回到转圈。重试前调用。 */
function showBootLoading() {
    const boot = document.getElementById('app-boot');
    if (!boot) return;
    boot.classList.remove('is-error');
    document.getElementById('boot-spinner').classList.remove('hidden');
    document.getElementById('boot-actions').classList.add('hidden');
    document.getElementById('boot-text').innerText = t('booting');
}

let entered = false;

/** 进主界面。重试与"仍然进入"都可能走到这里，所以要防重入——
 *  否则轮询定时器会被装第二次。 */
function enterApp() {
    if (entered) return;
    entered = true;

    // parseURLAndNavigate 只摆好视图、不取数，首屏的唯一一轮请求在下面发出。
    // 两边都取的话首屏会打两轮 /api/monitor，且其中一轮带 live=true，
    // 等于每次打开页面都让树莓派多跑一次 rpicam。
    parseURLAndNavigate();
    revealApp();

    initHistoryNav();
    initKeyboardActivation();
    initFeedingCardControls();
    initModalDismiss();
    initExportModalDismiss();
    let lastRefreshAt = Date.now();
    const doRefresh = (forceLive) => {
        lastRefreshAt = Date.now();
        return fetchAllData(forceLive);
    };
    doRefresh(true);

    // 页面不可见时不轮询，省流量也省树莓派的电；切回前台且超过一个周期时立即补刷一次
    setInterval(() => {
        if (document.visibilityState === 'visible') {
            doRefresh(false);
        }
    }, REFRESH_INTERVAL_MS);

    document.addEventListener('visibilitychange', () => {
        if (document.visibilityState === 'visible' && Date.now() - lastRefreshAt >= REFRESH_INTERVAL_MS) {
            doRefresh(false);
        }
    });
}

/** 取节点列表，成功就进界面，失败就停在加载层上报错。
 *
 *  节点列表决定哪些标签页与卡片存在，拿到之前渲染主界面只会先给用户看一份
 *  错的、随后被改写的界面；而树莓派连不上时，那份界面还会是空的——
 *  与其让用户对着空壳猜发生了什么，不如把原因写在加载层上。 */
async function boot() {
    let result;
    try {
        result = await initNodes();
    } catch (e) {
        // initNodes 自己已经兜住了网络与解析错误，这里只是最后一道保险，
        // 免得任何意外把页面永远钉在转圈上。
        result = { ok: false, reason: 'network' };
    }

    // 无密钥的访客本来就看不到设备列表，这是设计好的路径，不是故障。
    if (result.ok || result.reason === 'no-key') enterApp();
    else showBootError(result);
}

function startApp() {
    checkMagicLink();
    applyTranslations();

    // 必须在 boot() 之外装：密钥失效时用户停在报错层上，此时点一条新的
    // `#key=` 链接（只改 hash、不重载文档）得靠这个监听器才会生效——
    // 而报错文案让用户去做的正是这件事。
    initMagicLinkNav();

    document.getElementById('boot-retry-btn').onclick = () => { showBootLoading(); boot(); };
    document.getElementById('boot-skip-btn').onclick = () => enterApp();

    boot();
}

// 不等 window.onload（会被慢/被墙的 Google Fonts 阻塞几十秒），DOM 就绪立即启动。
if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', startApp, { once: true });
} else {
    startApp();
}
