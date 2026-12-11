"""纯标准库 HTTP/1.1 服务端、路由鉴权、流式 OTA 与低内存优化回归测试。"""

import http.client
import json
import os
import socket
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, patch

import tests  # noqa: F401 — 加载 core 桩
import core.config as config
import core.state as state
from api.http_server import DewyHTTPServer, HTTPException, Request, Response, Router
from api import routers
from core.logic import maintenance, plug_maintenance
from hardware.drivers.ina219 import INA219_UPS


class HttpServerEndToEndTest(unittest.TestCase):
    """通过真实本地环回 TCP 套接字验证 HTTP/1.1 服务、鉴权、chunked 与流式下载。"""

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.token = "test-pi-secret-token"
        state.PI_SECRET_TOKEN = self.token
        state.TMP_IMG_PATH = os.path.join(self.tmpdir.name, "live.jpg")
        state.TMP_IMG_HQ_PATH = os.path.join(self.tmpdir.name, "live_hq.jpg")
        state.PHOTO_DIR = os.path.join(self.tmpdir.name, "photos")
        state.THUMB_DIR = os.path.join(self.tmpdir.name, "photos", "thumbs")
        os.makedirs(state.THUMB_DIR, exist_ok=True)
        state.camera_in_progress = False
        state.local_latest_data = {"main": {"temperature": 23.4}}
        state.mqtt_latest_data = {}
        state.lights = {}

        hm = MagicMock()
        hm.nodes = {"main": {"type": "local", "description": "Pi", "wifi_password": "secret"}}
        hm.local_sensors = {"main": {"sht30": object()}}
        hm.actuators = {"main": {"pump": object()}}
        hm.has_camera.return_value = True
        hm.calibratable_sensors.return_value = {}
        hm.mqtt_nodes = {}
        state.hardware_manager = hm

        config.global_config = {
            "auto_water": {"node_id": "main", "actuator_id": "pump", "duration": 0.5},
            "auto_light": {},
            "camera": {"fill_light": True},
            "daily_photo": {"enabled": True, "hour": 12, "disk_limit_free_gb": 20},
            "node_settings": {},
        }

        self.server = DewyHTTPServer(("127.0.0.1", 0), routers.router, max_workers=4)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.tmpdir.cleanup()

    def _req(self, method, path, body=None, headers=None, auth=True):
        hdrs = dict(headers or {})
        if auth:
            hdrs.setdefault("X-BFF-To-Pi-Token", self.token)
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request(method, path, body=body, headers=hdrs)
            resp = conn.getresponse()
            data = resp.read()
            return resp.status, dict(resp.getheaders()), data
        finally:
            conn.close()

    def test_auth_required_for_all_routes_and_unknown_paths(self):
        status, _, body = self._req("GET", "/api/nodes", auth=False)
        self.assertEqual(status, 403)
        self.assertEqual(json.loads(body)["detail"], "Forbidden")

        status, _, _ = self._req("GET", "/api/does-not-exist", auth=False)
        self.assertEqual(status, 403)

        status, _, _ = self._req("GET", "/api/nodes", headers={"X-BFF-To-Pi-Token": "wrong"}, auth=False)
        self.assertEqual(status, 403)

    def test_nodes_whitelist_and_not_found_and_method_not_allowed(self):
        status, headers, body = self._req("GET", "/api/nodes")
        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertIn("main", payload)
        self.assertNotIn("wifi_password", payload["main"])
        self.assertEqual(payload["main"]["sensors"], ["sht30"])
        self.assertEqual(headers.get("Connection"), "close")

        status, _, _ = self._req("GET", "/api/unknown")
        self.assertEqual(status, 404)

        status, headers, _ = self._req("GET", "/api/water")
        self.assertEqual(status, 405)
        self.assertIn("POST", headers.get("Allow", ""))

    def test_image_304_and_file_response_streaming(self):
        with open(state.TMP_IMG_PATH, "wb") as f:
            f.write(b"\xff\xd8\xff\xe0" + b"JPEGDATA" * 1024)
        mtime = int(os.path.getmtime(state.TMP_IMG_PATH))

        status, headers, body = self._req("GET", f"/api/image?since={mtime}")
        self.assertEqual(status, 304)
        self.assertEqual(body, b"")
        self.assertEqual(headers.get("Cache-Control"), "no-store")

        status, headers, body = self._req("GET", "/api/image?since=0")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Content-Type"), "image/jpeg")
        self.assertEqual(headers.get("X-Image-Timestamp"), str(mtime))
        self.assertTrue(body.startswith(b"\xff\xd8\xff\xe0"))

    def test_photo_date_validation_and_static_export_route_precedence(self):
        status, _, _ = self._req("GET", "/api/photos/not-a-date")
        self.assertEqual(status, 400)

        # 静态路由 /api/photos/export/status 不能被参数路由 /api/photos/{date} 抢占
        status, _, body = self._req("GET", "/api/photos/export/status")
        self.assertEqual(status, 200)
        self.assertIn("status", json.loads(body))

    def test_json_validation_and_empty_light_body(self):
        # /api/feeding 缺少必填 action 返回 422
        status, _, _ = self._req("POST", "/api/feeding", body=b"{}", headers={"Content-Type": "application/json"})
        self.assertEqual(status, 422)

        # bool 不能被当成 float duration
        status, _, _ = self._req("POST", "/api/water", body=b'{"duration":true}', headers={"Content-Type": "application/json"})
        self.assertEqual(status, 422)

        # /api/light 允许空请求体（兼容旧前端）
        status, _, _ = self._req("POST", "/api/light", body=b"")
        self.assertEqual(status, 404)  # main 未配 light

    def test_chunked_firmware_upload_enforces_limit_and_streams_to_tempfile(self):
        # 通过原始 socket 发 Transfer-Encoding: chunked，验证无 Content-Length 的流式接收与 413 拦截
        fake_bin = b"\xe9" + b"DEWY_TARGET:aqua:lolin_s3_mini\x00DEWY_BUILD:" + b"a" * 32 + b"\x00DEWY_OTA:2\x00" + b"Z" * 300

        captured = {}

        def fake_start_update(node_id, source):
            captured["node_id"] = node_id
            captured["is_file"] = hasattr(source, "read") and hasattr(source, "seek")
            captured["bytes"] = source.read()
            source.close()
            return {"id": "sess1", "status": "sending", "size": len(captured["bytes"])}

        with patch("core.logic.maintenance.start_update", side_effect=fake_start_update):
            with socket.create_connection(("127.0.0.1", self.port), timeout=5) as sock:
                part1, part2 = fake_bin[:100], fake_bin[100:]
                raw_req = (
                    f"POST /api/maintenance/aqua/firmware HTTP/1.1\r\n"
                    f"Host: 127.0.0.1:{self.port}\r\n"
                    f"X-BFF-To-Pi-Token: {self.token}\r\n"
                    f"Content-Type: application/octet-stream\r\n"
                    f"Transfer-Encoding: chunked\r\n"
                    f"\r\n"
                    f"{len(part1):x}\r\n"
                ).encode() + part1 + b"\r\n" + f"{len(part2):x}\r\n".encode() + part2 + b"\r\n0\r\n\r\n"
                sock.sendall(raw_req)
                raw_resp = b""
                while True:
                    chunk = sock.recv(4096)
                    if not chunk:
                        break
                    raw_resp += chunk
            self.assertIn(b"202 Accepted", raw_resp)
            self.assertEqual(captured["node_id"], "aqua")
            self.assertTrue(captured["is_file"])
            self.assertEqual(captured["bytes"], fake_bin)

        # 超限 chunked 上传立即返回 413
        with patch("core.logic.maintenance.MAX_FIRMWARE", 64):
            with socket.create_connection(("127.0.0.1", self.port), timeout=5) as sock:
                big = b"A" * 128
                raw_req = (
                    f"POST /api/maintenance/aqua/firmware HTTP/1.1\r\n"
                    f"Host: 127.0.0.1:{self.port}\r\n"
                    f"X-BFF-To-Pi-Token: {self.token}\r\n"
                    f"Content-Type: application/octet-stream\r\n"
                    f"Transfer-Encoding: chunked\r\n"
                    f"\r\n"
                    f"{len(big):x}\r\n"
                ).encode() + big + b"\r\n0\r\n\r\n"
                sock.sendall(raw_req)
                raw_resp = sock.recv(4096)
            self.assertIn(b"413", raw_resp)


