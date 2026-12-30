// 环境视图：动态指标卡片、实时数据、浇水与切灯。
import { t } from './i18n.js';
import { showToast, escapeHtml, fmtNum } from './ui.js';
import { state, getViewerKey, getWaterKey, nodeCaps } from './state.js';
import { apiGet, apiWaterPost } from './api.js';
import { extraMetricEntries, metricLabel, metricUnit, metricColor } from './metrics.js';
import { switchHistType } from './navigation.js';
import { fetchAllData } from './refresh.js';

let lightToggleInProgress = false;
let feedingActionInProgress = false;
let sensorReqGen = 0;

// 最近一帧的节点读数，供 toggleSoilView 与喂食操作后就地刷新卡片而无需重新拉取。
let _lastNodeData = null;
let _lastGlobalData = null;

/** 数值格式化：null/undefined -> "--"，数值最多一位小数（fmtNum），再拼上单位。 */
function formatVal(v, unit) {
    if (v === undefined || v === null) return '--';
    return `${fmtNum(v)}${unit ? ' ' + unit : ''}`;
}

/** 拼进 innerHTML 的数值一律经 escapeHtml，阻断任意远端字段向 DOM 注入标记。 */
function formatValHtml(v, unit) {
    return escapeHtml(formatVal(v, unit));
}

// 水温样本在这个秒数以内都算新鲜（与固件的 MAX_SAMPLE_GAP 15s 一致），
// 不必显示"样本年龄"——正常时它总是一两秒，只是噪音。
const WATER_SAMPLE_FRESH_S = 15;

/** fed_time（"YYYY-MM-DD HH:MM"，节点本地时间）→ 极简相对时间："07:54" / "昨天" / "3 天前"。 */
function fedWhen(text) {
    const m = /^(\d{4})-(\d{2})-(\d{2}) (\d{2}:\d{2})/.exec(text || '');
    if (!m) return text || '';
    const now = new Date();
    const today = new Date(now.getFullYear(), now.getMonth(), now.getDate());
    const days = Math.round((today - new Date(+m[1], +m[2] - 1, +m[3])) / 86400000);
    if (days <= 0) return t('fed_when_today', { time: m[4] });
    if (days === 1) return t('fed_when_yesterday', { time: m[4] });
    return t('fed_when_days', { days });
}

/** 下次喂食 / 浇水的时间 → 极简短词："07:00" / "~明天" / "~后天" / "~3 天后"。 */
function formatNext(next) {
    if (!next || typeof next !== 'object') return '';
    const days = Number(next.days);
    if (!Number.isFinite(days) || days < 0) return '';
    const prefix = next.estimated ? '~' : '';
    if (days === 0) return next.time ? `${prefix}${next.time}` : '';
    if (days === 1) return `${prefix}${t('feeding_next_tomorrow')}`;
    if (days === 2) return `${prefix}${t('feeding_next_day_after')}`;
    return `${prefix}${t('feeding_next_days', { days })}`;
}

// 手动切灯后的乐观状态。存在的理由只有一个：切灯指令走 MQTT，
// 服务端的 lights[node] 要等下一次轮询才会反映出来，中间这段空窗期
// 不能让卡片弹回旧值。按节点分开记：每个节点各有一盏灯，切完 aqua 的灯
// 马上切到 main，main 的卡片不该显示 aqua 的乐观值。
//
// 因此它**必须会过期**。一经设置就永不清空的话，服务端的真实状态会被
// 永久遮蔽——定时灯控到点关灯、或 manual_override 到期回归定时控制之后，
// 界面仍然显示用户当初点的那个值。
// 两个交还时机：服务端已经追上（提前交还），或超过 TTL（兜底交还）。
// { [nodeId]: { status, until } }
const optimisticLights = {};

// 略长于一个轮询周期（refresh.js 是 30s），确保正常情况下
// 至少有一次轮询机会把服务端值带回来。
const OPTIMISTIC_LIGHT_TTL_MS = 35000;

