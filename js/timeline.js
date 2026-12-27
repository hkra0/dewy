// 照片时间轴播放器与延时导出。
import { t } from './i18n.js';
import { showToast } from './ui.js';
import { state, getViewerKey, nodeCaps } from './state.js';
import { apiGet, apiViewerPost, bust } from './api.js';

let tlPhotos = [];
let tlCurrentIdx = -1;
let tlPlaying = false;
let tlInterval = null;
let tlSpeed = 500;
const tlThumbCache = new Map();
const tlFetching = new Map();
let tlLastFetchTime = 0;
let fullPhotoBlobUrl = null;
let tlVisBound = false;

export function stopTimelinePlay() {
    if (!tlPlaying) return;
    clearInterval(tlInterval);
    tlInterval = null;
    tlPlaying = false;
    const btn = document.getElementById('tl-play-btn');
    if (btn) btn.innerHTML = "&#9654;";
}

export function invalidatePhotoTimeline() {
    tlLastFetchTime = 0;
}

function bindTimelineVisibilityPause() {
    if (tlVisBound || typeof document === 'undefined' || !document.addEventListener) return;
    tlVisBound = true;
    document.addEventListener('visibilitychange', () => {
        if (document.visibilityState === 'hidden') stopTimelinePlay();
    });
}

export function getPhotoVersion(photo) {
    if (!photo) return '';
    return encodeURIComponent(`${photo.timestamp || ''}_${photo.size || ''}_${photo.thumb_size || ''}`);
}

export async function loadPhotoTimeline(forceFetch = false) {
    if (!getViewerKey() || !nodeCaps().daily_photo) return;
    bindTimelineVisibilityPause();

    const loadingEl = document.getElementById('timeline-loading');
    const imgEl = document.getElementById('timeline-img');
    const dateEl = document.getElementById('timeline-date');
    const emptyEl = document.getElementById('timeline-empty');
    const slider = document.getElementById('tl-slider');
    const counter = document.getElementById('tl-counter');

    if (!forceFetch && tlPhotos.length > 0 && Date.now() - tlLastFetchTime < 300000) {
        renderTimelineFrame(tlCurrentIdx);
        return;
    }
    if (tlPhotos.length === 0 || !imgEl.getAttribute('src')) {
        if (emptyEl) emptyEl.classList.add('hidden');
        if (loadingEl) loadingEl.classList.remove('hidden');
    }
    let loadError = false;
    try {
        const res = await apiGet('/api/photos');
        if (res.ok) {
            const list = await res.json();
            // Reverse to chronological order (oldest -> newest for timeline play)
            const newPhotos = Array.isArray(list) ? list.reverse() : [];
            newPhotos.forEach(p => {
                const oldP = tlPhotos.find(old => old.date === p.date);
                if (oldP && getPhotoVersion(oldP) !== getPhotoVersion(p) && tlThumbCache.has(p.date)) {
                    URL.revokeObjectURL(tlThumbCache.get(p.date));
                    tlThumbCache.delete(p.date);
                }
            });
            tlPhotos = newPhotos;
            tlLastFetchTime = Date.now();
        } else if (res.status !== 404) {
            loadError = true;
        }
    } catch (e) {
        console.error("Failed to load photo list", e);
        loadError = true;
    }

    if (tlPhotos.length === 0) {
        if (loadingEl) loadingEl.classList.add('hidden');
        imgEl.src = "";
        dateEl.innerText = "";
        if (emptyEl) {
            emptyEl.innerText = loadError ? t('load_failed') : t('no_photos');
            emptyEl.classList.remove('hidden');
        }
        slider.max = "0";
        slider.value = "0";
        counter.innerText = "0 / 0";
        stopTimelinePlay();
        return;
    }

    if (emptyEl) emptyEl.classList.add('hidden');
    slider.min = "0";
    slider.max = String(tlPhotos.length - 1);
    if (tlCurrentIdx >= tlPhotos.length || tlCurrentIdx < 0) {
        tlCurrentIdx = tlPhotos.length - 1; // Default to newest photo
    }
    renderTimelineFrame(tlCurrentIdx);
}

