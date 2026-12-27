import { t, tf } from './i18n.js';
import { showToast, escapeHtml } from './ui.js';
import { getWaterKey, state } from './state.js';
import { apiWater, apiWaterPost } from './api.js';
import { loadPhotoTimeline, invalidatePhotoTimeline } from './timeline.js';

let dualSliderInitialized = false;
let loadedConfig = {};
let wateringSafety = {};
let configLoadFailed = false;

let configPollGeneration = 0;
let configFetchGen = 0;
let saveBtnResetTimer = null;

function clearSaveBtnResetTimer() {
    if (saveBtnResetTimer !== null) {
        clearTimeout(saveBtnResetTimer);
        saveBtnResetTimer = null;
    }
}

/** 离开设置页或切换设备时取消尚未触发的远端配置回报轮询。 */
export function stopConfigPolling() {
    configPollGeneration++;
}
function renderNodeConfigStatus(statuses = {}) {
    const el = document.getElementById('node-config-status');
    if (!el) return;
    const report = statuses[state.currentDevice] || { status: 'pending' };
    el.textContent = t('node_config_' + report.status) + (report.error ? `: ${report.error}` : '');
    el.title = report.actual ? JSON.stringify(report.actual, null, 2) : '';
}
async function pollNodeConfigStatus(generation, attempts = 0) {
    if (generation !== configPollGeneration || !getWaterKey()) return;
    if (state.currentTab && state.currentTab !== 'settings') return;
    try {
        const res = await apiWater('/api/config');
        if (!res.ok) return;
        const data = await res.json();
        if (generation !== configPollGeneration || (state.currentTab && state.currentTab !== 'settings')) return;
        renderNodeConfigStatus(data.node_config_status);
        const status = data.node_config_status?.[state.currentDevice]?.status;
        if (status === 'pending' && attempts < 19) {
            setTimeout(() => pollNodeConfigStatus(generation, attempts + 1), 1500);
        }
    } catch (error) { console.error(error); }
}

/** 当前设备的自动浇水配置段。每个有水泵的节点各有一段（auto_water.<node>）。 */
function currentWaterConfig() {
    return (loadedConfig.auto_water || {})[state.currentDevice] || {};
}

// 各类植物的季节参数起点。只是常识性的初值：具体降多少合适取决于盆土与探头位置，
// 所以存的都是相对量，不碰用户自己调好的主滑块。生长温度低于休眠温度 = 夏季休眠。
const SEASON_PRESETS = {
    deciduous: { grow: 18, rest: 10, threshold: 10, target: 10 },
    evergreen: { grow: 20, rest: 12, threshold: 5, target: 5 },
    succulent: { grow: 20, rest: 10, threshold: 15, target: 15 },
    summer_dormant: { grow: 22, rest: 30, threshold: 10, target: 10 },
};
const SEASON_INPUTS = {
    grow: 'cfg-season-grow-temp', rest: 'cfg-season-rest-temp',
    threshold: 'cfg-season-threshold-drop', target: 'cfg-season-target-drop',
};

/** core/logic/season.py 的 current_activity() + lines() 的镜像，只供保存前的实时预览；
 *  真正浇水用的是服务端那份。两边由 tests/season_cases.json 同一组用例钉住。 */
export function seasonLines(cfg, meanTemp) {
    let active = 1;
    if (cfg.season_mode === 'rest') active = 0;
    else if (cfg.season_mode === 'auto' && meanTemp != null) {
        const span = cfg.season_grow_temp - cfg.season_rest_temp;
        active = span === 0 ? (meanTemp >= cfg.season_grow_temp ? 1 : 0)
            : Math.min(1, Math.max(0, (meanTemp - cfg.season_rest_temp) / span));
    }
    const { threshold, target_moisture: target } = cfg;
    if (active >= 1) return { activity: 1, threshold, target };
    const floor = Math.min(threshold, cfg.sensor_air_threshold ?? 15);
    const low = Math.max(floor, threshold - (1 - active) * cfg.season_threshold_drop);
    const high = Math.max(Math.min(target, low + 5), target - (1 - active) * cfg.season_target_drop);
    return { activity: active, threshold: Math.round(low * 10) / 10, target: Math.round(high * 10) / 10 };
}

/** 从表单读出季节参数，保存与预览共用，两处的取值与夹紧规则才不会跑偏。 */
function readSeasonForm() {
    const num = (id, min, max, fallback) => {
        const v = parseFloat(document.getElementById(id).value);
        return Number.isFinite(v) ? Math.min(max, Math.max(min, v)) : fallback;
    };
    const mode = document.getElementById('cfg-season-mode').value;
    return {
        season_mode: ['auto', 'rest'].includes(mode) ? mode : 'grow',
        season_grow_temp: num(SEASON_INPUTS.grow, -10, 45, 18),
        season_rest_temp: num(SEASON_INPUTS.rest, -10, 45, 10),
        season_threshold_drop: num(SEASON_INPUTS.threshold, 0, 50, 10),
        season_target_drop: num(SEASON_INPUTS.target, 0, 50, 10),
    };
}

/** 重算"现在实际会用哪两条线"，并收起当前模式用不到的输入框。
 *  不调节时也给出"若选自动会是多少"，用户可以先观察一阵再决定要不要打开。 */
export function updateSeasonPreview() {
    const form = readSeasonForm();
    const mode = form.season_mode;
    document.getElementById('cfg-season-preset-row').classList.toggle('hidden', mode !== 'auto');
    document.getElementById('cfg-season-temp-row').classList.toggle('hidden', mode !== 'auto');
    document.getElementById('cfg-season-drop-row').classList.toggle('hidden', mode === 'grow');

    const match = Object.keys(SEASON_PRESETS).find(id =>
        Object.entries(SEASON_INPUTS).every(([k, input]) =>
            parseFloat(document.getElementById(input).value) === SEASON_PRESETS[id][k]));
    document.getElementById('cfg-season-preset').value = match || '';

    const mean = (loadedConfig.watering_season || {})[state.currentDevice]?.mean_temp ?? null;
    const lines = seasonLines({
        ...currentWaterConfig(), ...form,
        season_mode: mode === 'grow' ? 'auto' : mode,
        threshold: parseFloat(document.getElementById('cfg-water-threshold').value) || 0,
        target_moisture: parseFloat(document.getElementById('cfg-water-target').value) || 0,
    }, mean);
    const key = mode === 'rest' ? 'season_now_rest'
        : mean == null ? (mode === 'auto' ? 'season_no_temp' : 'season_off') : `season_now_${mode}`;
    document.getElementById('cfg-season-preview').innerText = t(key)
        .replace('{temp}', mean ?? '--')
        .replace('{activity}', Math.round(lines.activity * 100))
        .replace('{low}', Math.round(lines.threshold))
        .replace('{high}', Math.round(lines.target));
}