/** 决定这一帧该显示哪个状态，并在条件满足时把控制权交还给服务端。 */
function effectiveLightStatus(nodeId, serverStatus) {
    const optimistic = optimisticLights[nodeId];
    if (optimistic) {
        const expired = Date.now() > optimistic.until;
        if (expired || serverStatus === optimistic.status) {
            delete optimisticLights[nodeId];
        } else {
            return optimistic.status;
        }
    }
    return serverStatus;
}

function clearOptimisticLight(nodeId) {
    delete optimisticLights[nodeId];
}

// 手动浇水时长的允许范围。必须与 api/routers.py 的 trigger_manual_watering
// 保持一致——服务端仍然会钳制，这里只是提前告知，不是唯一防线。
const WATER_MIN_S = 0.1;
const WATER_MAX_S = 1.0;
const WATER_DEFAULT_S = 0.5;

function waterStatus(data) {
    const parts = [];
    if (data.stale) parts.push(t('feeding_stale'));
    if (data.water_temp_valid === false) parts.push(t('feeding_probe_fault'));
    else if (data.water_temp_age > WATER_SAMPLE_FRESH_S) parts.push(t('sample_age', { seconds: data.water_temp_age }));
    if (data.time_valid === false) parts.push(t('feeding_time_pending'));
    for (const alarm of (Array.isArray(data.alarms) ? data.alarms : [])) {
        if (!alarm || typeof alarm !== 'object') continue;
        let text = t('alarm_' + alarm.kind);
        if (alarm.kind === 'change') text += ' · ' + t(alarm.direction > 0 ? 'temp_rising' : 'temp_falling');
        if (alarm.acknowledged) text += ' · ' + t('alarm_ack');
        else if (alarm.silenced) text += ' · ' + t('alarm_silent');
        parts.push(text);
    }
    return escapeHtml(parts.join(' · '));
}

/** 土壤卡上的下次浇水，写法与喂食卡一致，含义放在悬停提示里。
 *  服务端没有足够先例时不下发，这里就什么都不显示。 */
function wateringForecastLine(daysFromNow) {
    if (typeof daysFromNow !== 'number') return '';
    const midnight = date => new Date(date.getFullYear(), date.getMonth(), date.getDate());
    const now = new Date();
    const due = new Date(now.getTime() + daysFromNow * 86400000);
    const text = formatNext({
        days: Math.round((midnight(due) - midnight(now)) / 86400000),
        time: t('water_forecast_today'), estimated: true,
    });
    return `<div class="card-subtitle" title="${escapeHtml(t('water_forecast'))}">${escapeHtml(text)}</div>`;
}

