"""季节调节（活跃度 → 浇水线）与"约几天后浇水"的估算。"""

import json
import pathlib
import unittest
from datetime import datetime
from unittest.mock import MagicMock, patch

import tests  # noqa: F401 — 加载 core 桩
import core.config as config
import core.database as db
import core.state as state
from core.logic import drying, season, soil_abc, watering
from tests.test_watering_response import (
    REAL_SAMPLES, ResponseSampleQueryTest, WateringCase, _load_real)

CASES = json.loads((pathlib.Path(__file__).parent / "season_cases.json").read_text())


class SeasonAlgorithmTest(unittest.TestCase):

    def test_shared_cases(self):
        for case in CASES["cases"]:
            with self.subTest(case["name"]):
                cfg = {**CASES["base"], **case.get("cfg", {})}
                active = season.current_activity(cfg, case["temp"])
                self.assertEqual([active, *season.lines(cfg, active)], case["expect"])

    def test_defaults_match_the_base_case(self):
        defaults = _load_real("tests._real_config_season", "config.py").WATER_DEFAULTS
        self.assertEqual(defaults["season_mode"], "grow")      # 升级后不能擅自改变浇水
        for key in ("season_grow_temp", "season_rest_temp", "season_threshold_drop", "season_target_drop"):
            self.assertEqual(defaults[key], CASES["base"][key])

    def test_mean_needs_enough_days(self):
        self.assertIsNone(season.mean_temperature({}))
        self.assertIsNone(season.mean_temperature({0: 5.0, 1: 5.0}))
        self.assertEqual(season.mean_temperature({0: 5.0, 1: 6.0, 5: 7.0}), 6.0)

    def test_one_cold_snap_does_not_change_the_season(self):
        daily = {d: 20.0 for d in range(14)}
        daily[0] = 0.0
        self.assertGreater(season.activity(season.mean_temperature(daily), 18, 10), 0.99)

    def test_old_days_fall_out_of_the_window(self):
        daily = {**{d: 8.0 for d in range(14)}, **{d: 25.0 for d in range(14, 40)}}
        self.assertEqual(season.mean_temperature(daily), 8.0)
        self.assertEqual(season.mean_temperature(daily, end=14), 25.0)


class SeasonalCase(WateringCase):
    def setUp(self):
        super().setUp()
        self.cfg.update(season_mode="auto", season_grow_temp=18, season_rest_temp=10,
                        season_threshold_drop=10, season_target_drop=10, sensor_air_threshold=15)
        self.set_temp(8.0)
        db.query_dry_downs = MagicMock(return_value=[])
        watering.clear_forecast_cache()

    @staticmethod
    def set_temp(temp):
        db.query_daily_temperature = MagicMock(return_value={d: temp for d in range(14)})


class SeasonalWateringTest(SeasonalCase):

    def check(self, soil):
        with patch.object(watering, "pulse_watering") as pulse, \
             patch.object(watering, "can_water_now", return_value=True):
            watering.check_auto_watering("main", {"soil_moisture": soil}, datetime(2026, 12, 25, 12, 0))
        return pulse.called

    def test_dormant_plant_waits_for_a_lower_trigger(self):
        self.assertFalse(self.check(30.0))
        self.assertTrue(self.check(24.0))
        self.set_temp(25.0)
        self.assertTrue(self.check(30.0))

    def test_off_means_exactly_the_old_behaviour(self):
        self.cfg["season_mode"] = "grow"
        self.assertTrue(self.check(34.9))
        self.assertFalse(self.check(35.0))

    def test_pump_stops_at_the_lowered_target(self):
        self.cfg["overshoot_compensation"] = False
        self.assertEqual(self.water(24.0, [40.0, 51.0, 61.0]), 2)
        self.set_temp(25.0)
        state.hardware_manager.trigger_actuator.reset_mock()
        self.assertEqual(self.water(24.0, [40.0, 51.0, 61.0]), 3)

    def test_settling_model_aims_for_the_lowered_target(self):
        db.query_watering_response_samples.return_value = REAL_SAMPLES
        self.assertEqual(self.water(34.9, [62.6, 68.8, 71.9]), 1)      # 生长期要 2 个

    def test_temperature_query_failure_falls_back_to_the_users_values(self):
        db.query_daily_temperature.side_effect = RuntimeError("db locked")
        status = watering.season_status("main")
        self.assertEqual((status["threshold"], status["target"], status["mean_temp"]), (35.0, 60.0, None))

    def test_status_reports_what_is_in_effect(self):
        self.assertEqual(watering.season_status("main"),
                         {"mode": "auto", "activity": 0.0, "mean_temp": 8.0, "threshold": 25.0, "target": 50.0})

    def test_nodes_have_their_own_season(self):
        config.global_config["auto_water"]["fern"] = {**self.cfg, "season_mode": "grow"}
        self.assertEqual(watering.season_status("main")["threshold"], 25.0)
        self.assertEqual(watering.season_status("fern")["threshold"], 35.0)


