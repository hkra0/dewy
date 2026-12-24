"""浇水响应模型：由历史浇水记录预测"现在停泵，2–3 小时后会稳定在多少"。

纯算法模块，只用标准库、不碰 config / database / state，可离线回放验证。

为什么不能直接拿实时读数和目标比
================================

停泵瞬间的读数与真正的稳态之间有一段差，而且**差多少取决于浇了多少**：

- 出水口离探头近：水先积在探头附近，读数冲高，随后向四周散开而回落。
  实测同一盆：1 个脉冲冲高约 30 点、只留下约 15 点；3 个以上脉冲冲高
  约 37 点、几乎全部留下。用一个固定的"回落量"去修正，两头总有一头是错的。
- 出水口离探头远：水还没走到探头，读数几乎不动，实际浇下去的量已经够了。

所以按每个节点自己的历史学一条曲线，自变量是累计泵时长（秒）。换水管、挪探头、
换土之后不需要手工调参：新样本权重更高，几次浇水之后曲线自己跟过去。

两种模式（由样本自动判定）
==========================

- ``ratio``：探头跟得上。学"留存比" = 稳态上升 / 瞬时上升，
  预测 = 浇前 + 瞬时上升 × 留存比。实时读数仍参与计算，
  所以水瓶快空、流量变小时预测会跟着变小，不会误以为浇够了。
- ``dose``：探头明显滞后，瞬时读数没有信息量。学"泵时长 → 稳态上升"，
  预测只看已经泵了多少秒。

样本不足时返回 None，调用方退回"读数到目标就停"的原始闭环。
"""

MIN_SAMPLES = 2             # 少于这么多有效样本时不预测
MIN_VALID_RISE = 3.0        # 稳态上升低于此值的会话视为没进水，不当样本
RECENCY_HALF_LIFE_DAYS = 14.0
LAG_RATIO = 1.6             # 留存比中位数高于此值 = 瞬时读数只看到不到六成，判为滞后
MIN_INSTANT_RISE = 5.0      # 瞬时上升低于此值时比值没有意义（分母太小）
MAX_RATIO = 2.0


def weighted_median(pairs):
    """[(值, 权重), ...] 的加权中位数。"""
    pairs = sorted(pairs)
    half = sum(w for _, w in pairs) / 2.0
    acc = 0.0
    for value, weight in pairs:
        acc += weight
        if acc >= half:
            return value
    return pairs[-1][0]


def _curve(points, bucket_sec):
    """[(秒, 值, 权重)] 按泵时长分桶取加权中位数，返回升序 [(秒, 值), ...]。"""
    buckets = {}
    for sec, value, weight in points:
        buckets.setdefault(max(1, round(sec / bucket_sec)), []).append((sec, value, weight))
    curve = []
    for key in sorted(buckets):
        items = buckets[key]
        total = sum(w for _, _, w in items)
        curve.append((sum(s * w for s, _, w in items) / total,
                      weighted_median([(v, w) for _, v, w in items])))
    return curve


def _interpolate(curve, sec):
    """区间内线性插值；调用方保证 sec 落在曲线两端之间。"""
    for (s0, v0), (s1, v1) in zip(curve, curve[1:]):
        if s0 <= sec <= s1:
            return v0 if s1 == s0 else v0 + (v1 - v0) * (sec - s0) / (s1 - s0)
    return curve[-1][1]


class ResponseModel:
    """某个节点当前的浇水响应。用 fit() 构造。"""

    def __init__(self, mode, curve, samples, pulse_sec, instant_rise):
        self.mode = mode
        self.curve = curve
        self.samples = samples
        self.pulse_sec = pulse_sec
        self.instant_rise = instant_rise      # 历史瞬时上升的典型值，供空转判定

    def predict(self, before, current, seconds):
        """已泵 seconds 秒、实时读数 current 时，预测稳定后的湿度（0–100）。"""
        rise = max(0.0, current - before)
        if self.mode == "dose":
            predicted = max(self._dose_rise(seconds), rise)
        else:
            predicted = rise * self._ratio(seconds)
        return max(0.0, min(100.0, before + predicted))

    def _ratio(self, seconds):
        first, last = self.curve[0], self.curve[-1]
        if seconds <= first[0]:
            return first[1]
        if seconds <= last[0]:
            return _interpolate(self.curve, seconds)
        # 超出见过的最大泵时长：脉冲越多、经过的时间越久，瞬时水峰的占比越小，
        # 留存比趋近 1。沿用端点的低比值会低估稳态、继续泵下去——正是过浇的来源。
        if last[1] >= 1.0:
            return last[1]
        progress = min(1.0, (seconds - last[0]) / (2.0 * self.pulse_sec))
        return last[1] + (1.0 - last[1]) * progress

    def _dose_rise(self, seconds):
        first, last = self.curve[0], self.curve[-1]
        if seconds < first[0]:
            return first[1] * seconds / first[0]
        if seconds <= last[0]:
            return _interpolate(self.curve, seconds)
        # 外推按正比放大。真实响应会饱和，所以这里偏高估 = 偏早停，是安全的一侧。
        return last[1] * seconds / last[0]


def fit(samples, pulse_sec):
    """由历史样本拟合响应模型；有效样本不足时返回 None。

    samples: [{"seconds", "before", "after", "settled", "age_days"}, ...]
    """
    pulse_sec = max(0.1, float(pulse_sec))
    valid = []
    for s in samples or []:
        try:
            seconds, before = float(s["seconds"]), float(s["before"])
            after, settled = float(s["after"]), float(s["settled"])
            age = max(0.0, float(s.get("age_days", 0.0)))
        except (KeyError, TypeError, ValueError):
            continue
        if seconds <= 0 or settled - before < MIN_VALID_RISE:
            continue
        valid.append((seconds, after - before, settled - before,
                      0.5 ** (age / RECENCY_HALF_LIFE_DAYS)))
    if len(valid) < MIN_SAMPLES:
        return None

    # 分母过小的样本给不出比值，但它本身就是"滞后"的证据，按上限计入模式判定
    typical_ratio = weighted_median([
        (settled / instant if instant >= MIN_INSTANT_RISE else MAX_RATIO, w)
        for _, instant, settled, w in valid])
    instant_rise = weighted_median([(instant, w) for _, instant, _, w in valid])

    if typical_ratio > LAG_RATIO:
        points = [(sec, settled, w) for sec, _, settled, w in valid]
        return ResponseModel("dose", _curve(points, pulse_sec), len(valid), pulse_sec, instant_rise)

    points = [(sec, min(MAX_RATIO, settled / instant), w)
              for sec, instant, settled, w in valid if instant >= MIN_INSTANT_RISE]
    return ResponseModel("ratio", _curve(points, pulse_sec), len(valid), pulse_sec, instant_rise)


def should_stop(predicted, previous_predicted, target):
    """本脉冲后该不该停：停在离目标最近的那一侧，而不是一定要越过目标。

    脉冲是离散的。只差一点就到目标时再打一个完整脉冲，会比现在停下偏得更远。
    以上一个脉冲带来的增量估计下一个（响应逐渐饱和，下一个只会更小，
    取六成作门槛偏向早停）。
    """
    if predicted >= target:
        return True
    step = predicted - previous_predicted
    return step > 0 and (target - predicted) < 0.4 * step
