"""Remote feeding record and undo tests (logic, capabilities, DB cleanup)."""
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
            patch.object(
                config,
                "global_config",
                {"daily_photo": {"enabled": True}, "auto_water": {"actuator_id": "pump"}, "auto_light": {}},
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
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                "INSERT INTO node_metrics (timestamp, node_id, key, value) VALUES (datetime('now'), 'aqua', 'fed', 1.0)"
            )
            conn.execute(
                "INSERT INTO node_metrics (timestamp, node_id, key, value) VALUES (datetime('now'), 'aqua', 'skipped', 1.0)"
            )
            conn.execute(
                "INSERT INTO node_metrics (timestamp, node_id, key, value) VALUES (datetime('now', '-2 days'), 'aqua', 'fed', 1.0)"
            )
            conn.commit()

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

        with sqlite3.connect(self.db_path) as conn:
            today_vals = conn.execute(
                "SELECT key, value FROM node_metrics WHERE node_id='aqua' AND date(timestamp, 'localtime') = date('now', 'localtime')"
            ).fetchall()
            past_vals = conn.execute(
                "SELECT key, value FROM node_metrics WHERE node_id='aqua' AND date(timestamp, 'localtime') < date('now', 'localtime')"
            ).fetchall()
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


if __name__ == "__main__":
    unittest.main()