class SeasonAndSoilCalibrationTest(SeasonalCase):
    """ABC 不能把冬天控水的读数当成传感器老化。"""

    def allowed(self):
        return soil_abc._allow_drier_update("main", {"window_days": 30, "drier_min_target": 85.0})[0]

    def setUp(self):
        super().setUp()
        self.cfg["target_moisture"] = 90.0

    def test_dormant_target_blocks_the_drier_update(self):
        self.assertFalse(self.allowed())
        self.cfg["season_mode"] = "grow"
        self.assertTrue(self.allowed())

    def test_early_spring_still_remembers_winter(self):
        # 均温刚回到生长期，但 30 天窗口里多数读数还是冬天控水时留下的
        db.query_daily_temperature = MagicMock(
            return_value={**{d: 20.0 for d in range(16)}, **{d: 6.0 for d in range(16, 44)}})
        self.assertEqual(watering.season_status("main")["target"], 90.0)
        self.assertFalse(self.allowed())

    def test_midsummer_allows_it(self):
        db.query_daily_temperature = MagicMock(return_value={d: 26.0 for d in range(44)})
        self.assertTrue(self.allowed())


def dry_down(*values, step=1.0, temp=None):
    return [(i * step, v, temp) for i, v in enumerate(values)]


class DryingForecastTest(unittest.TestCase):

    def test_uses_how_long_it_took_before(self):
        # 先在高位停三天再快速下降：按前几天的斜率外推会得到几十天
        past = [dry_down(73, 72, 71, 70, 60, 50, 40, 34)] * 3
        self.assertEqual(drying.days_until(past, 71.5, 35.0), 5.0)
        self.assertEqual(drying.days_until(past, 50.0, 35.0), 2.0)

    def test_prefers_recent_examples(self):
        fast, slow = dry_down(70, 50, 30), dry_down(70, 60, 50, 40, 30)
        self.assertEqual(drying.days_until([fast] * 5 + [slow] * 3, 70, 30), 4.0)

    def test_partial_dry_downs_are_stitched_together(self):
        # 触发线从 50 调到 35 之后：没有哪一次走完全程，但两头各有先例
        upper, lower = dry_down(75, 70, 60, 50), dry_down(50, 40, 34)
        self.assertEqual(drying.days_until([upper] * 2 + [lower] * 2, 70, 35), 4.0)

    def test_colder_than_the_precedents_takes_longer(self):
        past = [dry_down(70, 60, 50, 40, 30, temp=20.0)] * 3
        self.assertEqual(drying.days_until(past, 70, 30, 20.0), 4.0)
        self.assertEqual(drying.days_until(past, 70, 30, 10.0), 8.0)
        self.assertEqual(drying.days_until(past, 70, 30, -40.0), 12.0)      # 修正有上限
        self.assertEqual(drying.days_until(past, 70, 30, None), 4.0)

    def test_says_nothing_without_precedent(self):
        self.assertIsNone(drying.days_until([], 70, 35))
        self.assertIsNone(drying.days_until([dry_down(70, 50, 30)], 70, 35))         # 只有一次
        self.assertIsNone(drying.days_until([dry_down(70, 50, 36)] * 4, 70, 25))     # 从没这么干过
        self.assertIsNone(drying.days_until([dry_down(50, 40, 30)] * 4, 70, 35))     # 起点就更干

    def test_already_at_the_trigger(self):
        self.assertEqual(drying.days_until([], 34.0, 35.0), 0.0)

    def test_recent_temperature(self):
        self.assertIsNone(drying.recent_temperature([]))
        self.assertEqual(drying.recent_temperature(dry_down(1, 1, temp=9.0) + dry_down(1)), 9.0)


