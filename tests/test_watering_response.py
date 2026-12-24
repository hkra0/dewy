"""浇水响应学习、水泵空转检测、按节点分开的浇水配置。"""

import contextlib
import importlib.util
import os
import pathlib
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, patch

import tests  # noqa: F401 — 加载 core 桩
import core.config as config
import core.database as db
import core.state as state
from core.logic import watering, watering_model


def _load_real(name, filename):
    spec = importlib.util.spec_from_file_location(
        name, pathlib.Path(__file__).resolve().parent.parent / "core" / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def sample(seconds, before, after, settled, age_days=1.0):
    return {"seconds": seconds, "before": before, "after": after,
            "settled": settled, "age_days": age_days}


# 取自一盆真实水杉的记录：单脉冲冲高约 30 点只留下一半，多脉冲几乎全部留下
REAL_SAMPLES = [
    sample(3.0, 34.9, 71.9, 70.3, 0.5), sample(4.0, 34.9, 73.8, 73.0, 9),
    sample(1.0, 34.8, 61.7, 50.7, 11), sample(1.0, 34.9, 61.6, 51.0, 14),
    sample(1.0, 34.8, 61.8, 50.2, 15), sample(1.0, 34.9, 62.2, 49.9, 16),
    sample(1.0, 34.9, 63.3, 50.2, 17),
]
# 探头离出水口很远：停泵时读数几乎不动，两三小时后才升上来
LAGGING_SAMPLES = [
    sample(3.0, 35.0, 35.4, 65.0, 2), sample(2.0, 35.0, 35.2, 55.0, 6),
    sample(3.0, 35.0, 36.0, 66.0, 10),
]


class ResponseModelTest(unittest.TestCase):

    def test_too_few_samples_yields_no_model(self):
        self.assertIsNone(watering_model.fit([], 1.0))
        self.assertIsNone(watering_model.fit(REAL_SAMPLES[:1], 1.0))

    def test_dry_sessions_and_garbage_are_not_samples(self):
        dry = [sample(10.0, 36.1, 35.3, 36.0), sample(10.0, 31.6, 31.3, 31.2),
               {"seconds": None}, {}]
        self.assertIsNone(watering_model.fit(dry + REAL_SAMPLES[:1], 1.0))

    def test_retention_depends_on_the_dose(self):
        model = watering_model.fit(REAL_SAMPLES, 1.0)
        self.assertEqual(model.mode, "ratio")
        self.assertAlmostEqual(model.predict(34.9, 62.6, 1.0), 50.5, delta=1.5)
        self.assertAlmostEqual(model.predict(34.9, 71.9, 3.0), 70.3, delta=1.5)

    def test_only_single_pulse_history_does_not_overwater(self):
        # 旧算法的真实事故：样本全是单脉冲（回落 11 点），于是多脉冲也按 +11 补，
        # 目标 60 实际稳定在 73。超出见过的时长时留存比必须往 1 靠。
        model = watering_model.fit(REAL_SAMPLES[2:], 1.0)
        self.assertGreater(model.predict(34.9, 71.9, 3.0), 68.0)

    def test_low_flow_lowers_the_prediction(self):
        # 水瓶快见底时同样泵 3 秒，读数只上来一点，预测必须跟着变小
        model = watering_model.fit(REAL_SAMPLES, 1.0)
        self.assertLess(model.predict(34.9, 44.0, 3.0), 45.0)

    def test_lagging_probe_switches_to_dose_mode(self):
        model = watering_model.fit(LAGGING_SAMPLES, 1.0)
        self.assertEqual(model.mode, "dose")
        # 读数没动，但按泵过的时长知道水已经下去了
        self.assertAlmostEqual(model.predict(35.0, 35.1, 2.0), 55.0, delta=0.5)
        self.assertAlmostEqual(model.predict(35.0, 35.1, 1.0), 45.0, delta=0.5)
        # 外推要偏高估（早停），不能封顶在见过的最大值
        self.assertGreater(model.predict(35.0, 35.1, 6.0), 80.0)

    def test_moving_the_hose_is_relearned(self):
        old = [sample(1.0, 35.0, 65.0, 50.0, 40 + i) for i in range(6)]
        new = [sample(1.0, 35.0, 65.0, 62.0, i) for i in range(2)]
        model = watering_model.fit(old + new, 1.0)
        self.assertAlmostEqual(model.predict(35.0, 65.0, 1.0), 62.0, delta=1.0)

    def test_prediction_stays_in_range(self):
        model = watering_model.fit(LAGGING_SAMPLES, 1.0)
        self.assertEqual(model.predict(90.0, 95.0, 10.0), 100.0)

    def test_stops_at_the_nearest_side_of_the_target(self):
        self.assertTrue(watering_model.should_stop(60.0, 50.0, 60.0))
        self.assertTrue(watering_model.should_stop(58.5, 50.0, 60.0))    # 只差 1.5，再打会偏更多
        self.assertFalse(watering_model.should_stop(50.0, 35.0, 60.0))
        self.assertFalse(watering_model.should_stop(35.0, 35.0, 60.0))   # 还没有任何进展


class WateringCase(unittest.TestCase):
    def setUp(self):
        self.cfg = {"enabled": True, "duration": 1.0, "threshold": 35.0, "target_moisture": 60.0,
                    "pulse_interval": 0, "max_pulses": 10, "min_interval_hours": 12,
                    "start_hour": 6, "end_hour": 23, "actuator_id": "pump",
                    "overshoot_compensation": True}
        config.global_config = {"auto_water": {"main": self.cfg}}
        state.hardware_manager = MagicMock()
        state.hardware_manager.actuators = {"main": {"pump": object()}, "aqua": {"light": object()}}
        state.hardware_manager.trigger_actuator.return_value = True
        state.local_latest_data = {}
        state.power_save_mode = False
        state.watering_lock = threading.RLock()
        db.insert_watering = MagicMock()
        db.query_watering_safety = MagicMock(return_value={})
        db.query_latest_soil = MagicMock(return_value=35.0)
        db.query_watering_response_samples = MagicMock(return_value=[])
        db.query_recent_auto_waterings = MagicMock(return_value=[])
        db.query_peak_soil = MagicMock(return_value=None)
        patch("time.sleep").start()
        self.addCleanup(patch.stopall)
        self.addCleanup(lambda: setattr(config, "global_config", {}))

    def water(self, before, readings):
        state.hardware_manager.read_local_node.side_effect = [{"soil_moisture": r} for r in readings]
        watering.pulse_watering("main", before)
        return state.hardware_manager.trigger_actuator.call_count


class PulseWateringWithModelTest(WateringCase):

    def test_replay_of_a_real_overshoot_stops_one_pulse_earlier(self):
        # 2026-12-24 的真实读数。旧算法打了 3 个脉冲，稳定在 70%（目标 60%）
        db.query_watering_response_samples.return_value = REAL_SAMPLES[1:]
        self.assertEqual(self.water(34.9, [62.6, 68.8, 71.9]), 2)

    def test_without_samples_falls_back_to_the_raw_reading(self):
        self.assertEqual(self.water(34.9, [50.0, 61.0, 70.0]), 2)

    def test_learning_can_be_switched_off(self):
        self.cfg["overshoot_compensation"] = False
        self.assertEqual(self.water(34.9, [62.6]), 1)
        db.query_watering_response_samples.assert_not_called()

    def test_query_failure_does_not_block_watering(self):
        db.query_watering_response_samples.side_effect = RuntimeError("db locked")
        db.query_recent_auto_waterings.side_effect = RuntimeError("db locked")
        self.assertEqual(self.water(34.9, [62.6]), 1)

    def test_lagging_probe_stops_by_dose(self):
        self.cfg["target_moisture"] = 55.0
        db.query_watering_response_samples.return_value = LAGGING_SAMPLES
        self.assertEqual(self.water(35.0, [35.0, 35.1, 35.2, 35.3, 35.4]), 2)

    def test_saturated_probe_always_stops(self):
        self.cfg["target_moisture"] = 90.0
        db.query_watering_response_samples.return_value = REAL_SAMPLES[2:]
        self.assertEqual(self.water(34.9, [96.0, 97.0]), 1)


class PumpSupplyTest(WateringCase):
    """水泵空转：2026-11-25 水瓶见底后，旧逻辑三天里空打了 60 个脉冲。"""

    @staticmethod
    def session(ts, before, after, age_hours, epoch=0):
        return {"timestamp": ts, "epoch": epoch, "age_hours": age_hours, "before": before, "after": after}

    def test_empty_bottle_aborts_after_three_pulses(self):
        db.query_watering_response_samples.return_value = REAL_SAMPLES
        self.assertEqual(self.water(49.1, [49.1, 49.2, 49.2, 49.2]), 3)
        self.assertEqual(db.insert_watering.call_args.kwargs["pulse_count"], 3)

    def test_unknown_probe_response_is_not_judged_mid_session(self):
        # 新装的系统还不知道探头会不会滞后，不能凭三个脉冲没动静就断定没水
        self.cfg["max_pulses"] = 5
        self.assertEqual(self.water(35.0, [35.0] * 5), 5)

    def test_suspected_node_only_probes(self):
        db.query_recent_auto_waterings.return_value = [self.session("t1", 40.3, 40.1, 14.0)]
        self.assertEqual(self.water(36.0, [36.0] * 10), 3)

    def test_probe_resumes_normal_watering_once_water_is_back(self):
        db.query_recent_auto_waterings.return_value = [self.session("t1", 40.3, 40.1, 14.0)]
        self.assertEqual(self.water(35.0, [36.0, 45.0, 50.0, 55.0, 61.0]), 5)

    def test_alert_counts_consecutive_failures(self):
        db.query_recent_auto_waterings.return_value = [
            self.session("t3", 40.3, 40.1, 1.0, epoch=300),
            self.session("t2", 45.7, 45.7, 20.0, epoch=200),
            self.session("t1", 49.0, 71.5, 60.0, epoch=100),
        ]
        self.assertEqual(watering.watering_supply_status("main"),
                         {"suspected": True, "since": 200, "sessions": 2})
        self.assertEqual(watering.watering_alerts(), {"main": {"since": 200, "sessions": 2}})

    def test_alert_clears_when_moisture_rises_afterwards(self):
        # 补水后手动浇了一次：日志里最近的自动浇水仍是失败的，但湿度已经上来了
        db.query_recent_auto_waterings.return_value = [self.session("t1", 31.6, 31.3, 8.0)]
        db.query_peak_soil.return_value = 40.3
        self.assertFalse(watering.watering_supply_status("main")["suspected"])
        self.assertEqual(watering.watering_alerts(), {})

    def test_fresh_failure_waits_for_a_lagging_probe(self):
        db.query_recent_auto_waterings.return_value = [self.session("t1", 35.0, 35.1, 0.5)]
        db.query_watering_response_samples.return_value = LAGGING_SAMPLES
        self.assertFalse(watering.watering_supply_status("main")["suspected"])
        db.query_watering_response_samples.return_value = REAL_SAMPLES
        self.assertTrue(watering.watering_supply_status("main")["suspected"])

    def test_one_broken_node_does_not_hide_the_others(self):
        config.global_config["auto_water"]["fern"] = dict(self.cfg)
        state.hardware_manager.actuators["fern"] = {"pump": object()}

        def sessions(node_id, limit):
            if node_id == "main":
                raise RuntimeError("db locked")
            return [self.session("t1", 40.0, 40.0, 9.0, epoch=7)]

        db.query_recent_auto_waterings.side_effect = sessions
        self.assertEqual(watering.watering_alerts(), {"fern": {"since": 7, "sessions": 1}})


class PerNodeWateringTest(WateringCase):

    def setUp(self):
        super().setUp()
        config.global_config["auto_water"]["cactus"] = {
            **self.cfg, "threshold": 10.0, "actuator_id": "pump_b"}
        self.pulse = patch.object(watering, "pulse_watering").start()
        patch.object(watering, "can_water_now", return_value=True).start()
        self.noon = __import__("datetime").datetime(2026, 12, 25, 12, 0)

    def test_each_node_uses_its_own_threshold(self):
        watering.check_auto_watering("cactus", {"soil_moisture": 30.0}, self.noon)
        self.pulse.assert_not_called()
        watering.check_auto_watering("main", {"soil_moisture": 30.0}, self.noon)
        self.pulse.assert_called_once_with("main", 30.0)

    def test_node_without_a_pump_is_ignored(self):
        watering.check_auto_watering("aqua", {"soil_moisture": 1.0}, self.noon)
        self.pulse.assert_not_called()

    def test_emergency_stop_hits_that_nodes_pump(self):
        db.set_manual_watering_stop = MagicMock(return_value={"manual_stop": True})
        watering.set_manual_emergency_stop("cactus", True)
        state.hardware_manager.trigger_actuator.assert_called_once_with("cactus", "pump_b", state=False)

    def test_water_nodes_needs_both_config_and_hardware(self):
        self.assertEqual(watering.water_nodes(), ["main"])     # cactus 的 pump_b 没有加载成功


class WaterConfigMigrationTest(unittest.TestCase):

    def setUp(self):
        self.config = _load_real("tests._real_config_water", "config.py")
        self.config.state = MagicMock(hardware_manager=MagicMock(
            actuators={"main": {"pump": 1, "light": 1}, "fern": {"pump": 1}, "aqua": {"light": 1}},
            mqtt_nodes={}))

    def merged(self, auto_water):
        return self.config.merge_defaults({"auto_water": auto_water})["auto_water"]

    def test_flat_config_moves_under_its_node(self):
        water = self.merged({"enabled": True, "threshold": 35, "target_moisture": 60, "duration": 1,
                             "node_id": "main", "actuator_id": "pump", "overshoot_max": 15.0})
        self.assertEqual((water["main"]["threshold"], water["main"]["target_moisture"]), (35, 60))
        self.assertNotIn("node_id", water["main"])
        self.assertNotIn("overshoot_max", water["main"])
        self.assertTrue(all(isinstance(v, dict) for v in water.values()))

    def test_newly_wired_pump_does_not_start_by_itself(self):
        water = self.merged({"main": {"enabled": True}})
        self.assertTrue(water["main"]["enabled"])
        self.assertFalse(water["fern"]["enabled"])
        self.assertEqual(water["fern"]["threshold"], 65.0)
        self.assertNotIn("aqua", water)

    def test_merge_is_idempotent_and_does_not_share_state(self):
        once = self.merged({"main": {"threshold": 40}})
        twice = self.merged(once)
        self.assertEqual(once, twice)
        twice["main"]["threshold"] = 1
        self.assertEqual(self.config.WATER_DEFAULTS["threshold"], 65.0)

    def test_fresh_install_keeps_main_enabled(self):
        self.assertTrue(self.config.merge_defaults({})["auto_water"]["main"]["enabled"])


class ResponseSampleQueryTest(unittest.TestCase):
    """真实 SQLite 验证 DAL 的过滤条件。"""

    def setUp(self):
        tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        tmp.close()
        saved = (state.DB_FILE, state.db_lock)
        state.DB_FILE, state.db_lock = tmp.name, threading.RLock()

        def restore():
            state.DB_FILE, state.db_lock = saved
            for suffix in ("", "-wal", "-shm"):
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(tmp.name + suffix)

        self.addCleanup(restore)
        self.db = _load_real("tests._real_db_response", "database.py")
        self.db.init_db()

    def add(self, ago, seconds, before, after, readings=(), node="main"):
        with self.db.get_conn() as conn:
            conn.execute("INSERT INTO watering_log (timestamp, node_id, duration, soil_before, pulse_count, soil_after)"
                         " VALUES (datetime('now', ?), ?, ?, ?, 1, ?)", (ago, node, seconds, before, after))
            for mins, value, anomaly in readings:
                conn.execute("INSERT INTO node_data (timestamp, node_id, soil_moisture, is_anomaly)"
                             " VALUES (datetime('now', ?, ?), ?, ?, ?)",
                             (ago, f"+{mins} minutes", node, value, anomaly))

    def test_filters_and_settled_median(self):
        self.add("-2 days", 1.0, 34.8, 61.7, [(125, 51.0, 0), (145, 50.6, 0), (165, 50.4, 0), (170, 99.0, 1)])
        self.add("-4 days", 10.0, 34.3, 33.9, [(130, 33.5, 0), (150, 33.5, 0)])      # 空转
        self.add("-5 days", 1.0, 40.0, None, [(130, 60.0, 0), (150, 60.0, 0)])       # 手动浇水
        self.add("-6 days", 1.0, 35.0, 60.0, [(130, 75.0, 0), (150, 75.0, 0)])       # 稳态窗被补水污染
        self.add("-8580 minutes", 1.0, 55.0, None)
        self.add("-8 days", 3.0, 35.0, 35.4, [(130, 64.0, 0), (160, 66.0, 0)])       # 滞后探头：瞬时没动也算
        self.add("-30 minutes", 1.0, 35.0, 62.0)                                     # 还没稳定
        self.add("-1 days", 1.0, 35.0, 62.0, [(130, 50.0, 0), (150, 50.0, 0)], node="fern")

        got = self.db.query_watering_response_samples("main")
        self.assertEqual([(s["seconds"], s["after"], s["settled"]) for s in got],
                         [(1.0, 61.7, 50.6), (3.0, 35.4, 65.0)])
        self.assertAlmostEqual(got[0]["age_days"], 2.0, places=2)

    def test_supply_queries(self):
        self.add("-20 hours", 3.0, 40.3, 40.1, [(60, 39.8, 0), (600, 39.0, 0)])
        self.add("-5 hours", 3.0, 36.1, 35.3, [(60, 35.0, 0), (90, 80.0, 1)])
        self.add("-1 hours", 1.0, 35.0, None)      # 手动浇水不在其列
        got = self.db.query_recent_auto_waterings("main")
        self.assertEqual([s["before"] for s in got], [36.1, 40.3])
        self.assertAlmostEqual(got[0]["age_hours"], 5.0, places=1)
        self.assertGreater(got[0]["epoch"], got[1]["epoch"])
        self.assertEqual(self.db.query_peak_soil("main", got[0]["timestamp"]), 35.0)   # 离群值不算
        self.assertEqual(self.db.query_peak_soil("main", got[1]["timestamp"], got[0]["timestamp"]), 39.8)
        self.assertIsNone(self.db.query_peak_soil("fern", got[0]["timestamp"]))


if __name__ == "__main__":
    unittest.main()