export function renderDynamicCards(nodeData, globalData) {
    const container = document.getElementById('dynamic-cards');
    const globals = globalData || {};

    _lastNodeData = nodeData || null;
    _lastGlobalData = globals;

    const caps = nodeCaps();
    let html = '';

    if (nodeData) {
        // 1. 水温
        if (nodeData.water_temp !== undefined) {
            // 只有异常（离线、探头故障、报警…）才有副标题，正常时与其它卡片一样只有数值
            const status = waterStatus(nodeData);
            const subtitle = status ? `<div class="card-subtitle">${status}</div>` : '';
            html += `<div class="card"><div class="card-title">${escapeHtml(metricLabel('water_temp'))}</div><div class="card-value" style="color: var(--metric-water-temp);">${formatValHtml(nodeData.water_temp, '℃')}</div>${subtitle}</div>`;
        }

        // 2. 气温
        if (nodeData.temperature !== undefined) {
            html += `<div class="card"><div class="card-title">` + escapeHtml(t('temp')) + `</div><div class="card-value" style="color: var(--metric-temp);">${formatValHtml(nodeData.temperature, '℃')}</div></div>`;
        }

        // 3. 湿度
        if (nodeData.humidity !== undefined) {
            html += `<div class="card"><div class="card-title">` + escapeHtml(t('humidity')) + `</div><div class="card-value" style="color: var(--metric-hum);">${formatValHtml(nodeData.humidity, '%')}</div></div>`;
        }

        // 4. 土壤湿度 (如果节点包含)
        if (nodeData.soil_moisture !== undefined) {
            const showRaw = state.soilShowRaw;
            const flippedClass = showRaw ? ' flipped' : '';
            const moistureLabel = escapeHtml(t('soil_moisture'));
            const moistureValue = formatValHtml(nodeData.soil_moisture, '%');
            const rawLabel = escapeHtml(t('soil_adc_raw'));
            const rawValue = formatValHtml(nodeData.soil_adc_raw, '');
            // 浇了水湿度却没动：多半是水瓶空了。补水后湿度一上升，服务端会自动撤掉这条
            const supplyAlert = globals.watering_alerts?.[state.currentDevice]
                ? `<div class="card-subtitle" style="color: var(--danger);">${escapeHtml(t('pump_supply_alert'))}</div>`
                : wateringForecastLine(globals.watering_forecast?.[state.currentDevice]);
            html += `<div class="flip-card${flippedClass}" id="soil-card" role="button" tabindex="0" onclick="toggleSoilView()">
                <div class="flip-card-inner">
                    <div class="flip-card-front card">
                        <div class="card-title">${moistureLabel}</div>
                        <div class="card-value" style="color: var(--metric-soil);">${moistureValue}</div>${supplyAlert}
                    </div>
                    <div class="flip-card-back card">
                        <div class="card-title">${rawLabel}</div>
                        <div class="card-value" style="color: var(--metric-soil);">${rawValue}</div>
                    </div>
                </div>
            </div>`;
        }

        // 5. 气压
        if (nodeData.pressure !== undefined) {
            html += `<div class="card"><div class="card-title">` + escapeHtml(t('pressure')) + `</div><div class="card-value" style="color: var(--metric-pres);">${formatValHtml(nodeData.pressure, 'hPa')}</div></div>`;
        }

        // 6. 其它额外指标 (除固定六项与专属卡片之外的量)
        for (const [key, value] of extraMetricEntries(nodeData)) {
            const label = escapeHtml(metricLabel(key));
            const unit = metricUnit(key);
            html += `<div class="card"><div class="card-title">${label}</div>`
                 + `<div class="card-value" style="color: ${metricColor(key)};">${formatValHtml(value, unit)}</div></div>`;
        }

        // 7. 喂食状态
        // 卡片保持极简：主值回答"现在要不要喂"，副行只留最关键的一个短值（不带"进度/上次/预计"
        // 等赘词），积温/多日间隔进度通过卡片贴底 3px 原生 <progress> 条静默呈现。
        if (nodeData.feeding_state) {
            const status = nodeData.stale ? 'stale' : nodeData.feeding_state;
            const parts = [];
            const mealsTarget = nodeData.meals_target > 1 ? nodeData.meals_target : 1;
            const mealsFed = nodeData.meals_fed || 0;
            const mealsDone = mealsFed + (nodeData.meals_skipped || 0);
            if (mealsTarget > 1) {
                if (status === 'due') {
                    parts.push(`${Math.min(mealsTarget, mealsDone + 1)}/${mealsTarget}`);
                } else if (status === 'waiting') {
                    if (mealsDone > 0) parts.push(`${mealsFed}/${mealsTarget}`);
                    if (nodeData.next_meal_time) parts.push(nodeData.next_meal_time);
                } else if (status === 'fed') {
                    parts.push(`${mealsFed}/${mealsTarget}`);
                    if (nodeData.fed_time) parts.push(fedWhen(nodeData.fed_time));
                } else if (status === 'skipped') {
                    parts.push(`${mealsFed}/${mealsTarget}`);
                }
            } else if (status === 'fed' || status === 'due') {
                if (nodeData.fed_time) parts.push(fedWhen(nodeData.fed_time));
            } else if (status === 'waiting' || status === 'skipped') {
                const nextText = formatNext(nodeData.feeding_next);
                if (nextText) parts.push(nextText);
            }

            let progress = null;
            if (mealsTarget <= 1 && status !== 'fed' && status !== 'stale') {
                if (Number.isFinite(nodeData.feeding_progress)) {
                    progress = Math.max(0, Math.min(100, Math.round(nodeData.feeding_progress)));
                } else if (nodeData.feeding_mode !== 'daily' && Number.isFinite(nodeData.feeding_score)) {
                    const threshold = nodeData.feeding_threshold > 0 ? nodeData.feeding_threshold : 100;
                    progress = Math.max(0, Math.min(100, Math.round(nodeData.feeding_score / threshold * 100)));
                }
            }
            const progressClass = status === 'due'
                ? 'feeding-progress feeding-progress--due'
                : (status === 'waiting' ? 'feeding-progress' : 'feeding-progress feeding-progress--muted');
            const progressBar = progress !== null
                ? `<progress class="${progressClass}" value="${progress}" max="100" aria-label="${escapeHtml(t('feeding_progress', { pct: progress }))}"></progress>`
                : '';

            const color = status === 'fed' ? 'var(--accent)' : (status === 'due' ? 'var(--danger)' : 'var(--text-muted)');
            const subtitle = parts.length ? `<div class="card-subtitle">${escapeHtml(parts.join(' · '))}</div>` : '';
            const canControl = !!getWaterKey() && !!caps.feeding;
            const action = (status === 'due' || status === 'waiting')
                ? 'feed'
                : ((status === 'fed' || status === 'skipped') ? 'undo' : null);
            const canSkip = status === 'due';
            const interactive = canControl && !!action;
            const hintKey = canSkip
                ? 'feeding_tap_or_skip'
                : (action === 'feed' ? 'feeding_tap_record' : 'feeding_tap_undo');
            const cardAttrs = interactive
                ? `class="card card--feeding card-interactive" id="feeding-card" role="button" tabindex="0" title="${escapeHtml(t(hintKey))}" data-feeding-action="${action}" data-feeding-status="${escapeHtml(status)}" data-feeding-can-skip="${canSkip ? '1' : '0'}" onclick="toggleFeeding()"`
                : `class="card card--feeding"`;
            html += `<div ${cardAttrs}><div class="card-title">${escapeHtml(metricLabel('fed'))}</div><div class="card-value" style="color: ${color};">${escapeHtml(t('feeding_' + status))}</div>${subtitle}${progressBar}</div>`;
        } else if (nodeData.fed !== undefined) {
            const isFed = nodeData.fed >= 1;
            const isSkipped = nodeData.skipped >= 1;
            const fedLabel = escapeHtml(metricLabel('fed'));
            const fedText = isSkipped ? t('fed_skipped') : (isFed ? t('fed_yes') : t('fed_no'));
            const fedColor = isSkipped ? 'var(--text-muted)' : (isFed ? 'var(--accent)' : 'var(--danger)');
            const fedTime = ((isFed || isSkipped) && nodeData.fed_time) ? `<span class="card-subtitle" style="font-size: 0.85em; opacity: 0.8; margin-left: 6px;">${escapeHtml(nodeData.fed_time)}</span>` : '';
            html += `<div class="card"><div class="card-title">${fedLabel}</div>`
                 + `<div class="card-value" style="color: ${fedColor};">${fedText}${fedTime}</div></div>`;
        }
    }

    // 补光灯状态。每个节点至多一盏，配置在 auto_light.<node>，
    // 所以看能力而不是写死 'main'。即使节点暂无传感器遥测（刚启动或无传感器纯灯控节点），
    // 仍应渲染补光灯卡片并按当前节点能力同步 camera/water 区域显隐。
    if (caps.light) {
        const serverStatus = globals.lights?.[state.currentDevice];
        const health = globals.light_health?.[state.currentDevice];
        const isOffline = health?.online === false;
        if (isOffline) clearOptimisticLight(state.currentDevice);
        const status = effectiveLightStatus(state.currentDevice, serverStatus);
        if (status || isOffline) {
            let color, statusText, subtitle = '';
            if (isOffline) {
                color = 'var(--danger)';
                statusText = t('light_offline');
                if (health.last_feedback_at) {
                    const lastTime = new Date(health.last_feedback_at * 1000)
                        .toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', hour12: false });
                    subtitle = `<div class="card-subtitle">${escapeHtml(t('light_last_seen', { time: lastTime }))}</div>`;
                } else {
                    subtitle = `<div class="card-subtitle">${escapeHtml(t('light_no_reply'))}</div>`;
                }
            } else {
                color = status === 'ON' ? 'var(--metric-light-on)' : 'var(--text-muted)';
                statusText = status === 'ON' ? t('state_on') : (status === 'OFF' ? t('state_off') : status);
            }
            // 仅持有 water key 且插座未离线时才把补光灯卡片标记为可交互按钮，
            // 避免访客看到空点无反应的手势，也避免离线状态下误点触发假切换。
            const canToggleLight = !!getWaterKey() && !isOffline;
            const lightAttrs = canToggleLight
                ? `class="card card-interactive" id="light-card" role="button" tabindex="0" onclick="toggleLight()"`
                : `class="card" id="light-card"`;
            html += `<div ${lightAttrs}><div class="card-title">${escapeHtml(t('light_title'))}</div><div class="card-value" id="light-status" data-status="${escapeHtml(status || '')}" data-offline="${isOffline ? '1' : '0'}" style="color: ${color};">${escapeHtml(statusText)}</div>${subtitle}</div>`;
        }
    }

    container.innerHTML = html || `<div class="card full-width">${t('no_data_node')}</div>`;

    // Power System Health is rendered in System Tab.

    // Hardware Actions (Camera / Water)
    const hasKey = !!getViewerKey();
    const hasWaterKey = !!getWaterKey();
    const hasCamera = caps.camera;
    const hasPump = caps.pump;

    if (hasKey && hasCamera) {
        document.getElementById('camera-block').classList.remove('hidden');
    } else {
        document.getElementById('camera-block').classList.add('hidden');
    }

    // "照片"子页签跟每日照片开关走，不跟相机走：相机还在、只是不再拍每日照片时，
    // 实时画面要留下，照片栏目要收起。两者判据不同，所以不能合进上面那个分支。
    const hasPhotos = hasKey && caps.daily_photo;
    const pBtn = document.getElementById('hist-photos');
    if (pBtn) pBtn.classList.toggle('hidden', !hasPhotos);
    if (!hasPhotos && state.currentHistType === 'photos') switchHistType('24h');

    if (hasWaterKey && hasPump) {
        document.getElementById('water-block').classList.remove('hidden');
    } else {
        document.getElementById('water-block').classList.add('hidden');
    }
}

