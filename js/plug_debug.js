// 补光灯插座远程调试、免拆板 GPIO 探测、引脚配置与无线 OTA（走 water key）。
// 参照 js/maintenance.js：折叠时不轮询，切设备/切页签时递增 generation 取消旧链。
import { apiWater, apiWaterPost } from './api.js';
import { state, nodeCaps, getWaterKey } from './state.js';
import { t } from './i18n.js';
import { showToast, escapeHtml } from './ui.js';

let generation = 0;
let cursor = 0;
let busy = false;
let online = false;
let uploadNode = null;
let pinsLoadedNode = null;
let localError = '';
let lastJobSig = '';

function fmtMin(m) {
    if (typeof m !== 'number' || m < 0 || m >= 1440) return '--:--';
    return `${String(Math.floor(m / 60)).padStart(2, '0')}:${String(m % 60).padStart(2, '0')}`;
}

function fmtUptime(s) {
    if (typeof s !== 'number' || s < 0) return '--';
    const d = Math.floor(s / 86400);
    const h = Math.floor((s % 86400) / 3600);
    const m = Math.floor((s % 3600) / 60);
    if (d > 0) return `${d}d ${h}h ${m}m`;
    if (h > 0) return `${h}h ${m}m`;
    return `${m}m ${s % 60}s`;
}

function setFeedback(msg) {
    const el = document.getElementById('plug-debug-feedback');
    if (!el) return;
    el.textContent = msg || '';
    el.classList.toggle('hidden', !msg);
}

function renderGpioGrid(safePins, gpio) {
    const grid = document.getElementById('plug-gpio-grid');
    if (!grid) return;
    const rawPins = Array.isArray(safePins) && safePins.length ? safePins : [0, 2, 4, 5, 12, 13, 14, 15, 16];
    const pins = rawPins.map(p => Number(p)).filter(p => Number.isInteger(p) && p >= 0 && p <= 39);
    const snap = gpio || {};
    grid.innerHTML = pins.map(pin => {
        const lvl = snap[String(pin)];
        const badge = lvl === 1 ? 'HIGH' : (lvl === 0 ? 'LOW' : '--');
        return `<div class="plug-gpio-item">` +
            `<span class="plug-gpio-label">GPIO${escapeHtml(pin)} <b>${badge}</b></span>` +
            `<span class="plug-gpio-btns">` +
            `<button type="button" class="plug-mini-btn" data-plug-online-only onclick="plugPulseGpio(${pin}, true)" ${(!online || busy) ? 'disabled' : ''}>H 2s</button>` +
            `<button type="button" class="plug-mini-btn" data-plug-online-only onclick="plugPulseGpio(${pin}, false)" ${(!online || busy) ? 'disabled' : ''}>L 2s</button>` +
            `</span></div>`;
    }).join('');
}

function fillPinForm(pins) {
    if (!pins || typeof pins !== 'object') return;
    const setVal = (id, v) => {
        const el = document.getElementById(id);
        if (el && v !== undefined && v !== null) el.value = String(v);
    };
    const setChk = (id, v) => {
        const el = document.getElementById(id);
        if (el && typeof v === 'boolean') el.checked = v;
    };
    setVal('plug-pin-relay', pins.relay_pin ?? -1);
    setChk('plug-pin-relay-low', !!pins.relay_active_low);
    setVal('plug-pin-blue', pins.blue_led_pin ?? -1);
    setChk('plug-pin-blue-low', pins.blue_led_active_low !== false);
    setVal('plug-pin-red', pins.red_led_pin ?? -1);
    setChk('plug-pin-red-low', !!pins.red_led_active_low);
    setVal('plug-pin-btn', pins.button_pin ?? -1);
    setChk('plug-pin-btn-low', pins.button_active_low !== false);
}

