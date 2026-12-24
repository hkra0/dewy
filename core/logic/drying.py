"""估算还有几天会降到触发线。纯算法，不依赖其它 core 模块。

做法是翻旧账：把"现在 → 触发线"切成几小段，每段看最近几次变干时花了多久，取中位数
再相加。切段是因为单独一次变干往往没走完全程（调过触发线、中途手动浇过水），
但不同次的片段拼得起来。

**不要改成按当前斜率外推**。土壤刚浇完会在高位停几天才开始快速下降，斜率在前几天
几乎没有信息量：用几十次真实变干过程回测，线性 / 指数外推的平均误差约 5–10 天，
翻旧账是 0.7 天（实际还剩 4 天以上时约 1 天，略偏早）。
"""

BAND = 10.0             # 每段的湿度跨度
MAX_EXAMPLES = 3
MIN_EXAMPLES = 2
# 气温每差这么多度，变干速度差一倍（空气的蒸发能力大致如此）。不修正的话，
# 入冬后拿秋天的先例估算会明显偏早：4 天以上的误差 1.7 天，修正后 1.0 天。
DOUBLING_DEGREES = 10.0
MAX_CORRECTION = 3.0


def _first_at_or_below(segment, level):
    return next((i for i, point in enumerate(segment) if point[1] <= level), None)


def _levels(current, line):
    """current → line 之间按 BAND 的整数倍切开；离两端太近的刻度不要，免得切出碎段。"""
    levels = [current]
    mark = current // BAND * BAND
    while mark > line + BAND * 0.3:
        if current - mark > BAND * 0.3:
            levels.append(mark)
        mark -= BAND
    return levels + [line]


def _band_days(past, high, low, temp_now):
    """从 high 降到 low 要几天；先例不足返回 None。"""
    found = []
    for segment in reversed(past):
        if not segment or segment[0][1] < high:
            continue        # 那次起点就比这一段低，没有可比的
        start = _first_at_or_below(segment, high)
        end = _first_at_or_below(segment, low)
        if start is None or end is None:
            continue
        days = segment[end][0] - segment[start][0]
        temps = [p[2] for p in segment[start:end + 1] if p[2] is not None]
        if temps and temp_now is not None:
            factor = 2 ** ((sum(temps) / len(temps) - temp_now) / DOUBLING_DEGREES)
            days *= min(MAX_CORRECTION, max(1 / MAX_CORRECTION, factor))
        found.append(days)
        if len(found) >= MAX_EXAMPLES:
            break
    if len(found) < MIN_EXAMPLES:
        return None
    found.sort()
    mid = len(found) // 2
    return found[mid] if len(found) % 2 else (found[mid - 1] + found[mid]) / 2.0


def days_until(past, current, line, temp_now=None):
    """past：以往的变干过程（旧 → 新），每段是 [(天, 湿度, 气温或 None)]。

    没有足够的先例（例如触发线刚调到从没到过的低位）时返回 None，不硬猜。
    """
    if current <= line:
        return 0.0
    levels = _levels(current, line)
    total = 0.0
    for high, low in zip(levels, levels[1:]):
        days = _band_days(past, high, low, temp_now)
        if days is None:
            return None
        total += days
    return total


def recent_temperature(segment, points=48):
    """正在进行的这段里最近的气温（按小时一个点，默认两天）；没有气温返回 None。"""
    temps = [p[2] for p in segment[-points:] if p[2] is not None]
    return sum(temps) / len(temps) if temps else None