/** 点击土壤湿度卡片：翻转百分比 / 原始 ADC 读数显示。
 *  不重新拉取数据，直接用 _lastNodeData 就地更新这一张卡片。 */
export function toggleSoilView() {
    state.soilShowRaw = !state.soilShowRaw;
    const card = document.getElementById('soil-card');
    if (!card) return;
    if (state.soilShowRaw) {
        card.classList.add('flipped');
    } else {
        card.classList.remove('flipped');
    }
}

export async function fetchSensorData() {
    // 无密钥 = 访客路径，设计上什么都不发生：不请求、不提示
    if (!getViewerKey()) return;

    const reqGen = ++sensorReqGen;
    const reqDev = state.currentDevice;
    try {
        const res = await apiGet('/api/monitor');
        if (reqGen !== sensorReqGen) return;

        // 404 是"密钥不对/端点不存在"的统一答复（worker.js 有意不区分），
        // 属于访客路径，必须保持静默；其余失败才是真的连不上。
        if (res.status === 404) return;
        if (!res.ok) { showConnectionLost(); return; }

        const data = await res.json();
        if (reqGen !== sensorReqGen || state.currentDevice !== reqDev) return;
        if (data.error) { showConnectionLost(); return; }

        const nodeData = data.nodes ? data.nodes[state.currentDevice] : {};
        renderDynamicCards(nodeData, data);

        // System stats
        if (data.system_health) {
            document.getElementById('sys-temp').innerText = formatVal(data.system_health.cpu_temperature, '℃');
            document.getElementById('sys-ram').innerText = formatVal(data.system_health.ram_usage_percent, '%');
            document.getElementById('sys-disk').innerText = formatVal(data.system_health.disk_usage_percent, '%');
        }
        const voltEl = document.getElementById('power-voltage');
        const currEl = document.getElementById('power-current');
        if (nodeData && nodeData.voltage != null && nodeData.current != null) {
            // 电压是 4.0x V 量级，一位小数会把电量变化抹平，保留两位；电流按整数 mA
            const cVal = Math.round(nodeData.current);
            const voltText = fmtNum(nodeData.voltage, 2) + ' V';
            const currText = (cVal > 0 ? '+' + cVal : cVal) + ' mA';
            if (voltEl && currEl) {
                voltEl.textContent = voltText;
                currEl.textContent = currText;
            } else {
                document.getElementById('power-status').innerText = `${voltText} / ${currText}`;
            }
        } else {
            if (voltEl && currEl) {
                voltEl.textContent = '-- V';
                currEl.textContent = '-- mA';
            } else {
                document.getElementById('power-status').innerText = '-- V / -- mA';
            }
        }
        const time = new Date((nodeData?.received_at || data.timestamp) * 1000);
        const statusEl = document.getElementById('update-time');
        statusEl.innerText = nodeData?.stale ? t('feeding_stale') : t('last_synced', { time: time.toLocaleTimeString().toLowerCase() });
        statusEl.style.color = '';
    } catch (e) {
        if (reqGen !== sensorReqGen) return;
        // fetch 抛异常 = 网络层就没通，与 404 无关，可以放心提示
        console.error(e);
        showConnectionLost();
    }
}