function renderStatus(data, node) {
    online = !!data.online;
    const dev = data.device || {};
    const job = data.job;
    busy = uploadNode === node || ['sending', 'rebooting'].includes(job?.status);

    const statusEl = document.getElementById('plug-debug-status');
    if (statusEl) {
        const lines = [];
        lines.push(`${t(online ? 'plug_online' : 'plug_offline')} · ${dev.fw || '—'} · ${dev.board || '—'} · ${(dev.build || '—').slice(0, 8)}`);
        if (online) {
            const sched = dev.schedule || {};
            let schedTxt = '--';
            if (sched.valid) {
                schedTxt = `${sched.enabled ? t('state_on') : t('state_off')} ${fmtMin(sched.on_min)}–${fmtMin(sched.off_min)}`;
                if (sched.photo_en) {
                    schedTxt += ` (${t('plug_photo_window')} ${fmtMin(sched.photo_on)}–${fmtMin(sched.photo_off)})`;
                }
            }
            lines.push(
                `RSSI ${dev.rssi ?? '--'} dBm · IP ${dev.ip || '--'} · ${dev.mode || '--'} · ` +
                `${t('plug_uptime')} ${fmtUptime(dev.uptime)} · Heap ${dev.free_heap ?? '--'} B`
            );
            lines.push(
                `${t('plug_schedule_cached')}: ${schedTxt} · ` +
                `${t('plug_clock')}: ${dev.time_valid ? 'OK' : '--'} · ` +
                `${t('plug_reset_reason')}: ${dev.reset_reason || '--'}`
            );
        }
        if (job) {
            const jobText = t('plug_job_' + job.status);
            lines.push(`${jobText} (${job.sent || 0}/${job.size || 0})${job.error ? ': ' + job.error : ''}`);
        }
        statusEl.textContent = lines.join('\n');
    }

    const prog = document.getElementById('plug-debug-progress');
    if (prog) {
        prog.value = job?.size ? Math.round((job.sent || 0) / job.size * 100) : 0;
    }

    const uploadBtn = document.getElementById('plug-firmware-upload');
    if (uploadBtn) uploadBtn.disabled = busy || !online;

    document.querySelectorAll('#cfg-plug-debug-card [data-plug-online-only]').forEach(btn => {
        btn.disabled = busy || !online;
    });

    if (dev.pins && pinsLoadedNode !== node) {
        fillPinForm(dev.pins);
        pinsLoadedNode = node;
    }
    renderGpioGrid(data.safe_pins, dev.gpio);

    const jobSig = job ? `${job.status || ''}:${job.size || 0}:${job.sent || 0}:${job.error || ''}` : '';
    const jobChanged = jobSig !== lastJobSig;
    lastJobSig = jobSig;

    if (job?.status === 'failed' && job.error) {
        localError = '';
        setFeedback(job.error);
    } else if (jobChanged && (job?.status === 'succeeded' || job?.status === 'sending' || job?.status === 'rebooting')) {
        localError = '';
        setFeedback('');
    } else if (localError) {
        setFeedback(localError);
    } else if (job?.status === 'succeeded') {
        setFeedback('');
    }
}

export function refreshPlugDebug() {
    const gen = ++generation;
    cursor = 0;
    online = false;
    pinsLoadedNode = null;
    localError = '';
    lastJobSig = '';
    busy = uploadNode === state.currentDevice;

    const card = document.getElementById('cfg-plug-debug-card');
    if (!card) return;
    const visible = state.currentTab === 'settings' && !!nodeCaps().plug_maintenance && !!getWaterKey();
    card.classList.toggle('hidden', !visible);

    const logEl = document.getElementById('plug-debug-log');
    if (logEl) logEl.textContent = '';
    const fileEl = document.getElementById('plug-firmware-file');
    if (fileEl) fileEl.value = '';
    const statusEl = document.getElementById('plug-debug-status');
    if (statusEl) statusEl.textContent = t('maint_connecting');
    const prog = document.getElementById('plug-debug-progress');
    if (prog) prog.value = 0;
    // 切换节点或折叠重开时立即禁用在线操作并清空旧 GPIO 面板，防止把上一节点的引脚配置或脉冲误发到新节点
    const uploadBtn = document.getElementById('plug-firmware-upload');
    if (uploadBtn) uploadBtn.disabled = true;
    document.querySelectorAll('#cfg-plug-debug-card [data-plug-online-only]').forEach(btn => {
        btn.disabled = true;
    });
    const grid = document.getElementById('plug-gpio-grid');
    if (grid) grid.innerHTML = '';
    setFeedback('');

    if (visible && card.open) {
        poll(gen, state.currentDevice);
    }
}

async function poll(gen, node) {
    if (gen !== generation) return;
    if (typeof document !== 'undefined' && document.visibilityState === 'hidden') {
        setTimeout(() => poll(gen, node), 5000);
        return;
    }
    try {
        const res = await apiWater(`/api/light-plug/${encodeURIComponent(node)}?after=${cursor}`);
        if (gen !== generation) return;
        if (res.status === 404) return;
        const data = await res.json().catch(() => ({}));
        if (!res.ok) throw new Error(data.detail || data.error || `HTTP ${res.status}`);
        if (gen !== generation) return;

        renderStatus(data, node);
        const log = document.getElementById('plug-debug-log');
        if (log) {
            if (typeof data.cursor === 'number') {
                if (data.cursor < cursor) { cursor = 0; log.textContent = ''; }
                else cursor = data.cursor;
            }
            if (Array.isArray(data.logs) && data.logs.length) {
                const atBottom = log.scrollTop + log.clientHeight >= log.scrollHeight - 30;
                log.textContent = (log.textContent + data.logs.map(line =>
                    `[${new Date(line.time * 1000).toLocaleTimeString()}] ${line.text}\n`).join(''))
                    .split('\n').slice(-301).join('\n');
                if (atBottom) log.scrollTop = log.scrollHeight;
            }
        }
    } catch (err) {
        if (gen !== generation) return;
        online = false;
        const statusEl = document.getElementById('plug-debug-status');
        if (statusEl) statusEl.textContent = err.message;
        const uploadBtn = document.getElementById('plug-firmware-upload');
        if (uploadBtn) uploadBtn.disabled = true;
        document.querySelectorAll('#cfg-plug-debug-card [data-plug-online-only]').forEach(btn => {
            btn.disabled = true;
        });
    }
    if (gen === generation) {
        setTimeout(() => poll(gen, node), 2000);
    }
}