/** 选中植物类型：只填表单，保存后才生效。 */
export function applySeasonPreset() {
    const preset = SEASON_PRESETS[document.getElementById('cfg-season-preset').value];
    if (!preset) return;
    for (const [k, input] of Object.entries(SEASON_INPUTS)) document.getElementById(input).value = preset[k];
    updateSeasonPreview();
    showToast(t('preset_applied'), 'success');
}

function fillSeasonForm(water) {
    const select = document.getElementById('cfg-season-preset');
    select.innerHTML = ['', ...Object.keys(SEASON_PRESETS)].map(id =>
        `<option value="${id}">${escapeHtml(t(id ? 'season_type_' + id : 'preset_custom'))}</option>`).join('');
    document.getElementById('cfg-season-mode').value = water.season_mode ?? 'grow';
    document.getElementById(SEASON_INPUTS.grow).value = water.season_grow_temp ?? 18;
    document.getElementById(SEASON_INPUTS.rest).value = water.season_rest_temp ?? 10;
    document.getElementById(SEASON_INPUTS.threshold).value = water.season_threshold_drop ?? 10;
    document.getElementById(SEASON_INPUTS.target).value = water.season_target_drop ?? 10;
    updateSeasonPreview();
}

function resetWateringSafetyUI() {
    wateringSafety = {};
    const label = document.getElementById('pump-safety-status');
    const btn = document.getElementById('pump-emergency-btn');
    const banner = document.getElementById('pump-safety-banner');
    const bannerAction = document.getElementById('pump-safety-banner-action');
    if (btn) {
        btn.classList.remove('is-active');
        btn.classList.remove('is-sensor-locked');
        btn.setAttribute('aria-pressed', 'false');
        btn.setAttribute('aria-label', t('pump_emergency_stop'));
        btn.title = t('pump_emergency_stop');
        btn.disabled = false;
    }
    if (label) label.innerText = t('pump_safety_loading');
    if (banner) banner.classList.add('hidden');
    if (bannerAction) bannerAction.disabled = true;
}

function renderWateringSafety(status = {}) {
    wateringSafety = status;
    const manual = status.manual_stop === true;
    const sensor = status.sensor_interlock === true;
    const label = document.getElementById('pump-safety-status');
    const btn = document.getElementById('pump-emergency-btn');
    const banner = document.getElementById('pump-safety-banner');
    const bannerText = document.getElementById('pump-safety-banner-text');
    const bannerAction = document.getElementById('pump-safety-banner-action');
    const needed = currentWaterConfig().sensor_recovery_samples ?? 3;

    if (btn) {
        btn.classList.toggle('is-active', manual);
        btn.classList.toggle('is-sensor-locked', sensor);
        btn.setAttribute('aria-pressed', manual ? 'true' : 'false');
        btn.setAttribute('aria-label', t(manual ? 'pump_emergency_release' : 'pump_emergency_stop'));
        btn.disabled = false;
    }

    let statusText = '';
    if (manual && sensor) statusText = t('pump_both_locked');
    else if (manual) statusText = t('pump_manual_stopped');
    else if (sensor) statusText = t('pump_sensor_locked', {
        count: status.recovery_count ?? 0, needed,
    });
    else statusText = t('pump_ready');

    if (label) label.innerText = statusText;
    if (btn) btn.title = statusText;

    if (banner) {
        if (manual || sensor) {
            banner.classList.remove('hidden');
            banner.classList.toggle('is-sensor-only', !manual && sensor);
            if (bannerText) bannerText.innerText = statusText;
            if (bannerAction) {
                // 人工急停允许用户主动解除；传感器联锁由硬件读数回稳后自动清除
                if (manual) {
                    bannerAction.style.display = '';
                    bannerAction.innerText = t('pump_emergency_release');
                    bannerAction.disabled = false;
                } else {
                    bannerAction.style.display = 'none';
                }
            }
        } else {
            banner.classList.add('hidden');
        }
    }
}

export async function togglePumpEmergencyStop() {
    if (!getWaterKey()) return;
    const reqDev = state.currentDevice;
    const btn = document.getElementById('pump-emergency-btn');
    const bannerAction = document.getElementById('pump-safety-banner-action');
    const active = wateringSafety.manual_stop !== true;
    if (btn) btn.disabled = true;
    if (bannerAction) bannerAction.disabled = true;
    try {
        const res = await apiWaterPost('/api/water/emergency-stop', {
            active,
            node_id: reqDev,
        });
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const data = await res.json();
        if (state.currentDevice === reqDev) {
            renderWateringSafety(data.watering_safety || {});
        }
        if (active && data.watering_safety?.pump_off_sent === false) {
            showToast(t('pump_off_fail'), 'error');
        } else {
            showToast(t(active ? 'pump_stop_set' : 'pump_stop_released'), 'success');
        }
    } catch (e) {
        console.error(e);
        if (state.currentDevice === reqDev) {
            if (btn) btn.disabled = false;
            if (bannerAction) bannerAction.disabled = false;
        }
        showToast(t('pump_stop_fail'), 'error');
    }
}

let commitDualSlider = null;

const DUAL_SLIDER_MIN_GAP = 5;

function clampInt(val, min, max) {
    return Math.min(max, Math.max(min, Math.round(val)));
}