/** 状态栏转为断连提示。数据卡片保留上次数值——
 *  没有这个提示的话，用户无法分辨"数据没变"和"已经断了"。 */
function showConnectionLost() {
    const statusEl = document.getElementById('update-time');
    if (!statusEl) return;
    statusEl.innerText = t('conn_lost');
    statusEl.style.color = 'var(--danger)';
}

export async function triggerWatering() {
    if (!getWaterKey()) return;
    const btn = document.getElementById('water-btn');
    const input = document.getElementById('water-duration');

    // 服务端会把时长钳制在 0.1–1.0（api/routers.py 的 trigger_manual_watering），
    // 但静默钳制会骗人：用户填 5 秒，界面回"浇水指令已发送"，实际只浇了 1 秒。
    // 所以在这里先钳制、告知、并把输入框改成真正生效的值。
    const raw = parseFloat(input.value);
    const wanted = Number.isFinite(raw) ? raw : WATER_DEFAULT_S;
    const duration = Math.min(WATER_MAX_S, Math.max(WATER_MIN_S, wanted));
    if (duration !== wanted) {
        showToast(t('water_clamped', { min: WATER_MIN_S, max: WATER_MAX_S }), 'info');
        input.value = duration;
    }

    btn.disabled = true; btn.innerText = t('watering_ing');
    try {
        const res = await apiWaterPost('/api/water', { duration, node_id: state.currentDevice });
        if (res.ok) { showToast(t('watering_cmd'), 'success'); setTimeout(() => { btn.innerText = t('water_btn'); btn.disabled = false; fetchAllData(false); }, 2000); }
        else throw new Error('fail');
    } catch (e) { showToast(t('water_fail'), 'error'); setTimeout(() => { btn.innerText = t('water_btn'); btn.disabled = false; }, 2000); }
}