function fetchThumb(date) {
    if (tlThumbCache.has(date)) return Promise.resolve();
    if (tlFetching.has(date)) return tlFetching.get(date);
    const task = (async () => {
        try {
            const photo = tlPhotos.find(p => p.date === date);
            const ver = getPhotoVersion(photo);
            const res = await apiGet(`/api/photos/${date}?thumb=1${ver ? '&v=' + ver : ''}`);
            if (res.ok) {
                const blob = await res.blob();
                const url = URL.createObjectURL(blob);
                tlThumbCache.set(date, url);
                // 真正按 LRU 淘汰最久未用且非当前帧的缩略图，防止缓存无限增长
                const currentDate = tlPhotos[tlCurrentIdx]?.date;
                while (tlThumbCache.size > 20) {
                    let evicted = false;
                    for (const key of tlThumbCache.keys()) {
                        if (key !== currentDate) {
                            URL.revokeObjectURL(tlThumbCache.get(key));
                            tlThumbCache.delete(key);
                            evicted = true;
                            break;
                        }
                    }
                    if (!evicted) break;
                }
            }
        } catch (e) {
            console.error(`Failed to fetch thumb for ${date}`, e);
        } finally {
            tlFetching.delete(date);
        }
    })();
    tlFetching.set(date, task);
    return task;
}

export async function renderTimelineFrame(idx) {
    if (idx < 0 || idx >= tlPhotos.length) return;
    tlCurrentIdx = idx;
    const photo = tlPhotos[idx];

    document.getElementById('tl-slider').value = idx;
    document.getElementById('tl-counter').innerText = `${idx + 1} / ${tlPhotos.length}`;
    document.getElementById('timeline-date').innerText = photo.date;

    const prevBtn = document.getElementById('tl-prev-btn');
    const nextBtn = document.getElementById('tl-next-btn');
    if (prevBtn) prevBtn.disabled = idx === 0;
    if (nextBtn) nextBtn.disabled = idx === tlPhotos.length - 1;

    const imgEl = document.getElementById('timeline-img');
    // alt 不能留空串：这张图是页面主内容，不是装饰
    imgEl.alt = `${t('photo_log')} ${photo.date}`;
    const loadingEl = document.getElementById('timeline-loading');
    const emptyEl = document.getElementById('timeline-empty');
    if (emptyEl) emptyEl.classList.add('hidden');

    if (tlThumbCache.has(photo.date)) {
        const cached = tlThumbCache.get(photo.date);
        // 刷新 LRU 顺序
        tlThumbCache.delete(photo.date);
        tlThumbCache.set(photo.date, cached);
        if (loadingEl) loadingEl.classList.add('hidden');
        imgEl.src = cached;
    } else {
        if (!imgEl.getAttribute('src') && loadingEl) loadingEl.classList.remove('hidden');
        await fetchThumb(photo.date);
        if (tlCurrentIdx === idx) {
            if (loadingEl) loadingEl.classList.add('hidden');
            if (tlThumbCache.has(photo.date)) {
                imgEl.src = tlThumbCache.get(photo.date);
            } else if (!imgEl.getAttribute('src') && emptyEl) {
                emptyEl.innerText = t('load_failed');
                emptyEl.classList.remove('hidden');
            }
        }
    }

    const n = tlPhotos.length;
    if (tlCurrentIdx !== idx || n <= 1) return;

    // Preload up to 3 frames ahead and 3 frames behind (non-negative modulo avoids tlPhotos[-1] crash when n === 2)
    const maxStep = Math.min(3, n - 1);
    for (let step = 1; step <= maxStep; step++) {
        const fwdIdx = (idx + step) % n;
        if (!tlThumbCache.has(tlPhotos[fwdIdx].date)) fetchThumb(tlPhotos[fwdIdx].date);

        const bwdIdx = ((idx - step) % n + n) % n;
        if (!tlThumbCache.has(tlPhotos[bwdIdx].date)) fetchThumb(tlPhotos[bwdIdx].date);
    }
}