function initDualSlider() {
    const threshInput = document.getElementById('cfg-water-threshold');
    const targetInput = document.getElementById('cfg-water-target');
    const threshNum = document.getElementById('water-thresh-val');
    const targetNum = document.getElementById('water-target-val');
    const group = document.getElementById('cfg-water-group');
    const container = group?.querySelector?.('.dual-slider-container');
    if (!threshInput || !targetInput || !container) return;

    function syncDisplay(minVal, maxVal, { skipNum } = {}) {
        threshInput.value = String(minVal);
        targetInput.value = String(maxVal);
        threshInput.setAttribute?.('aria-valuetext', `${minVal}%`);
        targetInput.setAttribute?.('aria-valuetext', `${maxVal}%`);
        if (threshNum && skipNum !== 'threshold') {
            if ('value' in threshNum && threshNum.tagName === 'INPUT') threshNum.value = String(minVal);
            else threshNum.innerText = String(minVal);
        }
        if (targetNum && skipNum !== 'target') {
            if ('value' in targetNum && targetNum.tagName === 'INPUT') targetNum.value = String(maxVal);
            else targetNum.innerText = String(maxVal);
        }
        container.style.setProperty('--track-fill-start', minVal + '%');
        container.style.setProperty('--track-fill-end', maxVal + '%');
        container.style.setProperty('--slider-min-ratio', String(minVal / 100));
        container.style.setProperty('--slider-max-ratio', String(maxVal / 100));
        // 两头都靠近右端时把下限旋钮抬到上层，避免视觉遮挡
        threshInput.style.zIndex = minVal > 50 ? '3' : '2';
        updateSeasonPreview();      // 拖动滑块不触发 input 事件，得在这里带上
    }

    function applyRangeUpdate(source) {
        let minVal = clampInt(parseFloat(threshInput.value), 0, 100);
        let maxVal = clampInt(parseFloat(targetInput.value), 0, 100);
        if (!Number.isFinite(minVal)) minVal = 35;
        if (!Number.isFinite(maxVal)) maxVal = 60;

        if (maxVal - minVal < DUAL_SLIDER_MIN_GAP) {
            if (source === 'threshold') {
                minVal = Math.max(0, maxVal - DUAL_SLIDER_MIN_GAP);
                if (maxVal - minVal < DUAL_SLIDER_MIN_GAP) maxVal = minVal + DUAL_SLIDER_MIN_GAP;
            } else {
                maxVal = Math.min(100, minVal + DUAL_SLIDER_MIN_GAP);
                if (maxVal - minVal < DUAL_SLIDER_MIN_GAP) minVal = maxVal - DUAL_SLIDER_MIN_GAP;
            }
        }
        syncDisplay(minVal, maxVal);
    }

    function applyNumericInput(which, commit) {
        const inputEl = which === 'threshold' ? threshNum : targetNum;
        if (!inputEl) return;
        const parsed = parseFloat(inputEl.value);
        let minVal = clampInt(parseFloat(threshInput.value), 0, 100);
        let maxVal = clampInt(parseFloat(targetInput.value), 0, 100);
        if (!Number.isFinite(minVal)) minVal = 35;
        if (!Number.isFinite(maxVal)) maxVal = 60;

        if (!Number.isFinite(parsed)) {
            if (commit) syncDisplay(minVal, maxVal);
            return;
        }
        if (!commit) {
            // 输入中不粗暴改写用户正在敲的数字；仅当值合法且满足最小间距时即时同步滑轨
            if (which === 'threshold' && parsed >= 0 && parsed <= maxVal - DUAL_SLIDER_MIN_GAP) {
                syncDisplay(Math.round(parsed), maxVal, { skipNum: 'threshold' });
            } else if (which === 'target' && parsed <= 100 && parsed >= minVal + DUAL_SLIDER_MIN_GAP) {
                syncDisplay(minVal, Math.round(parsed), { skipNum: 'target' });
            }
            return;
        }
        // 失焦/回车提交时钳制范围，若跨过另一端则顺带推开，不把用户刚输入的值悄悄弹回
        if (which === 'threshold') {
            minVal = clampInt(parsed, 0, 100 - DUAL_SLIDER_MIN_GAP);
            if (maxVal - minVal < DUAL_SLIDER_MIN_GAP) maxVal = minVal + DUAL_SLIDER_MIN_GAP;
        } else {
            maxVal = clampInt(parsed, DUAL_SLIDER_MIN_GAP, 100);
            if (maxVal - minVal < DUAL_SLIDER_MIN_GAP) minVal = maxVal - DUAL_SLIDER_MIN_GAP;
        }
        syncDisplay(minVal, maxVal);
    }

    if (!dualSliderInitialized) {
        threshInput.addEventListener('input', () => applyRangeUpdate('threshold'));
        targetInput.addEventListener('input', () => applyRangeUpdate('target'));

        const bindNumInput = (el, which) => {
            if (!el || el.tagName !== 'INPUT') return;
            el.addEventListener('input', () => applyNumericInput(which, false));
            el.addEventListener('change', () => applyNumericInput(which, true));
            el.addEventListener('blur', () => applyNumericInput(which, true));
            el.addEventListener('keydown', (e) => {
                if (e.key === 'Enter' && !e.isComposing) {
                    applyNumericInput(which, true);
                    el.blur?.();
                }
            });
        };
        bindNumInput(threshNum, 'threshold');
        bindNumInput(targetNum, 'target');

        commitDualSlider = () => {
            if (threshNum?.tagName === 'INPUT' && threshNum.value !== threshInput.value) {
                applyNumericInput('threshold', true);
            }
            if (targetNum?.tagName === 'INPUT' && targetNum.value !== targetInput.value) {
                applyNumericInput('target', true);
            }
        };

        // 统一由容器接管指针/触摸拖拽与轨道点选，解决 Safari/iOS WebKit 及 Firefox 拖不动的问题
        let activeHandle = null;
        let activePointerId = null;

        function valueFromClientX(clientX) {
            const rect = container.getBoundingClientRect();
            const thumbSize = parseFloat(
                typeof getComputedStyle === 'function'
                    ? getComputedStyle(container).getPropertyValue('--slider-thumb-size')
                    : ''
            ) || 20;
            const usable = rect.width - thumbSize;
            const ratio = usable > 0
                ? (clientX - (rect.left + thumbSize / 2)) / usable
                : (rect.width > 0 ? (clientX - rect.left) / rect.width : 0);
            return clampInt(ratio * 100, 0, 100);
        }

        function setHandleValue(handle, val) {
            const targetEl = handle === 'threshold' ? threshInput : targetInput;
            targetEl.value = String(val);
            applyRangeUpdate(handle);
        }

        container.addEventListener('pointerdown', (e) => {
            if (e.pointerType === 'mouse' && e.button !== 0) return;
            e.preventDefault();
            const val = valueFromClientX(e.clientX);
            const minVal = parseInt(threshInput.value, 10);
            const maxVal = parseInt(targetInput.value, 10);
            const dMin = Math.abs(val - minVal);
            const dMax = Math.abs(val - maxVal);
            activeHandle = (dMin < dMax || (dMin === dMax && val <= minVal)) ? 'threshold' : 'target';
            activePointerId = e.pointerId;
            container.setPointerCapture?.(e.pointerId);
            const activeEl = activeHandle === 'threshold' ? threshInput : targetInput;
            const otherEl = activeHandle === 'threshold' ? targetInput : threshInput;
            activeEl.classList.add('is-active');
            otherEl.classList.remove('is-active');
            activeEl.focus?.({ preventScroll: true });
            setHandleValue(activeHandle, val);
        });

        container.addEventListener('pointermove', (e) => {
            if (!activeHandle || e.pointerId !== activePointerId) return;
            setHandleValue(activeHandle, valueFromClientX(e.clientX));
        });

        const endDrag = (e) => {
            if (!activeHandle || (e.pointerId !== undefined && e.pointerId !== activePointerId)) return;
            if (activePointerId !== null && container.hasPointerCapture?.(activePointerId)) {
                container.releasePointerCapture(activePointerId);
            }
            threshInput.classList.remove('is-active');
            targetInput.classList.remove('is-active');
            activeHandle = null;
            activePointerId = null;
        };
        container.addEventListener('pointerup', endDrag);
        container.addEventListener('pointercancel', endDrag);

        dualSliderInitialized = true;
    }
    applyRangeUpdate('threshold');
}