export async function toggleLight() {
    // 仅相机所在节点在拍摄期间屏蔽手动切灯，不影响其它节点（如独立鱼缸灯）的开关
    if ((state.isCameraSyncing || state.isHDSyncing) && nodeCaps().camera) return;
    if (lightToggleInProgress) return;
    if (!getWaterKey()) return;
    const statusEl = document.getElementById('light-status');
    if (!statusEl) return;
    if (statusEl.dataset.offline === '1') {
        showToast(t('light_plug_offline'), 'error');
        return;
    }

    lightToggleInProgress = true;
    // 记下点击时的节点：请求返回前用户可能已经切到别的设备
    const nodeId = state.currentDevice;

    // 优先读 data-status 里的规范值（ON/OFF），避免中英文案或“离线”文本干扰判断
    const prevText = statusEl.innerText;
    const prevColor = statusEl.style.color;
    const prevStatus = statusEl.dataset.status || prevText.trim();
    const isCurrentlyOn = prevStatus === 'ON';
    const newStatus = isCurrentlyOn ? 'OFF' : 'ON';

    // 乐观更新：只用来填补"指令已发出、服务端还没回报"的空窗期；
    // 成功提示等后端确认受理后再弹，避免 503 离线或 409 拍照冲突时先弹假绿提示。
    optimisticLights[nodeId] = { status: newStatus, until: Date.now() + OPTIMISTIC_LIGHT_TTL_MS };
    statusEl.dataset.status = newStatus;
    statusEl.innerText = newStatus === 'ON' ? t('state_on') : t('state_off');
    statusEl.style.color = newStatus === 'ON' ? 'var(--metric-light-on)' : 'var(--text-muted)';

    try {
        const res = await apiWaterPost('/api/light', { node_id: nodeId });
        if (!res.ok) {
            let detail = '';
            try { detail = (await res.json())?.detail || ''; } catch {}
            if (res.status === 503 || (res.status === 409 && /offline/i.test(detail))) throw new Error('offline');
            if (res.status === 409) throw new Error('camera');
            throw new Error('fail');
        }
        showToast(newStatus === 'ON' ? t('light_on') : t('light_off'), 'success');
    } catch (e) {
        // 指令没发出去，服务端状态没变过——直接丢掉乐观值回到服务端真相，
        // 顺手把 DOM 恢复成点击前的样子（下一次轮询会重新渲染这张卡片）。
        // 注意不要在这里写回 currentStatus 作为新的乐观值：那等于用一个
        // 永不过期的值继续遮蔽服务端，正是本次修复要消除的问题。
        clearOptimisticLight(nodeId);
        // 30 秒轮询可能在请求在途时重绘了 #dynamic-cards，必须回滚当前 DOM 中的活节点
        if (state.currentDevice === nodeId) {
            const liveStatusEl = document.getElementById('light-status');
            if (liveStatusEl) {
                liveStatusEl.dataset.status = prevStatus;
                liveStatusEl.innerText = prevText;
                liveStatusEl.style.color = prevColor;
            }
        }
        const toastKey = e.message === 'camera'
            ? 'cam_capturing'
            : (e.message === 'offline' ? 'light_plug_offline' : 'light_fail');
        showToast(t(toastKey), 'error');
        if (e.message === 'offline') fetchAllData(false);
    }

    // 1s debounce
    setTimeout(() => { lightToggleInProgress = false; }, 1000);
}