export function toggleTimelinePlay() {
    const btn = document.getElementById('tl-play-btn');
    if (tlPlaying) {
        stopTimelinePlay();
    } else {
        if (tlPhotos.length <= 1) return;
        tlPlaying = true;
        if (btn) btn.innerHTML = "&#10074;&#10074;";
        if (tlCurrentIdx === tlPhotos.length - 1) {
            tlCurrentIdx = 0;
            renderTimelineFrame(0);
        }
        tlInterval = setInterval(() => {
            if (tlCurrentIdx < tlPhotos.length - 1) {
                renderTimelineFrame(tlCurrentIdx + 1);
            } else {
                stopTimelinePlay(); // Auto stop at end
            }
        }, tlSpeed);
    }
}

export function seekTimeline(val) {
    const idx = parseInt(val, 10);
    if (!isNaN(idx)) {
        renderTimelineFrame(idx);
    }
}

export function navTimeline(dir) {
    if (tlPlaying) toggleTimelinePlay();
    const nextIdx = tlCurrentIdx + dir;
    if (nextIdx >= 0 && nextIdx < tlPhotos.length) {
        renderTimelineFrame(nextIdx);
    }
}

export function setTimelineSpeed(ms) {
    tlSpeed = parseInt(ms, 10);
    if (tlPlaying) {
        clearInterval(tlInterval);
        tlInterval = setInterval(() => {
            if (tlCurrentIdx < tlPhotos.length - 1) {
                renderTimelineFrame(tlCurrentIdx + 1);
            } else {
                toggleTimelinePlay();
            }
        }, tlSpeed);
    }
}

const GIF_MAX_FRAMES = 120;

let exportPollTimer = null;
let exportPollGen = 0;
let exportPollErrors = 0;
let exportModalGen = 0;
let currentExportStatus = null;

function formatFileSize(bytes) {
    if (!bytes || bytes <= 0) return '0 B';
    const k = 1024;
    const sizes = ['B', 'KB', 'MB', 'GB'];
    const i = Math.floor(Math.log(bytes) / Math.log(k));
    return parseFloat((bytes / Math.pow(k, i)).toFixed(1)) + ' ' + sizes[i];
}

function showExportView(viewName) {
    const formEl = document.getElementById('export-modal-form');
    const progressEl = document.getElementById('export-modal-progress');
    const completedEl = document.getElementById('export-modal-completed');
    const footerEl = document.getElementById('export-modal-footer');
    const submitBtn = document.getElementById('export-submit-btn');

    if (formEl) formEl.classList.toggle('hidden', viewName !== 'form');
    if (progressEl) progressEl.classList.toggle('hidden', viewName !== 'progress');
    if (completedEl) completedEl.classList.toggle('hidden', viewName !== 'completed');
    if (footerEl) footerEl.classList.toggle('hidden', viewName !== 'form');

    if (viewName === 'form' && submitBtn) {
        submitBtn.disabled = false;
        submitBtn.innerText = t('start_export');
    }
}

function updateExportProgressUI(statusData) {
    const progressBar = document.getElementById('export-progress-bar');
    const counterEl = document.getElementById('export-progress-counter');
    const statusText = document.getElementById('export-status-text');

    const progress = statusData.progress || { current: 0, total: 0, percent: 0 };
    const percent = Math.min(100, Math.max(0, progress.percent || 0));

    if (progressBar) progressBar.style.width = `${percent}%`;
    if (counterEl) {
        if (progress.total > 0) {
            counterEl.innerText = t('export_frames_progress', {
                current: progress.current,
                total: progress.total,
                percent: percent
            });
        } else {
            counterEl.innerText = `${percent}%`;
        }
    }
    if (statusText) {
        statusText.innerText = t('export_in_progress', { percent });
    }
}