export function toggleLightMode() {
    const mode = document.getElementById('cfg-light-mode').value;
    if (mode === 'fixed') {
        document.getElementById('cfg-light-fixed-group').classList.remove('hidden');
        document.getElementById('cfg-light-sun-group').classList.add('hidden');
    } else {
        document.getElementById('cfg-light-fixed-group').classList.add('hidden');
        document.getElementById('cfg-light-sun-group').classList.remove('hidden');
    }
}

/** 通用："开关关闭时收起对应的子设置区"，设置页四张卡（自动浇水、补光灯、
 *  每日照片、土壤自动校准）共用这一个函数，不再各写一份。
 *
 *  switchId 是开关 checkbox 的 id，groupId 是随开关状态一起显隐的容器 id。
 *  本地即时反馈，不等保存。关掉时收起是因为这些设置此时都不会被对应的
 *  后台逻辑用到——展开徒增噪音，也容易让人以为改了就立刻生效（尤其"重新
 *  拍摄"：拍出来的照片会落进一个同样被隐藏的时间轴，等于拍了看不到）。
 *  隐藏不影响保存：saveConfig 读的是 DOM 里的当前值，隐藏元素的 value/checked
 *  照样存在，提交时原样回传。
 *
 *  HTML 里直接以 onchange="toggleSettingsGroup('cfg-xxx-enabled','cfg-xxx-group')"
 *  调用；新增一张带开关的设置卡时，照此接一行即可，不需要再写专用函数。
 */
export function toggleSettingsGroup(switchId, groupId) {
    const on = document.getElementById(switchId).checked;
    document.getElementById(groupId).classList.toggle('hidden', !on);
}

/** 设置页数据未就绪前的占位卡与实际内容之间切换。
 *
 *  两者是兄弟节点而不是"内容上盖一层遮罩"：盖遮罩的话，字段在遮罩后面已经
 *  被上一次的值（或空值）填好，用户在加载的一瞬间会看到一闪而过的旧内容。
 *  直接不渲染内容区，就没有这个问题——参见 index.html 里 #settings-content
 *  用 display:contents，只为整体显隐、不参与网格布局。
 */
function showSettingsLoading(loading) {
    document.getElementById('settings-loading').classList.toggle('hidden', !loading);
    document.getElementById('settings-content').classList.toggle('hidden', loading);
}