const FEEDING_LONG_PRESS_MS = 600;
const FEEDING_MOVE_CANCEL_PX = 12;

let _feedHoldTimer = null;
let _feedHoldVisualTimer = null;
let _feedHoldCard = null;
let _feedStartX = 0;
let _feedStartY = 0;
let _feedSuppressClick = false;
let _feedSuppressTimer = null;
let _feedLastPointerType = 'mouse';
let _feedControlsBound = false;

function cancelFeedHold() {
    if (_feedHoldTimer) { clearTimeout(_feedHoldTimer); _feedHoldTimer = null; }
    if (_feedHoldVisualTimer) { clearTimeout(_feedHoldVisualTimer); _feedHoldVisualTimer = null; }
    if (_feedHoldCard) { _feedHoldCard.classList.remove('is-holding'); _feedHoldCard = null; }
}

/** 喂食卡片的长按与右键委托：
 *  - 手机/电脑左键长按（600ms）或电脑右键 → 仅在"该喂食了"时跳过今日提醒（与 ESP32 节点一致）
 *  - 拦截 contextmenu 与 selectstart，避免长按选中文字或弹出浏览器菜单 */
export function initFeedingCardControls() {
    if (_feedControlsBound) return;
    _feedControlsBound = true;

    document.addEventListener('pointerdown', (e) => {
        _feedLastPointerType = e.pointerType || 'mouse';
        if (e.button !== 0) return;
        const card = e.target?.closest?.('#feeding-card');
        if (!card || card.dataset?.feedingCanSkip !== '1') return;

        cancelFeedHold();
        if (_feedSuppressTimer) { clearTimeout(_feedSuppressTimer); _feedSuppressTimer = null; }
        _feedSuppressClick = false;
        _feedHoldCard = card;
        _feedStartX = e.clientX;
        _feedStartY = e.clientY;
        _feedHoldVisualTimer = setTimeout(() => {
            _feedHoldCard?.classList.add('is-holding');
        }, 120);
        _feedHoldTimer = setTimeout(() => {
            _feedHoldTimer = null;
            if (_feedHoldVisualTimer) { clearTimeout(_feedHoldVisualTimer); _feedHoldVisualTimer = null; }
            if (_feedHoldCard) { _feedHoldCard.classList.remove('is-holding'); _feedHoldCard = null; }
            // 按住期间一直保持拦截松手后的合成 click；改在 pointerup/pointercancel 再开启短清理定时器
            _feedSuppressClick = true;
            if (typeof navigator !== 'undefined' && navigator.vibrate) navigator.vibrate(25);
            toggleFeeding('skip');
        }, FEEDING_LONG_PRESS_MS);
    });

    document.addEventListener('pointermove', (e) => {
        if (!_feedHoldTimer) return;
        if (Math.hypot(e.clientX - _feedStartX, e.clientY - _feedStartY) > FEEDING_MOVE_CANCEL_PX) {
            cancelFeedHold();
        }
    });

    const endFeedHold = () => {
        cancelFeedHold();
        if (_feedSuppressClick) {
            if (_feedSuppressTimer) clearTimeout(_feedSuppressTimer);
            _feedSuppressTimer = setTimeout(() => { _feedSuppressClick = false; _feedSuppressTimer = null; }, 400);
        }
    };
    document.addEventListener('pointerup', endFeedHold);
    document.addEventListener('pointercancel', endFeedHold);

    document.addEventListener('contextmenu', (e) => {
        const card = e.target?.closest?.('#feeding-card');
        if (!card) return;
        e.preventDefault();
        // 移动端长按也会触发 contextmenu；仅鼠标右键在此直接跳过，触摸由长按计时器处理
        const pt = e.pointerType || _feedLastPointerType;
        if (pt === 'mouse' && card.dataset?.feedingCanSkip === '1') {
            cancelFeedHold();
            toggleFeeding('skip');
        }
    });

    document.addEventListener('selectstart', (e) => {
        if (e.target?.closest?.('#feeding-card')) e.preventDefault();
    });
}