function updateExportCompletedUI(statusData) {
    const fileNameEl = document.getElementById('export-file-name');
    const fileSizeEl = document.getElementById('export-file-size');

    if (fileNameEl) {
        fileNameEl.innerText = statusData.filename || 'dewy_timelapse.mp4';
    }
    if (fileSizeEl) {
        const sizeStr = formatFileSize(statusData.file_size);
        fileSizeEl.innerText = t('export_file_size', { size: sizeStr });
    }
}

export async function pollExportStatus({ fromPoll = false } = {}) {
    const modalGen = exportModalGen;
    try {
        const res = await apiGet('/api/photos/export/status');
        if (!res.ok) return null;
        const data = await res.json();
        currentExportStatus = data;
        exportPollErrors = 0;

        const modal = document.getElementById('export-modal');
        const isModalOpen = modal && !modal.classList.contains('hidden');
        const modalUnchanged = (modalGen === exportModalGen);

        if (data.status === 'running') {
            if (isModalOpen && modalUnchanged) {
                showExportView('progress');
                updateExportProgressUI(data);
            }
        } else if (data.status === 'completed') {
            if (fromPoll) stopExportPolling();
            if (isModalOpen && modalUnchanged) {
                showExportView('completed');
                updateExportCompletedUI(data);
            } else if (fromPoll) {
                showToast(t('export_completed_toast'), 'success');
                if ('Notification' in window && Notification.permission === 'granted') {
                    new Notification(t('export_notif_title'), {
                        body: t('export_notif_body'),
                    });
                }
            }
        } else if (data.status === 'failed') {
            if (fromPoll) stopExportPolling();
            if (isModalOpen && modalUnchanged) {
                showExportView('form');
            }
            // 仅在轮询观察到本次任务失败时弹错，避免每次打开导出弹窗都重复弹历史旧错误
            if (fromPoll) {
                showToast(t('export_fail', { msg: data.error || 'Unknown error' }), 'error');
            }
        } else {
            // idle
            if (fromPoll) stopExportPolling();
            if (isModalOpen && modalUnchanged) {
                showExportView('form');
            }
        }
        return data;
    } catch (e) {
        console.error("Failed to poll export status", e);
        return null;
    }
}

export function startExportPolling() {
    stopExportPolling();
    const gen = ++exportPollGen;
    exportPollErrors = 0;

    const scheduleNext = (delayMs) => {
        if (gen !== exportPollGen) return;
        exportPollTimer = setTimeout(async () => {
            if (gen !== exportPollGen) return;
            const data = await pollExportStatus({ fromPoll: true });
            if (gen !== exportPollGen) return;
            if (!data) {
                exportPollErrors++;
                if (exportPollErrors >= 5) {
                    stopExportPolling();
                    showToast(t('load_failed'), 'error');
                    return;
                }
                scheduleNext(Math.min(10000, 1500 * exportPollErrors));
            } else if (data.status === 'running') {
                const hidden = typeof document !== 'undefined' && document.visibilityState === 'hidden';
                scheduleNext(hidden ? 4000 : 1200);
            }
        }, delayMs);
    };
    scheduleNext(1000);
}

export function stopExportPolling() {
    exportPollGen++;
    if (exportPollTimer) {
        clearTimeout(exportPollTimer);
        exportPollTimer = null;
    }
}

