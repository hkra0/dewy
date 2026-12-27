// 轻量 UI 反馈。无依赖。

/** 让 role="button" 的元素支持 Enter/Space。
 *
 *  原生 <button> 自带这个行为，但摄像头预览是 <img>、照片查看器和补光灯卡片
 *  是 <div>，都只有 onclick。用一个委托到 document 的监听器统一兜住，
 *  连 dashboard.js 每轮重新生成的灯卡片也一并覆盖，无需在渲染处重复绑定。
 *
 *  只认 role="button"：普通 div 加了 onclick 但没声明 role，说明它本来
 *  也没打算被当成控件，不该抢 Enter/Space。 */
export function initKeyboardActivation() {
    document.addEventListener('keydown', (e) => {
        if (e.key !== 'Enter' && e.key !== ' ') return;
        const el = e.target.closest && e.target.closest('[role="button"]');
        if (!el) return;
        e.preventDefault();   // 空格默认是翻页
        el.click();
    });
}

/** 界面上的数值统一走这里：默认最多一位小数，不补尾随 0。
 *  本地传感器在服务端已取整，ESP32 节点上报的是原始浮点（18.9375），
 *  历史图表里的额外指标也没取整——各处自己拼字符串，精度就各不相同。
 *  非数值原样返回。 */
export function fmtNum(v, digits = 1) {
    if (typeof v === 'number') {
        if (!Number.isFinite(v)) return '--';
        const f = 10 ** digits;
        return String(Math.round(v * f) / f);
    }
    return v;
}

/** 拼进 innerHTML 的文本必须先过这里。
 *
 *  额外指标的标签来自字段名，而字段名可能来自 MQTT 节点上报的 JSON——
 *  那是网络上来的数据，不该被当作可信标记直接插进 DOM。 */
export function escapeHtml(str) {
    return String(str).replace(/[&<>"']/g, ch => ({
        '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
    }[ch]));
}

export function showToast(message, type = 'info') {
    const container = document.getElementById('toast-container');
    if (!container) return;
    const toast = document.createElement('div');
    toast.className = `toast ${type}`;
    toast.innerText = message;
    container.appendChild(toast);
    setTimeout(() => {
        if (toast.parentNode) {
            toast.parentNode.removeChild(toast);
        }
    }, 3000);
}