export async function toggleFeeding(explicitAction) {
    if (!explicitAction && _feedSuppressClick) {
        _feedSuppressClick = false;
        return;
    }
    if (feedingActionInProgress) return;
    if (!getWaterKey()) return;
    const card = document.getElementById('feeding-card');
    if (!card) return;
    const action = explicitAction || card.dataset?.feedingAction;
    const prevStatus = card.dataset?.feedingStatus;
    if (action !== 'feed' && action !== 'skip' && action !== 'undo') return;
    if (action === 'skip' && card.dataset?.feedingCanSkip !== '1') return;

    feedingActionInProgress = true;
    card.classList.add('is-busy');
    const nodeId = state.currentDevice;

    try {
        const res = await apiWaterPost('/api/feeding', { node_id: nodeId, action });
        if (!res.ok) {
            let detail = '';
            try { detail = (await res.json())?.detail || ''; } catch {}
            if (res.status === 409 && /offline/i.test(detail)) throw new Error('offline');
            throw new Error('fail');
        }
        const body = await res.json();
        if (body.confirmed) {
            const msgKey = action === 'feed'
                ? 'feeding_recorded'
                : (action === 'skip'
                    ? 'feeding_skipped_ok'
                    : (prevStatus === 'skipped' ? 'feeding_skip_undone' : 'feeding_undone'));
            showToast(t(msgKey), 'success');
            if (body.snapshot && state.currentDevice === nodeId) {
                // 递增请求代数，阻止在途的旧 /api/monitor 回包覆盖刚刚确认的喂食状态
                sensorReqGen++;
                const nextNode = { ...(_lastNodeData || {}), ...body.snapshot };
                renderDynamicCards(nextNode, _lastGlobalData || {});
            }
        } else {
            showToast(t('feeding_sent'), 'info');
            setTimeout(() => fetchAllData(false), 1500);
        }
    } catch (e) {
        showToast(e.message === 'offline' ? t('feeding_offline') : t('feeding_fail'), 'error');
    } finally {
        const currentCard = document.getElementById('feeding-card');
        if (currentCard) currentCard.classList.remove('is-busy');
        setTimeout(() => { feedingActionInProgress = false; }, 600);
    }
}