export async function openExportModal() {
    if (!tlPhotos || tlPhotos.length === 0) return;
    if (tlPlaying) toggleTimelinePlay();

    const modal = document.getElementById('export-modal');
    if (!modal) return;

    const myGen = ++exportModalGen;
    modal.classList.remove('hidden');

    // 若浏览器支持通知且尚未决定，静默请求授权（兼容旧版 Safari 回调式 API 返回 undefined）
    if (typeof window !== 'undefined' && 'Notification' in window && Notification.permission === 'default') {
        try { Promise.resolve(Notification.requestPermission()).catch(() => {}); } catch {}
    }

    // 默认速度重置为 4 FPS
    const speedSelect = document.getElementById('export-speed-select');
    if (speedSelect && !speedSelect.value) speedSelect.value = "4";

    // 检查当前后端任务状态（不带 fromPoll，防止重放历史错误提示或误发后台完成通知）
    const statusData = await pollExportStatus({ fromPoll: false });
    if (myGen !== exportModalGen || modal.classList.contains('hidden')) return;
    if (statusData && statusData.status === 'running') {
        showExportView('progress');
        updateExportProgressUI(statusData);
        startExportPolling();
    } else if (statusData && statusData.status === 'completed') {
        showExportView('completed');
        updateExportCompletedUI(statusData);
    } else {
        showExportView('form');
    }
}

export function closeExportModal() {
    exportModalGen++;
    const modal = document.getElementById('export-modal');
    if (modal) modal.classList.add('hidden');
}

export function onExportFormatChange() {
    // 预留格式切换事件处理
}

export async function submitExport() {
    if (!tlPhotos || tlPhotos.length === 0) return;
    exportModalGen++;

    const format = document.querySelector('input[name="export-format"]:checked')?.value || 'mp4';
    const quality = document.querySelector('input[name="export-quality"]:checked')?.value || 'hd';
    const fps = parseFloat(document.getElementById('export-speed-select')?.value || '4');
    const watermark = document.getElementById('export-watermark-check')?.checked ?? true;

    showExportView('progress');
    const progressBar = document.getElementById('export-progress-bar');
    const counterEl = document.getElementById('export-progress-counter');
    const statusText = document.getElementById('export-status-text');

    if (progressBar) progressBar.style.width = '0%';
    if (counterEl) counterEl.innerText = '0%';
    if (statusText) statusText.innerText = t('export_generating');

    try {
        const payload = {
            format,
            quality,
            fps,
            watermark,
            max_frames: GIF_MAX_FRAMES
        };

        const res = await apiViewerPost('/api/photos/export', payload);
        if (res.status === 409) {
            showToast(t('export_busy'), 'warning');
            startExportPolling();
            return;
        }
        if (!res.ok) {
            let errMsg = 'Server error';
            try {
                const errData = await res.json();
                errMsg = errData.detail || errData.error || errMsg;
            } catch (_) {
                errMsg = `HTTP ${res.status}`;
            }
            throw new Error(errMsg);
        }

        const data = await res.json();
        if (data && data.status === 'completed') {
            currentExportStatus = data;
            showExportView('completed');
            updateExportCompletedUI(data);
            showToast(t('export_completed_toast'), 'success');
            await downloadLatestExport();
            return;
        }

        showToast(t('export_started_toast'), 'info');
        startExportPolling();

    } catch (e) {
        console.error("Export start failed:", e);
        showToast(t('export_fail', { msg: e.message }), 'error');
        showExportView('form');
    }
}