export async function fetchConfig() {
    const gen = ++configFetchGen;
    const reqDev = state.currentDevice;
    configLoadFailed = true;
    clearSaveBtnResetTimer();
    const saveBtn = document.getElementById('save-cfg-btn');
    if (saveBtn) {
        saveBtn.innerText = t('save_cfg');
        saveBtn.disabled = true;
    }
    // 切换设备时立即清空上一设备的安全联锁态，防止配置加载失败时把旧节点急停态串到新节点并反转开关方向
    resetWateringSafetyUI();
    showSettingsLoading(true);
    try {
        const res = await apiWater('/api/config');
        if (gen !== configFetchGen || state.currentDevice !== reqDev) return;

        // 设置页只对持有浇水密钥的人可见，所以这里的失败不是访客路径——
        // 多半是密钥失效或树莓派掉线，必须让用户看见。
        // 不检查 res.ok 的话，403 会静默返回，留下一屏空输入框。
        if (!res.ok) { showToast(t('fail_load_cfg'), 'error'); return; }

        const data = await res.json();
        if (gen !== configFetchGen || state.currentDevice !== reqDev) return;
        if (data.error) { showToast(t('fail_load_cfg'), 'error'); return; }

        loadedConfig = data;
        configLoadFailed = false;
        if (saveBtn) saveBtn.disabled = false;
        // 自动浇水与补光灯一样按节点分段，表单只展示当前设备那一段；
        // 当前设备没有水泵时整张卡片是隐藏的，保存时也不会写这一段。
        const water = currentWaterConfig();
        document.getElementById('cfg-water-enabled').checked = water.enabled === true;
        document.getElementById('cfg-water-threshold').value = water.threshold ?? 65;
        document.getElementById('cfg-water-target').value = water.target_moisture ?? 85;
        document.getElementById('cfg-water-duration').value = water.duration ?? 0.5;
        document.getElementById('cfg-water-pulse-interval').value = water.pulse_interval ?? 60;
        document.getElementById('cfg-water-max-pulses').value = water.max_pulses ?? 10;
        document.getElementById('cfg-water-min-interval').value = water.min_interval_hours ?? 12;
        document.getElementById('cfg-water-start-hour').value = water.start_hour ?? 6;
        document.getElementById('cfg-water-end-hour').value = water.end_hour ?? 20;
        renderWateringSafety((data.watering_safety || {})[state.currentDevice] || {});
        
        initDualSlider();
        fillSeasonForm(water);
        // 补光灯按节点分段（auto_light.<node>），表单只展示当前设备那一段。
        // 当前设备没有灯时整张卡片是隐藏的（navigation.js 看 caps.light），
        // 保存时也不会写这一段——见 saveConfig。
        const light = (data.auto_light || {})[state.currentDevice] || {};
        document.getElementById('cfg-light-enabled').checked = light.enabled !== false;
        document.getElementById('cfg-light-mode').value = light.mode || 'fixed';
        document.getElementById('cfg-light-on').value = light.on_time || '07:30';
        document.getElementById('cfg-light-off').value = light.off_time || '21:30';
        document.getElementById('cfg-light-on-offset').value = light.sun_on_offset ?? 0;
        document.getElementById('cfg-light-off-offset').value = light.sun_off_offset ?? 0;
        document.getElementById('cfg-light-lat').value = light.lat ?? "";
        document.getElementById('cfg-light-lng').value = light.lng ?? "";
        const effective = (data.effective_light_times || {})[state.currentDevice];
        document.getElementById('cfg-light-effective-times').innerText =
            effective ? t('currently_scheduled', { on: effective.on, off: effective.off }) : '';

        // 两个段都可能来自旧版本配置文件，取不到时用后端默认值兜底。
        // 补光在 camera 段而不是 daily_photo 段：它对所有拍摄路径生效。
        const photo = data.daily_photo || {};
        const cam = data.camera || {};
        document.getElementById('cfg-photo-fill-light').checked = cam.fill_light !== false;
        document.getElementById('cfg-photo-enabled').checked = photo.enabled !== false;
        document.getElementById('cfg-photo-hour').value = photo.hour ?? 12;

        // 同样可能来自旧版本配置文件（这段设置是后加的），取不到时用后端默认值兜底。
        // max_drift_ratio 后端存的是 0-1 的比率，界面按百分比展示更直观。
        const calib = data.soil_calibration || {};
        document.getElementById('cfg-calib-enabled').checked = calib.enabled !== false;
        document.getElementById('cfg-calib-window-days').value = calib.window_days ?? 30;
        document.getElementById('cfg-calib-max-drift').value = Math.round((calib.max_drift_ratio ?? 0.15) * 100);

        // 远程节点动态设置：按 schema 元数据分组成卡片，见 renderNodeSettings
        const dev = state.currentDevice;
        const nodeInfo = state.availableNodes[dev] || {};
        const schema = nodeInfo.settings_schema;
        const nodeCards = document.getElementById('cfg-node-settings-card');
        if (nodeCards) {
            if (schema && Object.keys(schema).length > 0) {
                const currentVals = (data.node_settings && data.node_settings[dev]) || {};
                nodeCards.innerHTML = renderNodeSettings(schema, currentVals, `${nodeInfo.description || dev} ${t('settings')}`,
                    nodeInfo.settings_presets || {});
                // 赋值而不是 addEventListener：fetchConfig 每次切设备都会跑，不能叠监听器
                // input 也要接：数字框的 change 要等失焦才触发，换算周期与预设匹配要跟着输入实时变
                const onEvent = e => onNodeSettingsEvent(e, nodeCards, nodeInfo.settings_presets || {});
                nodeCards.onchange = onEvent;
                nodeCards.oninput = onEvent;
                applyNodeSettingsVisibility(nodeCards);
                renderNodeConfigStatus(data.node_config_status);
            } else {
                nodeCards.innerHTML = '';
            }
        }

        toggleLightMode();
        toggleSettingsGroup('cfg-water-enabled', 'cfg-water-group');
        toggleSettingsGroup('cfg-light-enabled', 'cfg-light-group');
        toggleSettingsGroup('cfg-photo-enabled', 'cfg-photo-daily-group');
        toggleSettingsGroup('cfg-calib-enabled', 'cfg-calib-group');
    } catch (e) {
        if (gen !== configFetchGen || state.currentDevice !== reqDev) return;
        console.error(e);
        showToast(t('fail_load_cfg'), 'error');
    } finally {
        // 无论成功、失败还是抛异常都要收起占位卡——错误已经用 toast 说明了，
        // 不该让用户永远停在转圈上。仅最新一轮请求有权切换加载态。
        if (gen === configFetchGen) showSettingsLoading(false);
    }
}

// —— 节点远程设置的渲染 ——
//
// 字段由 hardware_config 的 settings_schema 声明，前端不认识具体业务，
// 只认这几个可选的展示元数据（都不写时退化成"一项一行、一张卡片"）：
//   group    同组的字段放在同一张卡片里，标题取 i18n 的 cfg_group_<group>
//   row      同一 row 的字段排在一行（如报警下限~上限），行标题取 cfg_row_<row>，
//            行下说明取 cfg_row_<row>_hint
//   show_if  {字段: 值}，条件全部满足才显示（如积温参数只在积温模式下出现）
//   advanced 收进卡片底部默认折叠的"高级"区
//   rate_toward  "<字段>"：本值是朝该字段累积的每小时速率，旁边显示折算周期（≈ 每 2 天）
// 藏起来的输入框照样留在 DOM 里，saveConfig 按 id 读取、原样回传。
//
// 另有节点级的 settings_presets：{id: {group, values}}，在对应组的卡片顶部渲染成
// 一个下拉框。选中只是把 values 填进表单，保存仍走"保存配置"；下拉框本身不带
// cfg-ns- 前缀，不会被当成设置项回传。表单与任何预设都对不上时显示"自定义"。

function nodeControl(key, meta, val) {
    const id = `cfg-ns-${escapeHtml(key)}`;
    if (meta.type === 'boolean') return `<input type="checkbox" id="${id}" ${val === true ? 'checked' : ''}>`;
    if (meta.type === 'select') {
        return `<select id="${id}" class="form-select">${(meta.options || []).map(option =>
            `<option value="${escapeHtml(option)}" ${option === val ? 'selected' : ''}>${escapeHtml(t('option_' + option))}</option>`).join('')}</select>`;
    }
    const attrs = ['min', 'max', 'step'].filter(a => meta[a] !== undefined).map(a => `${a}="${escapeHtml(String(meta[a]))}"`).join(' ');
    return `<input type="${meta.type === 'number' ? 'number' : 'text'}" id="${id}" class="form-input" value="${escapeHtml(String(val))}" ${attrs}>`;
}