class StreamingOtaTempfileTest(unittest.TestCase):
    """验证 ESP32 与插座维护模块对跨 64KB 边界的临时文件流式校验。"""

    def test_esp32_and_plug_tempfile_validation_across_chunk_boundary(self):
        # 故意把 marker 放在 65536 字节扫描块边界上，验证重叠窗口不会漏检
        esp_marker = b"DEWY_TARGET:aqua:lolin_s3_mini\x00DEWY_OTA:2\x00DEWY_BUILD:" + b"b" * 32 + b"\x00"
        pad = 65536 - 10
        with tempfile.TemporaryFile() as tf:
            tf.write(b"\xe9" + b"\x00" * (pad - 1) + esp_marker + b"\x00" * 512)
            tf.seek(0)
            self.assertEqual(maintenance.validate_image(tf, "aqua", "lolin_s3_mini"), "b" * 32)

        plug_marker = b"DEWY_PLUG_TARGET:main:esp12e\x00DEWY_PLUG_OTA:1\x00DEWY_PLUG_BUILD:" + b"c" * 32 + b"\x00"
        with tempfile.TemporaryFile() as tf:
            tf.write(b"\xe9" + b"\x00" * (pad - 1) + plug_marker + b"\x00" * 512)
            tf.seek(0)
            self.assertEqual(plug_maintenance.validate_image(tf, "main", "esp12e"), "c" * 32)


