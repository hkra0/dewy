"""Remote feeding record and undo tests (logic, capabilities, DB cleanup)."""
from datetime import datetime
import importlib.util
import json
import os
import pathlib
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest.mock import MagicMock, patch

import core.config as config
import core.state as state
from core.logic import capabilities, feeding
from core.mqtt_handler import update_node_snapshot

_spec = importlib.util.spec_from_file_location(
    "tests._real_db_for_feeding",
    pathlib.Path(__file__).resolve().parent.parent / "core" / "database.py",
)
real_db = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(real_db)


class FeedingControlTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "test.db")
        self.mqtt_client = MagicMock()
        self.hm = MagicMock()
        self.hm.mqtt_nodes = {
            "aqua": {
                "config_topic": "device/aqua/config",
                "metrics": ["water_temp", "fed", "fed_time", "feeding_score"],
            }
        }
        self.hm.actuators = {}
        self.hm.has_camera.return_value = False
        self.hm.calibratable_sensors.return_value = []

        self.patches = [
            patch.object(state, "DB_FILE", self.db_path),
            patch.object(state, "db_lock", threading.RLock()),
            patch.object(feeding, "db", real_db),
            patch.object(state, "hardware_manager", self.hm),
            patch.object(state, "global_mqtt_client", self.mqtt_client),
            patch.object(state, "mqtt_latest_data", {"aqua": {"data": {}, "updated": False}}),
            patch.object(state, "node_config_state", {}),
            patch.object(
                config,
                "global_config",
                {"daily_photo": {"enabled": True}, "auto_water": {"main": {"actuator_id": "pump"}}, "auto_light": {}, "node_settings": {}},
            ),
        ]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.tmp.cleanup)
        real_db.init_db()

    def test_capabilities_exposes_feeding_flag(self):
        self.assertTrue(feeding.has_feeding_control("aqua"))
        self.assertFalse(feeding.has_feeding_control("main"))
        self.assertTrue(capabilities.node_capabilities("aqua")["feeding"])
        self.assertFalse(capabilities.node_capabilities("main")["feeding"])

    def test_feed_command_publishes_and_confirms(self):
        now = time.time()
        update_node_snapshot(
            "aqua",
            {"data_version": 2, "water_temp": 22.0, "water_temp_valid": True, "feeding_state": "due", "fed": 0},
            received_at=now,
        )

        def fake_publish(topic, payload, retain=False):
            self.assertEqual(topic, "device/aqua/config/feeding/set")
            self.assertFalse(retain)
            self.assertEqual(json.loads(payload), {"action": "feed"})
            update_node_snapshot(
                "aqua",
                {
                    "data_version": 2,
                    "water_temp": 22.0,
                    "water_temp_valid": True,
                    "feeding_state": "fed",
                    "fed": 1,
                    "fed_time": "2026-11-29 08:00",
                },
                received_at=now + 1,
            )

        self.mqtt_client.publish.side_effect = fake_publish
        res = feeding.send_feeding_action("aqua", "feed", wait_timeout=0.5)
        self.assertTrue(res["confirmed"])
        self.assertEqual(res["snapshot"]["feeding_state"], "fed")
        self.assertEqual(res["snapshot"]["fed"], 1)

    def test_undo_clears_today_db_metrics_only(self):
        conn = sqlite3.connect(self.db_path)
        try:
            with conn:
                conn.execute(
                    "INSERT INTO node_metrics (timestamp, node_id, key, value) VALUES (datetime('now'), 'aqua', 'fed', 1.0)"
                )
                conn.execute(
                    "INSERT INTO node_metrics (timestamp, node_id, key, value) VALUES (datetime('now'), 'aqua', 'skipped', 1.0)"
                )
                conn.execute(
                    "INSERT INTO node_metrics (timestamp, node_id, key, value) VALUES (datetime('now', '-2 days'), 'aqua', 'fed', 1.0)"
                )
        finally:
            conn.close()

        now = time.time()
        update_node_snapshot(
            "aqua",
            {"data_version": 2, "water_temp": 22.0, "water_temp_valid": True, "feeding_state": "skipped", "fed": 0},
            received_at=now,
        )

        def fake_publish(topic, payload, retain=False):
            self.assertEqual(json.loads(payload), {"action": "undo"})
            update_node_snapshot(
                "aqua",
                {"data_version": 2, "water_temp": 22.0, "water_temp_valid": True, "feeding_state": "due", "fed": 0},
                received_at=now + 1,
            )

        self.mqtt_client.publish.side_effect = fake_publish
        res = feeding.send_feeding_action("aqua", "undo", wait_timeout=0.5)
        self.assertTrue(res["confirmed"])
        self.assertEqual(res["snapshot"]["feeding_state"], "due")

        conn = sqlite3.connect(self.db_path)
        try:
            today_vals = conn.execute(
                "SELECT key, value FROM node_metrics WHERE node_id='aqua' AND date(timestamp, 'localtime') = date('now', 'localtime')"
            ).fetchall()
            past_vals = conn.execute(
                "SELECT key, value FROM node_metrics WHERE node_id='aqua' AND date(timestamp, 'localtime') < date('now', 'localtime')"
            ).fetchall()
        finally:
            conn.close()
        self.assertEqual(dict(today_vals), {"fed": 0.0, "skipped": 0.0})
        self.assertEqual(past_vals, [("fed", 1.0)])

    def test_skip_command_publishes_and_confirms(self):
        now = time.time()
        update_node_snapshot(
            "aqua",
            {"data_version": 2, "water_temp": 22.0, "water_temp_valid": True, "feeding_state": "due", "fed": 0},
            received_at=now,
        )

        def fake_publish(topic, payload, retain=False):
            self.assertEqual(topic, "device/aqua/config/feeding/set")
            self.assertFalse(retain)
            self.assertEqual(json.loads(payload), {"action": "skip"})
            update_node_snapshot(
                "aqua",
                {"data_version": 2, "water_temp": 22.0, "water_temp_valid": True, "feeding_state": "skipped", "fed": 0},
                received_at=now + 1,
            )

        self.mqtt_client.publish.side_effect = fake_publish
        res = feeding.send_feeding_action("aqua", "skip", wait_timeout=0.5)
        self.assertTrue(res["confirmed"])
        self.assertEqual(res["snapshot"]["feeding_state"], "skipped")

    def test_validation_and_state_guards(self):
        with self.assertRaises(ValueError):
            feeding.send_feeding_action("aqua", "invalid", wait_timeout=0)
        with self.assertRaises(KeyError):
            feeding.send_feeding_action("main", "feed", wait_timeout=0)

        # Offline / stale
        update_node_snapshot("aqua", {"data_version": 2, "feeding_state": "due", "fed": 0}, received_at=time.time() - 120)
        with self.assertRaises(RuntimeError):
            feeding.send_feeding_action("aqua", "feed", wait_timeout=0)

        # Paused
        update_node_snapshot("aqua", {"data_version": 2, "feeding_state": "cold_pause", "fed": 0}, received_at=time.time())
        with self.assertRaises(RuntimeError):
            feeding.send_feeding_action("aqua", "feed", wait_timeout=0)

        # Already fed -> feed & skip rejected
        update_node_snapshot("aqua", {"data_version": 2, "feeding_state": "fed", "fed": 1}, received_at=time.time())
        with self.assertRaises(RuntimeError):
            feeding.send_feeding_action("aqua", "feed", wait_timeout=0)
        with self.assertRaises(RuntimeError):
            feeding.send_feeding_action("aqua", "skip", wait_timeout=0)

        # Waiting -> undo & skip rejected
        update_node_snapshot("aqua", {"data_version": 2, "feeding_state": "waiting", "fed": 0}, received_at=time.time())
        with self.assertRaises(RuntimeError):
            feeding.send_feeding_action("aqua", "undo", wait_timeout=0)
        with self.assertRaises(RuntimeError):
            feeding.send_feeding_action("aqua", "skip", wait_timeout=0)

    def test_enrich_temperature_accumulation_progress_and_eta(self):
        state.node_config_state["aqua"] = {
            "feeding_mode": "temperature_accumulation",
            "feed_start_hour": 7,
            "feed_end_hour": 21,
            "feed_min_temp": 10.0,
            "feed_max_temp": 31.5,
            "low_alarm_enabled": False,
            "temp_alarm_low": 18.0,
            "temp_alarm_high": 32.0,
            "feed_rate_1": 0.9,
            "feed_rate_2": 1.5,
            "feed_rate_3": 2.3,
            "feed_rate_4": 5.0,
            "feed_threshold": 100.0,
        }

        # 18C (2.3/h), score=60 at 10:00 -> ready tomorrow 03:23 <= 07:00 -> tomorrow (~)
        snap = feeding.enrich_feeding_snapshot(
            "aqua",
            {"feeding_state": "waiting", "water_temp": 18.0, "water_temp_valid": True, "feeding_score": 60.0},
            now=datetime(2026, 12, 18, 10, 0),
        )
        self.assertEqual(snap["feeding_mode"], "temperature_accumulation")
        self.assertEqual(snap["feeding_progress"], 60)
        self.assertEqual(snap["feeding_next"], {"days": 1, "date": "2026-12-19", "time": "07:00", "estimated": True})

        # 13.5C (1.5/h), score=20 at 10:00 -> ready Day+2 15:20 > 07:00 -> snaps to Day+3 07:00
        snap = feeding.enrich_feeding_snapshot(
            "aqua",
            {"feeding_state": "waiting", "water_temp": 13.5, "water_temp_valid": True, "feeding_score": 20.0},
            now=datetime(2026, 12, 18, 10, 0),
        )
        self.assertEqual(snap["feeding_progress"], 20)
        self.assertEqual(snap["feeding_next"], {"days": 3, "date": "2026-12-21", "time": "07:00", "estimated": True})

        # Already >= threshold after today's start_hour -> exact tomorrow (not estimated)
        snap = feeding.enrich_feeding_snapshot(
            "aqua",
            {"feeding_state": "waiting", "water_temp": 18.0, "water_temp_valid": True, "feeding_score": 104.0},
            now=datetime(2026, 12, 18, 14, 0),
        )
        self.assertEqual(snap["feeding_progress"], 100)
        self.assertEqual(snap["feeding_next"], {"days": 1, "date": "2026-12-19", "time": "07:00", "estimated": False})

        # Already >= threshold BEFORE today's start_hour -> exact today 07:00
        snap = feeding.enrich_feeding_snapshot(
            "aqua",
            {
                "feeding_state": "waiting",
                "water_temp": 18.0,
                "water_temp_valid": True,
                "feeding_score": 104.0,
                "next_prompt_date": 20261218,
            },
            now=datetime(2026, 12, 18, 6, 20),
        )
        self.assertEqual(snap["feeding_next"], {"days": 0, "date": "2026-12-18", "time": "07:00", "estimated": False})

        # 06:50 with score=95 at 22C (5/h): ready 07:50 > 07:00 -> misses today's check -> tomorrow
        snap = feeding.enrich_feeding_snapshot(
            "aqua",
            {"feeding_state": "waiting", "water_temp": 22.0, "water_temp_valid": True, "feeding_score": 95.0},
            now=datetime(2026, 12, 18, 6, 50),
        )
        self.assertEqual(snap["feeding_next"], {"days": 1, "date": "2026-12-19", "time": "07:00", "estimated": True})

        # 06:50 with score=99.5 at 22C (5/h): ready 06:56 <= 07:00 -> makes today's 07:00 check
        snap = feeding.enrich_feeding_snapshot(
            "aqua",
            {"feeding_state": "waiting", "water_temp": 22.0, "water_temp_valid": True, "feeding_score": 99.5},
            now=datetime(2026, 12, 18, 6, 50),
        )
        self.assertEqual(snap["feeding_next"], {"days": 0, "date": "2026-12-18", "time": "07:00", "estimated": True})

        # Fed today -> keep card clean (no progress bar, no ETA)
        snap = feeding.enrich_feeding_snapshot(
            "aqua",
            {"feeding_state": "fed", "water_temp": 20.0, "water_temp_valid": True, "feeding_score": 15.0},
            now=datetime(2026, 12, 18, 12, 0),
        )
        self.assertIsNone(snap["feeding_progress"])
        self.assertIsNone(snap["feeding_next"])

        # Cold pause -> keep frozen progress, never fabricate ETA
        snap = feeding.enrich_feeding_snapshot(
            "aqua",
            {"feeding_state": "cold_pause", "water_temp": 8.0, "water_temp_valid": True, "feeding_score": 42.0},
            now=datetime(2026, 12, 18, 12, 0),
        )
        self.assertEqual(snap["feeding_progress"], 42)
        self.assertIsNone(snap["feeding_next"])

        # Stale / offline -> neither progress nor ETA
        snap = feeding.enrich_feeding_snapshot(
            "aqua",
            {"feeding_state": "waiting", "stale": True, "water_temp": 18.0, "feeding_score": 42.0},
            now=datetime(2026, 12, 18, 12, 0),
        )
        self.assertIsNone(snap["feeding_progress"])
        self.assertIsNone(snap["feeding_next"])

    def test_enrich_daily_mode_exact_date_and_ignores_firmware_score(self):
        config.global_config["node_settings"]["aqua"] = {
            "feeding_mode": "daily",
            "feed_start_hour": 7,
            "feed_interval_days": 1,
        }
        # Firmware always reports feeding_score; daily 1-day mode must not show a score progress bar
        snap = feeding.enrich_feeding_snapshot(
            "aqua",
            {"feeding_state": "waiting", "feeding_score": 75.0, "next_prompt_date": 20261218},
            now=datetime(2026, 12, 18, 6, 30),
        )
        self.assertEqual(snap["feeding_mode"], "daily")
        self.assertIsNone(snap["feeding_progress"])
        self.assertEqual(snap["feeding_next"], {"days": 0, "date": "2026-12-18", "time": "07:00", "estimated": False})

        # Multi-day fixed interval computes exact next day and time-elapsed progress
        config.global_config["node_settings"]["aqua"]["feed_interval_days"] = 3
        snap = feeding.enrich_feeding_snapshot(
            "aqua",
            {
                "feeding_state": "waiting",
                "feeding_score": 99.0,
                "fed_time": "2026-12-17 07:00",
                "next_prompt_date": 20261220,
            },
            now=datetime(2026, 12, 18, 19, 0),
        )
        self.assertEqual(snap["feeding_progress"], 50)
        self.assertEqual(snap["feeding_next"], {"days": 2, "date": "2026-12-20", "time": "07:00", "estimated": False})

        # Device-reported config takes precedence over desired config.json
        state.node_config_state["aqua"] = {"feeding_mode": "temperature_accumulation", "feed_threshold": 100.0}
        snap = feeding.enrich_feeding_snapshot(
            "aqua",
            {"feeding_state": "waiting", "feeding_score": 33.0, "water_temp": 18.0, "water_temp_valid": True},
            now=datetime(2026, 12, 18, 10, 0),
        )
        self.assertEqual(snap["feeding_mode"], "temperature_accumulation")
        self.assertEqual(snap["feeding_progress"], 33)


if __name__ == "__main__":
    unittest.main()