function nodeRow(fields, values) {
    const [firstKey, firstMeta] = fields[0];
    const value = (key, meta) => values[key] ?? meta.default ?? '';
    const label = fields.length > 1 || firstMeta.row
        ? tf('cfg_row_' + firstMeta.row, t(firstMeta.label || firstKey))
        : t(firstMeta.label || firstKey);
    const hint = tf(firstMeta.row ? 'cfg_row_' + firstMeta.row + '_hint' : (firstMeta.label || firstKey) + '_hint', '');
    const showIf = firstMeta.show_if ? ` data-show-if="${escapeHtml(JSON.stringify(firstMeta.show_if))}"` : '';
    const forId = `cfg-ns-${escapeHtml(firstKey)}`;

    let control;
    if (fields.length === 1 && firstMeta.type !== 'number' && firstMeta.type !== undefined && firstMeta.type !== 'text') {
        control = nodeControl(firstKey, firstMeta, value(firstKey, firstMeta));
    } else {
        // 同单位的一对是区间（10 ℃ ~ 30 ℃），不同单位的是两个量（1.8 ℃ / 30 min）
        const sameUnit = fields.every(([, m]) => (m.unit || '') === (firstMeta.unit || ''));
        const sep = `<span class="separator">${sameUnit ? '~' : '/'}</span>`;
        control = `<div class="input-group-row">${fields.map(([k, m]) =>
            nodeControl(k, m, value(k, m)) + (m.unit ? `<span>${escapeHtml(m.unit)}</span>` : '')
            + (m.rate_toward ? `<span class="ns-period" data-rate-of="cfg-ns-${escapeHtml(k)}" data-rate-toward="cfg-ns-${escapeHtml(m.rate_toward)}"></span>` : '')).join(sep)}</div>`;
    }
    // 下拉框的每个选项可以有一句说明（option_desc_<value>），随选择切换
    const desc = firstMeta.type === 'select'
        ? `<div class="form-desc" data-option-desc="${forId}">${escapeHtml(tf('option_desc_' + value(firstKey, firstMeta), ''))}</div>`
        : (hint ? `<div class="form-desc">${escapeHtml(hint)}</div>` : '');
    return `<div class="ns-item"${showIf}><div class="form-row"><label for="${forId}">${escapeHtml(label)}</label>${control}</div>${desc}</div>`;
}

function presetPicker(group, presets) {
    const ids = Object.keys(presets).filter(id => (presets[id].group || '') === group);
    if (!ids.length) return { html: '', showIf: null };
    const id = `cfg-nsp-${escapeHtml(group)}`;
    const firstShowIf = presets[ids[0]].show_if || null;
    const sharedShowIf = firstShowIf && ids.every(p => JSON.stringify(presets[p].show_if || null) === JSON.stringify(firstShowIf))
        ? firstShowIf : null;
    const showIfAttr = sharedShowIf ? ` data-show-if="${escapeHtml(JSON.stringify(sharedShowIf))}"` : '';
    const options = [`<option value="">${escapeHtml(t('preset_custom'))}</option>`]
        .concat(ids.map(p => `<option value="${escapeHtml(p)}">${escapeHtml(tf('preset_' + p, p))}</option>`));
    const html = `<div class="ns-item"${showIfAttr}><div class="form-row"><label for="${id}">${escapeHtml(t('preset_label'))}</label>`
        + `<select id="${id}" class="form-select" data-preset-group="${escapeHtml(group)}">${options.join('')}</select></div>`
        + `<div class="form-desc" data-preset-desc="${id}"></div></div>`;
    return { html, showIf: sharedShowIf };
}

function nodeFieldMatches(key, want) {
    const el = document.getElementById(`cfg-ns-${key}`);
    if (!el) return true;   // 预设里多写了 schema 没有的字段：不该让它永远匹配不上
    if (el.type === 'checkbox') return el.checked === want;
    if (typeof want === 'number') return parseFloat(el.value) === want;
    return String(el.value) === String(want);
}

// 速率常被收进"高级"，而几个预设的差别恰恰全在速率上——不在主区域摆出折算结果，
// 换预设时看起来就像什么都没变。
function periodSummary(fields) {
    const rates = fields.filter(([, m]) => m.rate_toward);
    if (!rates.length) return '';
    const showIf = rates[0][1].show_if ? ` data-show-if="${escapeHtml(JSON.stringify(rates[0][1].show_if))}"` : '';
    const items = rates.map(([k, m]) => `<span class="ns-period-item">${escapeHtml(tf((m.label || k) + '_short', t(m.label || k)))} `
        + `<span class="ns-period" data-rate-of="cfg-ns-${escapeHtml(k)}" data-rate-toward="cfg-ns-${escapeHtml(m.rate_toward)}"></span></span>`);
    return `<div class="ns-item"${showIf}><div class="form-row"><label>${escapeHtml(t('period_summary'))}</label></div>`
        + `<div class="ns-period-list">${items.join('')}</div></div>`;
}

/** 节点设置卡片上的 input / change。
 *  下拉框选中时浏览器**先发 input 再发 change**：若 input 只重算显隐，预设匹配会按
 *  尚未改动的表单把下拉框拨回旧预设，紧接着的 change 读到的就是旧值——看起来就是
 *  "选了没反应"。所以两种事件都要先应用预设（幂等），提示只在 change 时弹一次。 */
export function onNodeSettingsEvent(e, root, presets) {
    applyNodeSettingsPreset(e.target, presets, e.type === 'change');
    applyNodeSettingsVisibility(root);
}

/** 预设下拉框被选中时把它的 values 填进表单；其它控件的事件不处理。 */
export function applyNodeSettingsPreset(target, presets, announce = true) {
    const preset = target?.dataset?.presetGroup !== undefined && presets[target.value];
    if (!preset) return;
    for (const [key, want] of Object.entries(preset.values || {})) {
        const el = document.getElementById(`cfg-ns-${key}`);
        if (!el) continue;
        if (el.type === 'checkbox') el.checked = want === true;
        else el.value = String(want);
    }
    if (announce) showToast(t('preset_applied'), 'success');
}

/** 速率 → 周期的可读说明：threshold / rate 小时，36 小时以内按小时，再长按半天取整。 */
export function formatPeriod(rate, threshold) {
    if (!(rate > 0) || !(threshold > 0)) return t('period_never');
    const hours = threshold / rate;
    if (hours < 36) return t('period_hours').replace('{n}', Math.round(hours));
    return t('period_days').replace('{n}', Math.round(hours / 12) / 2);
}