class Ina219SingleReadTest(unittest.TestCase):
    """验证 INA219 每次 read() 只对 0x02 与 0x04 各执行一次 I2C 读事务。"""

    def test_reads_each_register_once(self):
        drv = INA219_UPS.__new__(INA219_UPS)
        drv.bus_num = 1
        drv.address = 0x43
        bus = MagicMock()
        # 0x02: (0x2710 >> 3) = 1250 -> 1250 * 0.004 = 5.00V; 0x04: -150mA (0xFF6A)
        bus.read_i2c_block_data.side_effect = lambda addr, reg, n: [0x27, 0x10] if reg == 0x02 else [0xFF, 0x6A]
        drv.bus = bus

        res = drv.read()
        self.assertEqual(res, {"voltage": 5.0, "current": -150.0})
        self.assertEqual(bus.read_i2c_block_data.call_count, 2)


class ExportSubprocessIsolationTest(unittest.TestCase):
    """验证延时导出子进程能够正常完成并汇报进度，且不污染主进程。"""

    def test_subprocess_worker_generates_gif_and_reports_progress(self):
        from PIL import Image
        from core.logic import photo_export

        with tempfile.TemporaryDirectory() as tmp:
            photo_dir = os.path.join(tmp, "photos")
            thumb_dir = os.path.join(photo_dir, "thumbs")
            cache_dir = os.path.join(tmp, "cache")
            os.makedirs(thumb_dir, exist_ok=True)
            os.makedirs(cache_dir, exist_ok=True)

            rows = []
            for d in ("2026-08-01", "2026-08-02"):
                fn = f"{d}.jpg"
                Image.new("RGB", (320, 240), color="green").save(os.path.join(photo_dir, fn), "JPEG")
                rows.append((d, fn))

            progress_events = []
            with patch.object(state, "PHOTO_DIR", photo_dir), \
                 patch.object(state, "THUMB_DIR", thumb_dir), \
                 patch.object(state, "EXPORT_CACHE_DIR", cache_dir), \
                 patch("core.database.query_photos_asc", return_value=rows):
                out = photo_export._export_timelapse_in_subprocess(
                    export_format="gif",
                    quality="sd",
                    fps=2.0,
                    watermark=True,
                    max_frames=10,
                    progress_callback=lambda c, t: progress_events.append((c, t)),
                )
            self.assertTrue(os.path.exists(out))
            self.assertGreater(os.path.getsize(out), 0)
            self.assertEqual(progress_events, [(1, 2), (2, 2)])


if __name__ == "__main__":
    unittest.main()
