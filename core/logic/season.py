"""季节调节：按近期气温推算植物的活跃度，据此移动浇水的触发线与目标线。

纯算法，不依赖其它 core 模块。

气温只用来判断"现在是什么季节"，**不用来决定今天要不要浇**——那仍由土壤湿度决定。
用真实记录回测过按积温倒推浇水日：误差中位数 14%、最大 38%，而且基准温度设 10℃ 时，
9℃ 的冬天积温永远是 0，土却照样 5 天就干了。

活跃度 1 = 生长期，0 = 休眠期，由两个温度之间线性插值。生长温度可以**高于或低于**
休眠温度：水杉是冷了休眠（18 / 10），仙客来是热了休眠（22 / 30），同一条公式。

js/settings.js 的 seasonLines() 是本文件 lines() 的镜像，供设置页在保存前实时预览；
两边由 tests/season_cases.json 同一组用例钉住，改一边必须改另一边。
"""

WINDOW_DAYS = 14        # 单日冷暖不算换季，两周均温才算
MIN_DAYS = 3            # 有气温的天数少于此值就不下结论
MIN_BAND = 5.0          # 目标线至少比触发线高这么多，否则一浇就停、频繁启泵

MODES = ("grow", "auto", "rest")


def mean_temperature(daily, end=0, window=WINDOW_DAYS):
    """截至 end 天前的 window 天均温。daily 为 {几天前: 当日均温}；数据不足返回 None。"""
    values = [daily[d] for d in range(end, end + window) if daily.get(d) is not None]
    return sum(values) / len(values) if len(values) >= MIN_DAYS else None


def activity(mean_temp, grow_temp, rest_temp):
    """均温 → 活跃度 0–1。"""
    if grow_temp == rest_temp:
        return 1.0 if mean_temp >= grow_temp else 0.0
    return min(1.0, max(0.0, (mean_temp - rest_temp) / (grow_temp - rest_temp)))


def current_activity(cfg, mean_temp):
    """按配置的模式给出活跃度。气温数据不足时按生长期处理，即不改变用户设定的线。"""
    mode = cfg.get("season_mode", "grow")
    if mode == "rest":
        return 0.0
    if mode != "auto" or mean_temp is None:
        return 1.0
    return activity(mean_temp, float(cfg["season_grow_temp"]), float(cfg["season_rest_temp"]))


def lines(cfg, active):
    """活跃度 → (触发线, 目标线)。活跃度为 1 时原样返回用户设定的值。"""
    threshold = float(cfg["threshold"])
    target = float(cfg["target_moisture"])
    rest = 1.0 - active
    if rest <= 0:
        return threshold, target
    # 触发线不低于"疑似离土"的读数：再往下已分不清是土干了还是探头掉出来了
    floor = min(threshold, float(cfg.get("sensor_air_threshold", 15.0)))
    low = max(floor, threshold - rest * float(cfg["season_threshold_drop"]))
    high = max(min(target, low + MIN_BAND), target - rest * float(cfg["season_target_drop"]))
    return round(low, 1), round(high, 1)