export function renderNodeSettings(schema, values, defaultTitle, presets = {}) {
    // 按 schema 的声明顺序：组按首次出现排序，行内字段也按声明顺序
    const groups = new Map();
    for (const [key, meta] of Object.entries(schema)) {
        const g = meta.group || '';
        if (!groups.has(g)) groups.set(g, new Map());
        const rows = groups.get(g);
        const rowKey = meta.row ? 'row:' + meta.row : 'key:' + key;
        if (!rows.has(rowKey)) rows.set(rowKey, []);
        rows.get(rowKey).push([key, meta]);
    }
    const cards = [...groups].map(([g, rows], i, all) => {
        const title = g ? tf('cfg_group_' + g, g) : defaultTitle;
        const mainEntries = [], advanced = [];
        for (const fields of rows.values()) {
            const rendered = nodeRow(fields, values);
            if (fields[0][1].advanced) advanced.push(rendered);
            else mainEntries.push({ keys: fields.map(([k]) => k), html: rendered });
        }
        const picker = presetPicker(g, presets);
        const main = mainEntries.map(e => e.html);
        let topPicker = '';
        if (picker.html) {
            const condKeys = picker.showIf ? Object.keys(picker.showIf) : [];
            const idx = condKeys.length
                ? mainEntries.findIndex(e => e.keys.some(k => condKeys.includes(k)))
                : -1;
            if (idx >= 0) main.splice(idx + 1, 0, picker.html);
            else topPicker = picker.html;
        }
        main.push(periodSummary([...rows.values()].flat()));
        const adv = advanced.length
            ? `<details class="form-advanced"><summary>${escapeHtml(t('settings_advanced'))}</summary><div class="form-group">${advanced.join('')}</div></details>`
            : '';
        // 同步状态只放一处：最后一张卡片底部
        const status = i === all.length - 1 ? '<p id="node-config-status" class="card-subtitle" aria-live="polite"></p>' : '';
        return `<div class="card full-width form-card"><div class="form-card-head"><span>${escapeHtml(title)}</span></div>`
            + `<div class="form-body">${topPicker}${main.join('')}${adv}${status}</div></div>`;
    });
    return cards.join('');
}

/** 按当前表单值重算 show_if 的显隐，并刷新下拉框的选项说明。 */
export function applyNodeSettingsVisibility(root) {
    const current = key => {
        const el = document.getElementById(`cfg-ns-${key}`);
        if (!el) return undefined;
        return el.type === 'checkbox' ? el.checked : el.value;
    };
    root.querySelectorAll('[data-show-if]').forEach(item => {
        let cond = {};
        try { cond = JSON.parse(item.dataset.showIf); } catch (e) { /* 坏的元数据：照常显示 */ }
        const ok = Object.entries(cond).every(([k, want]) =>
            (Array.isArray(want) ? want : [want]).some(w =>
                typeof w === 'number' ? parseFloat(current(k)) === w : String(w) === String(current(k))));
        item.classList.toggle('hidden', !ok);
    });
    // 折叠区里的项全被条件藏起来时，连"高级"标题一起收起
    root.querySelectorAll('.form-advanced').forEach(det => {
        det.classList.toggle('hidden', !det.querySelector('.ns-item:not(.hidden)'));
    });
    root.querySelectorAll('[data-option-desc]').forEach(desc => {
        const sel = document.getElementById(desc.dataset.optionDesc);
        if (sel) desc.textContent = tf('option_desc_' + sel.value, '');
    });
    root.querySelectorAll('[data-rate-of]').forEach(span => {
        const rate = parseFloat(document.getElementById(span.dataset.rateOf)?.value);
        const threshold = parseFloat(document.getElementById(span.dataset.rateToward)?.value);
        span.textContent = formatPeriod(rate, threshold);
    });
    // 预设下拉框跟随表单：第一个全部字段都对得上的预设，否则"自定义"
    const presets = state.availableNodes[state.currentDevice]?.settings_presets || {};
    root.querySelectorAll('[data-preset-group]').forEach(sel => {
        const group = sel.dataset.presetGroup;
        const hit = Object.keys(presets).find(id => (presets[id].group || '') === group
            && Object.entries(presets[id].values || {}).every(([k, v]) => nodeFieldMatches(k, v)));
        sel.value = hit || '';
        const desc = root.querySelector(`[data-preset-desc="${sel.id}"]`);
        if (desc) desc.textContent = hit ? tf('preset_desc_' + hit, '') : t('preset_desc_custom');
    });
}

/** 保存设置页的全部配置。返回是否保存成功——调用方据此决定要不要重算
 *  界面显隐（每日照片开关会改变"照片"子页签的存在与否）。 */