export async function downloadLatestExport() {
    const downloadBtn = document.getElementById('export-download-btn');
    if (downloadBtn) downloadBtn.disabled = true;

    try {
        const res = await apiGet(bust('/api/photos/export/download'));
        if (!res.ok) {
            throw new Error(`Download failed: HTTP ${res.status}`);
        }

        const blob = await res.blob();
        const ext = currentExportStatus?.format || 'mp4';
        const mime = ext === 'mp4' ? 'video/mp4' : 'image/gif';
        const fileName = currentExportStatus?.filename || `dewy_timelapse_${new Date().toISOString().slice(0, 10)}.${ext}`;

        // 移动端优先唤起系统原生分享（iOS 可直接存入相册）
        if (navigator.canShare && navigator.canShare({ files: [new File([blob], fileName, { type: mime })] })) {
            try {
                await navigator.share({
                    files: [new File([blob], fileName, { type: mime })],
                    title: fileName,
                });
                showToast(t('export_success'), 'success');
                closeExportModal();
                return;
            } catch (shareErr) {
                if (shareErr.name === 'AbortError') {
                    return;
                }
            }
        }

        // 桌面端使用 a 标签下载兜底
        const blobUrl = URL.createObjectURL(blob);
        const a = document.createElement('a');
        a.href = blobUrl;
        a.download = fileName;
        document.body.appendChild(a);
        a.click();
        document.body.removeChild(a);
        setTimeout(() => URL.revokeObjectURL(blobUrl), 15000);
        showToast(t('export_success'), 'success');

    } catch (e) {
        console.error("Download failed:", e);
        showToast(t('export_fail', { msg: e.message }), 'error');
    } finally {
        if (downloadBtn) downloadBtn.disabled = false;
    }
}

export function resetExportForm() {
    exportModalGen++;
    showExportView('form');
}

export function initExportModalDismiss() {
    const modal = document.getElementById('export-modal');
    if (!modal) return;

    document.addEventListener('keydown', (e) => {
        if (e.key === 'Escape' && !modal.classList.contains('hidden')) {
            closeExportModal();
        }
    });

    modal.addEventListener('click', (e) => {
        if (e.target === modal) closeExportModal();
    });
}

// 保留兼容别名
export const exportTimelineGIF = openExportModal;

export async function viewFullPhoto() {
    if (!tlPhotos || tlPhotos.length === 0 || tlCurrentIdx < 0 || tlCurrentIdx >= tlPhotos.length) return;
    const photo = tlPhotos[tlCurrentIdx];
    const reqGen = ++state.hdModalGen;
    const modal = document.getElementById('hd-modal');
    const loader = document.getElementById('hd-loader');
    const statusText = document.getElementById('hd-status');
    const hdImg = document.getElementById('hd-img');
    const hdTs = document.getElementById('hd-timestamp');

    if (tlPlaying) toggleTimelinePlay();

    hdImg.onload = null;
    hdImg.onerror = null;
    modal.style.display = 'flex';
    hdImg.style.display = 'none';
    hdTs.classList.add('hidden');
    loader.style.display = 'block';
    statusText.innerText = t('chart_loading');
    statusText.style.display = 'block';
    statusText.style.color = '';

    try {
        const ver = getPhotoVersion(photo);
        const res = await apiGet(`/api/photos/${photo.date}?thumb=0${ver ? '&v=' + ver : ''}`);
        if (reqGen !== state.hdModalGen || modal.style.display !== 'flex') return;
        if (!res.ok) throw new Error('failed to load full photo');
        const blob = await res.blob();
        if (reqGen !== state.hdModalGen || modal.style.display !== 'flex') return;
        hdImg.onload = () => {
            if (reqGen !== state.hdModalGen || modal.style.display !== 'flex') return;
            statusText.style.display = 'none';
            loader.style.display = 'none';
            hdImg.style.display = 'block';
            hdTs.innerText = photo.date;
            hdTs.classList.remove('hidden');
        };
        hdImg.onerror = () => {
            if (reqGen !== state.hdModalGen || modal.style.display !== 'flex') return;
            loader.style.display = 'none';
            statusText.style.display = 'block';
            statusText.innerText = t('fail_hd');
            statusText.style.color = 'var(--danger)';
        };
        if (fullPhotoBlobUrl) URL.revokeObjectURL(fullPhotoBlobUrl);
        fullPhotoBlobUrl = URL.createObjectURL(blob);
        hdImg.src = fullPhotoBlobUrl;
    } catch (e) {
        if (reqGen !== state.hdModalGen || modal.style.display !== 'flex') return;
        loader.style.display = 'none';
        statusText.style.display = 'block';
        statusText.innerText = t('fail_hd');
        statusText.style.color = 'var(--danger)';
    }
}