class WateringForecastTest(SeasonalCase):

    def setUp(self):
        super().setUp()
        # 全天可浇：让这里的断言与跑测试的时刻无关，窗口另有用例
        self.cfg.update(season_mode="grow", start_hour=0, end_hour=24)
        state.local_latest_data = {"main": {"soil_moisture": 70.0}}
        db.query_dry_downs.return_value = [dry_down(75, 70, 50, 30)] * 3 + [dry_down(72, 70)]

    def test_forecast_and_cache(self):
        self.assertEqual(watering.watering_forecasts(), {"main": 2.0})
        state.local_latest_data["main"]["soil_moisture"] = 50.0
        self.assertEqual(watering.watering_forecasts(), {"main": 1.0})     # 读数变了立即反映
        db.query_dry_downs.assert_called_once()                            # 但不重复翻历史
        self.cfg["threshold"] = 50.0
        watering.clear_forecast_cache()
        self.assertEqual(watering.watering_forecasts(), {"main": 0.0})

    def test_forecast_waits_for_the_watering_window(self):
        cfg = {"start_hour": 6, "end_hour": 20}
        hours = lambda days, now: round(watering._wait_for_window(cfg, days, now) * 24, 1)
        self.assertEqual(hours(0, datetime(2026, 12, 24, 10)), 0)       # 窗口内：马上
        self.assertEqual(hours(0, datetime(2026, 12, 24, 21)), 9)       # 今晚已过点：明早
        self.assertEqual(hours(0, datetime(2026, 12, 24, 3)), 3)        # 凌晨：等到开窗
        self.assertEqual(hours(1, datetime(2026, 12, 24, 10)), 24)
        self.assertEqual(hours(1, datetime(2026, 12, 24, 23)), 31)
        cfg = {"start_hour": 22, "end_hour": 6}                         # 跨天窗口
        self.assertEqual(hours(0, datetime(2026, 12, 24, 23)), 0)
        self.assertEqual(hours(0, datetime(2026, 12, 24, 10)), 12)

    def test_unfinished_dry_down_is_not_a_precedent(self):
        db.query_dry_downs.return_value = [dry_down(75, 70, 30), dry_down(75, 70, 30)]
        self.assertEqual(watering.watering_forecasts(), {})
        db.query_dry_downs.return_value = []
        watering.clear_forecast_cache()
        self.assertEqual(watering.watering_forecasts(), {})

    def test_silent_when_the_pump_will_not_run(self):
        db.query_watering_safety.return_value = {"manual_stop": True}
        self.assertEqual(watering.watering_forecasts(), {})
        db.query_watering_safety.return_value = {}
        self.cfg["enabled"] = False
        self.assertEqual(watering.watering_forecasts(), {})

    def test_failure_is_contained(self):
        db.query_dry_downs.side_effect = RuntimeError("db locked")
        self.assertEqual(watering.watering_forecasts(), {})


class SeasonQueryTest(ResponseSampleQueryTest):
    """真实 SQLite。复用父类的建库与 add()，父类自己的用例不重复跑。"""

    test_filters_and_settled_median = None
    test_supply_queries = None

    def test_daily_temperature_weighs_days_equally(self):
        with self.db.get_conn() as conn:
            rows = [("-0 minutes", 10.0, 0), ("-3 days", 20.0, 0), ("-3 days", 20.0, 0),
                    ("-3 days", 99.0, 1), ("-40 days", 30.0, 0)]
            for ago, temp, anomaly in rows:
                conn.execute("INSERT INTO node_data (timestamp, node_id, temperature, is_anomaly)"
                             " VALUES (datetime('now', ?), 'main', ?, ?)", (ago, temp, anomaly))
        self.assertEqual(self.db.query_daily_temperature("main", 14), {0: 10.0, 3: 20.0})
        self.assertEqual(self.db.query_daily_temperature("fern", 14), {})

    def test_dry_downs_are_split_at_waterings(self):
        self.add("-10 days", 1.0, 35, 60, [(60, 90.0, 0), (300, 70.0, 0), (2880, 40.0, 0), (2900, 0.0, 1)])
        self.add("-5 days", 1.0, 35, 60, [(600, 65.0, 0), (1440, 60.0, 0)])
        got = self.db.query_dry_downs("main")
        # 第一段末尾补上触发第二次浇水的读数（35），归档曲线里没有它
        self.assertEqual([[p[1] for p in seg] for seg in got], [[70.0, 40.0, 35.0], [65.0, 60.0]])
        self.assertAlmostEqual(got[0][1][0] - got[0][0][0], 43 / 24, delta=0.05)
        self.assertEqual(self.db.query_dry_downs("fern"), [])


if __name__ == "__main__":
    unittest.main()
