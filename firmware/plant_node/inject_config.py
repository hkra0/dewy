Import("env")
import os
import secrets
from pathlib import Path
try:
    import tomllib
except ImportError:
    import tomli as tomllib

root = Path(env.get("PROJECT_DIR"))
# Rollback needs the real SDK/bootloader option and Arduino's delayed-check hook.
# A compiler -D cannot retrofit a precompiled bootloader. Fail the build on an
# incompatible framework rather than publish an unprotected OTA image.
framework = Path(env.PioPlatform().get_package_dir("framework-arduinoespressif32"))
sdk = framework / "tools" / "sdk" / env.BoardConfig().get("build.mcu") / "sdkconfig"
sdk_text = sdk.read_text(encoding="utf-8")
core_text = (framework / "cores" / "esp32" / "esp32-hal-misc.c").read_text(encoding="utf-8")
if ("CONFIG_BOOTLOADER_APP_ROLLBACK_ENABLE=y" not in sdk_text
        or "CONFIG_APP_ROLLBACK_ENABLE=y" not in sdk_text
        or "if(!verifyRollbackLater())" not in core_text):
    raise ValueError("Framework must provide rollback-enabled SDK/bootloader and verifyRollbackLater hook")
path = root / "hardware_config.toml"
if not path.exists():
    path = root / "hardware_config.example.toml"
    print(f"WARNING: hardware_config.toml not found; falling back to {path.name}")
node_id = os.environ.get("DEWY_NODE") or env.GetProjectOption("custom_node", "")
if not node_id:
    raise ValueError("Select a target with DEWY_NODE or PlatformIO custom_node")
with path.open("rb") as f:
    raw = tomllib.load(f)
nodes = raw.get("nodes") or {}
global_cfg = raw.get("global") or {}
if node_id not in nodes or not isinstance(nodes[node_id], dict):
    raise ValueError(f"Unknown DEWY_NODE={node_id!r} in {path} (available: {', '.join(nodes.keys()) or 'none'})")
node = nodes[node_id]
if node.get("type") != "mqtt_node":
    raise ValueError(f"Firmware target {node_id!r} must have type='mqtt_node' (got {node.get('type')!r})")

required_fields = (
    ("WIFI_SSID", "wifi_ssid"),
    ("WIFI_PASSWORD", "wifi_password"),
    ("MQTT_HOST", "mqtt_host"),
    ("MQTT_CLIENT_ID", "mqtt_client_id"),
    ("MQTT_DATA_TOPIC", "topic"),
    ("MQTT_CONFIG_TOPIC", "config_topic"),
)
definitions = {}
missing = []
for macro, field in required_fields:
    val = os.environ.get(f"DEWY_{macro}")
    if val is None or val == "":
        val = node.get(field)
    if val is None or (isinstance(val, str) and not val and field != "wifi_password"):
        missing.append(field)
    else:
        definitions[macro] = str(val)
if missing:
    raise ValueError(f"Node {node_id!r} in {path} is missing required field(s): {', '.join(missing)}")

def pick_optional(env_name, field, default):
    val = os.environ.get(env_name)
    if val is not None and val != "":
        return val
    for src in (node, global_cfg):
        if isinstance(src, dict) and src.get(field) not in (None, ""):
            return str(src[field])
    return default

mqtt_port_raw = pick_optional("DEWY_MQTT_PORT", "mqtt_port", "1883")
try:
    mqtt_port = int(mqtt_port_raw)
    if not (1 <= mqtt_port <= 65535):
        raise ValueError
except ValueError:
    raise ValueError(f"Invalid mqtt_port {mqtt_port_raw!r}: must be 1..65535")

definitions["DEWY_TZ"] = pick_optional("DEWY_TZ", "tz", "CST-8")
definitions["DEWY_NTP_SERVER_1"] = pick_optional("DEWY_NTP_SERVER_1", "ntp_server_1", "pool.ntp.org")
definitions["DEWY_NTP_SERVER_2"] = pick_optional("DEWY_NTP_SERVER_2", "ntp_server_2", "time.cloudflare.com")

key = os.environ.get("DEWY_MAINTENANCE_KEY", node.get("maintenance_key", ""))
if key and (len(key) < 32 or not key.isascii()):
    raise ValueError("maintenance_key must be ASCII and at least 32 characters")
definitions.update(DEWY_NODE_ID=node_id, DEWY_BOARD=env.BoardConfig().id,
                   DEWY_BUILD_ID=secrets.token_hex(16), DEWY_MAINTENANCE_KEY=key)
if not key:
    print("Remote maintenance disabled: configure maintenance_key before the first USB flash")
env.Append(CPPDEFINES=[("MQTT_PORT", mqtt_port)] + [
    (k, env.StringifyMacro(v)) for k, v in definitions.items()
])
print(f"Firmware target: {node_id}")