export async function saveConfig() {
    if (!getWaterKey()) return false;
    if (configLoadFailed) {
        showToast(t('fail_load_cfg'), 'error');
        return false;
    }

    clearSaveBtnResetTimer();
    const btn = document.getElementById('save-cfg-btn');
    btn.disabled = true;
    btn.innerText = t('saving');

    // 收集当前节点的远程动态设置
    const dev = state.currentDevice;
    const nodeInfo = state.availableNodes[dev] || {};
    const schema = nodeInfo.settings_schema;
    const nodeSettings = { ...(loadedConfig.node_settings || {}) };
    if (schema && Object.keys(schema).length > 0) {
        const thisNodeSettings = { ...(nodeSettings[dev] || {}) };
        for (const [key, meta] of Object.entries(schema)) {
            const inputEl = document.getElementById(`cfg-ns-${key}`);
            if (inputEl) {
                if (meta.type === 'number') {
                    const num = parseFloat(inputEl.value);
                    thisNodeSettings[key] = isNaN(num) ? (meta.default ?? 0) : num;
                } else if (meta.type === 'boolean') {
                    thisNodeSettings[key] = inputEl.checked;
                } else {
                    thisNodeSettings[key] = inputEl.value;
                }
            }
        }
        nodeSettings[dev] = thisNodeSettings;
    }

    // 只改当前设备那一段，其它节点的灯原样回传
    const lights = { ...(loadedConfig.auto_light || {}) };
    if (lights[dev]) {
        lights[dev] = {
            ...lights[dev],
            enabled: document.getElementById('cfg-light-enabled').checked,
            mode: document.getElementById('cfg-light-mode').value,
            on_time: document.getElementById('cfg-light-on').value,
            off_time: document.getElementById('cfg-light-off').value,
            sun_on_offset: parseInt(document.getElementById('cfg-light-on-offset').value) || 0,
            sun_off_offset: parseInt(document.getElementById('cfg-light-off-offset').value) || 0,
            lat: document.getElementById('cfg-light-lat').value,
            lng: document.getElementById('cfg-light-lng').value
        };
    }

    // Safari 点击按钮时未必先触发当前输入框的 blur，保存前先提交可能未落盘的数字框编辑
    commitDualSlider?.();

    const intVal = (id, min, max, fallback) => {
        const v = parseInt(document.getElementById(id).value, 10);
        return Number.isFinite(v) ? Math.min(max, Math.max(min, v)) : fallback;
    };
    const floatVal = (id, min, max, fallback) => {
        const v = parseFloat(document.getElementById(id).value);
        return Number.isFinite(v) ? Math.min(max, Math.max(min, v)) : fallback;
    };

    const rawThresh = parseFloat(document.getElementById('cfg-water-threshold').value);
    const rawTarget = parseFloat(document.getElementById('cfg-water-target').value);
    // 同样只改当前设备那一段，其它植物的浇水设置原样回传
    const waters = { ...(loadedConfig.auto_water || {}) };
    if (waters[dev]) {
        waters[dev] = {
            ...waters[dev],
            enabled: document.getElementById('cfg-water-enabled').checked,
            threshold: Math.min(100, Math.max(0, Number.isFinite(rawThresh) ? rawThresh : 65.0)),
            target_moisture: Math.min(100, Math.max(0, Number.isFinite(rawTarget) ? rawTarget : 85.0)),
            duration: floatVal('cfg-water-duration', 0.1, 5.0, 0.5),
            pulse_interval: intVal('cfg-water-pulse-interval', 10, 300, 60),
            max_pulses: intVal('cfg-water-max-pulses', 1, 30, 10),
            min_interval_hours: intVal('cfg-water-min-interval', 1, 72, 12),
            start_hour: intVal('cfg-water-start-hour', 0, 23, 6),
            end_hour: intVal('cfg-water-end-hour', 0, 23, 20),
            ...readSeasonForm()
        };
    }

    const cfg = {
        auto_water: waters,
        auto_light: lights,
        camera: {
            ...(loadedConfig.camera || {}),
            fill_light: document.getElementById('cfg-photo-fill-light').checked
        },
        daily_photo: {
            ...(loadedConfig.daily_photo || {}),
            enabled: document.getElementById('cfg-photo-enabled').checked,
            // 后端按整点判断（背景循环 10 分钟一轮），越界值会让每日照片永远拍不成
            hour: intVal('cfg-photo-hour', 0, 23, 0)
        },
        soil_calibration: {
            ...(loadedConfig.soil_calibration || {}),
            enabled: document.getElementById('cfg-calib-enabled').checked,
            // 窗口太短统计不稳，太长又会超过 DEWY_DATA_RETENTION_DAYS（默认 365）
            window_days: intVal('cfg-calib-window-days', 7, 365, 30),
            // 界面按百分比展示，后端存 0-1 的比率
            max_drift_ratio: Math.min(1, Math.max(0.01, floatVal('cfg-calib-max-drift', 1, 100, 15) / 100))
        },
        node_settings: nodeSettings
    };

    try {
        const res = await apiWaterPost('/api/config', cfg);
        if (res.ok) {
            const result = await res.json();
            // 保留服务端附带的计算字段（watering_season、effective_light_times 等），避免保存后季节预览丢失均温
            loadedConfig = { ...loadedConfig, ...cfg };
            if (result.node_config_status) loadedConfig.node_config_status = result.node_config_status;
            renderNodeConfigStatus(result.node_config_status);
            // 先占代再排定时器，保证 stopConfigPolling() 能在 1.5s 窗口内真正取消它
            const pollGen = ++configPollGeneration;
            setTimeout(() => pollNodeConfigStatus(pollGen), 1500);
            showToast(t('cfg_saved'), 'success');

            saveBtnResetTimer = setTimeout(() => {
                saveBtnResetTimer = null;
                btn.innerText = t('save_cfg');
                btn.disabled = configLoadFailed;
            }, 2000);
            return true;
        } else {
            throw new Error('Failed');
        }
    } catch (e) {
        showToast(t('fail_save'), 'error');

        saveBtnResetTimer = setTimeout(() => {
            saveBtnResetTimer = null;
            btn.innerText = t('save_cfg');
            btn.disabled = configLoadFailed;
        }, 2000);
        return false;
    }
}

// —— 重新拍摄当日照片 ——
//
// 覆盖不可撤销（原图与缩略图都会被换掉），所以要二次确认。确认没有做成
// confirm() 弹窗：那个模态框会打断整页、在移动端尤其突兀，而这里只是一个
// 次要操作。改成"按钮自己变成确认态，三秒后自动退回"——不点第二下就等于取消，
// 不需要用户去点"否"。
//
// 当日**没有**照片时不问：那一下不会覆盖任何东西，弹确认属于噪音。
// 是否已有照片由后端判定（409），不看前端那份可能过期的照片列表——
// 时间轴的缓存有五分钟，靠它判断会漏掉"刚到点自动拍了一张"的情况。
const RETAKE_CONFIRM_MS = 3000;
let retakeConfirmTimer = null;

function disarmRetake(btn) {
    clearTimeout(retakeConfirmTimer);
    retakeConfirmTimer = null;
    btn.classList.remove('confirming');
    btn.innerText = t('retake_photo');
}

function armRetake(btn) {
    btn.classList.add('confirming');
    btn.innerText = t('retake_confirm_btn');
    showToast(t('retake_confirm'), 'error');
    retakeConfirmTimer = setTimeout(() => disarmRetake(btn), RETAKE_CONFIRM_MS);
}

export async function retakeTodayPhoto() {
    if (!getWaterKey()) return;

    const btn = document.getElementById('retake-photo-btn');
    // 处于确认态说明这是三秒内的第二次点击：直接带 force 覆盖。
    const force = retakeConfirmTimer !== null;
    if (force) disarmRetake(btn);

    btn.disabled = true;
    btn.innerText = t('retaking_btn');
    // 这里**不**弹"拍摄中"提示：第一次点击有可能只是撞上 409（当天已有照片，
    // 什么都没拍），弹了就是假消息。HQ 抓拍的十几秒由按钮自己显示状态，
    // 与保存按钮的 saving… 是同一套做法。
    try {
        const res = await apiWaterPost('/api/photo/retake' + (force ? '?force=true' : ''));

        if (res.status === 409) {
            // 当日已有照片，等用户再点一次确认覆盖
            btn.disabled = false;
            armRetake(btn);
            return;
        }

        btn.disabled = false;
        btn.innerText = t('retake_photo');

        if (res.status === 423) { showToast(t('cam_capturing'), 'error'); return; }
        if (!res.ok) { showToast(t('retake_fail'), 'error'); return; }

        showToast(t('retake_success'), 'success');
        // 只失效时间轴缓存；用户正在看照片页时才立即强拉，避免在设置页白拉列表和缩略图。
        if (typeof invalidatePhotoTimeline === 'function') invalidatePhotoTimeline();
        if (state.currentTab === 'history' && state.currentHistType === 'photos') {
            loadPhotoTimeline(true);
        }
    } catch (e) {
        console.error(e);
        btn.disabled = false;
        btn.innerText = t('retake_photo');
        showToast(t('retake_fail'), 'error');
    }
}