async function postAction(op, params = {}) {
    const gen = generation;
    const node = state.currentDevice;
    localError = '';
    setFeedback('');
    try {
        const res = await apiWaterPost(`/api/light-plug/${encodeURIComponent(node)}/action`, { op, params });
        const data = await res.json().catch(() => ({}));
        if (gen !== generation) return false;
        if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
        renderStatus(data, node);
        return true;
    } catch (err) {
        if (gen !== generation) return false;
        localError = err.message || String(err);
        setFeedback(localError);
        showToast(t('plug_action_fail'), 'error');
        return false;
    }
}

export async function plugReadGpio() {
    if (!online || busy) return;
    if (await postAction('gpio_read')) {
        showToast(t('plug_gpio_read_ok'), 'success');
    }
}

export async function plugPulseGpio(pin, high) {
    if (!online || busy) return;
    if (await postAction('gpio_pulse', { pin, high, ms: 2000 })) {
        showToast(t('plug_gpio_pulsed', { pin, level: high ? 'HIGH' : 'LOW' }), 'info');
    }
}

export async function plugSavePins() {
    if (!online || busy) return;
    const params = {
        relay_pin: parseInt(document.getElementById('plug-pin-relay').value, 10),
        relay_active_low: document.getElementById('plug-pin-relay-low').checked,
        blue_led_pin: parseInt(document.getElementById('plug-pin-blue').value, 10),
        blue_led_active_low: document.getElementById('plug-pin-blue-low').checked,
        red_led_pin: parseInt(document.getElementById('plug-pin-red').value, 10),
        red_led_active_low: document.getElementById('plug-pin-red-low').checked,
        button_pin: parseInt(document.getElementById('plug-pin-btn').value, 10),
        button_active_low: document.getElementById('plug-pin-btn-low').checked,
    };
    if (await postAction('set_pins', params)) {
        pinsLoadedNode = state.currentDevice;
        showToast(t('plug_pins_saved'), 'success');
    }
}

export async function plugAction(op) {
    if (op === 'reboot' && (!online || busy)) return;
    if (op === 'reboot' && !window.confirm(t('plug_reboot_confirm', { node: state.currentDevice }))) {
        return;
    }
    if (await postAction(op)) {
        showToast(t(op === 'reboot' ? 'plug_reboot_sent' : 'plug_sync_ok'), 'success');
    }
}

export async function uploadPlugFirmware() {
    if (busy || !online || !getWaterKey()) return;
    const node = state.currentDevice;
    const file = document.getElementById('plug-firmware-file')?.files?.[0];
    if (!file || !file.name.toLowerCase().endsWith('.bin') || file.size < 256 || file.size > 1024 * 1024) {
        showToast(t('plug_ota_select'), 'error');
        return;
    }
    if (!window.confirm(t('plug_ota_confirm', { file: file.name, node }))) return;

    const gen = generation;
    uploadNode = node;
    busy = true;
    let accepted = false;
    localError = '';
    setFeedback('');
    const btn = document.getElementById('plug-firmware-upload');
    if (btn) btn.disabled = true;
    document.querySelectorAll('#cfg-plug-debug-card [data-plug-online-only]').forEach(el => {
        el.disabled = true;
    });

    try {
        const res = await apiWater(`/api/light-plug/${encodeURIComponent(node)}/firmware`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/octet-stream' },
            body: file,
        });
        const data = await res.json().catch(() => ({}));
        if (gen !== generation) return;
        if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
        accepted = true;
        showToast(t('plug_ota_started'), 'success');
    } catch (err) {
        if (gen !== generation) return;
        localError = `${t('maint_upload_failed')}\n${err.message || err}`;
        setFeedback(localError);
        showToast(t('plug_action_fail'), 'error');
    } finally {
        if (uploadNode === node) uploadNode = null;
        // HTTP 202 已被后端接收并启动异步刷写线程时，交由下一次 poll() 决定 busy 状态，
        // 避免在 2s 轮询间隙把 busy 过早清零导致在线按钮重新触发 409 冲突。
        if (!accepted && gen === generation) busy = (uploadNode === state.currentDevice);
    }
}
