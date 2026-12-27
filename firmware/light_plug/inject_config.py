Import("env")
import os
import secrets
from pathlib import Path

try:
    import tomllib
except ImportError:
    import tomli as tomllib


def _first_node_value(nodes, key, default=""):
    for node_cfg in nodes.values():
        if isinstance(node_cfg, dict) and node_cfg.get(key):
            return str(node_cfg[key])
    return default


project_dir = Path(env.get("PROJECT_DIR"))
repo_root = project_dir.parent.parent
cfg_path = repo_root / "hardware_config.toml"
if not cfg_path.exists():
    cfg_path = repo_root / "hardware_config.example.toml"
    print(f"WARNING: hardware_config.toml not found; falling back to {cfg_path.name}")

with cfg_path.open("rb") as f:
    raw = tomllib.load(f)

nodes = raw.get("nodes", {})
global_cfg = raw.get("global", {})

node_id = os.environ.get("DEWY_NODE") or env.GetProjectOption("custom_node", "") or "main"
actuator_id = os.environ.get("DEWY_ACTUATOR") or env.GetProjectOption("custom_actuator", "") or "light"

if node_id not in nodes:
    raise ValueError(f"Unknown DEWY_NODE={node_id!r} in {cfg_path}")

node_cfg = nodes[node_id]
act_cfg = node_cfg.get("actuators", {}).get(actuator_id)
if not isinstance(act_cfg, dict):
    raise ValueError(f"Node {node_id!r} has no actuator {actuator_id!r} in {cfg_path}")


def pick(env_name, key, default=""):
    val = os.environ.get(env_name)
    if val is not None and val != "":
        return val
    for src in (act_cfg, node_cfg, global_cfg):
        if isinstance(src, dict) and src.get(key) not in (None, ""):
            return str(src[key])
    return _first_node_value(nodes, key, default)


wifi_ssid = pick("DEWY_WIFI_SSID", "wifi_ssid", "")
wifi_password = pick("DEWY_WIFI_PASSWORD", "wifi_password", "")
mqtt_host = pick("DEWY_MQTT_HOST", "mqtt_host", "")
if wifi_ssid and not mqtt_host:
    raise ValueError(
        "mqtt_host is required when wifi_ssid is configured "
        "(set DEWY_MQTT_HOST or mqtt_host in hardware_config.toml)"
    )
mqtt_port_raw = pick("DEWY_MQTT_PORT", "mqtt_port", "1883")
try:
    mqtt_port = int(mqtt_port_raw)
    if not (1 <= mqtt_port <= 65535):
        raise ValueError
except ValueError:
    raise ValueError(f"Invalid mqtt_port {mqtt_port_raw!r}: must be 1..65535")
ntp_server_1 = pick("DEWY_NTP_SERVER_1", "ntp_server_1", "pool.ntp.org")
ntp_server_2 = pick("DEWY_NTP_SERVER_2", "ntp_server_2", "time.cloudflare.com")
mqtt_topic = os.environ.get("DEWY_PLUG_TOPIC") or str(act_cfg.get("topic") or f"{node_id}_light")
client_id = os.environ.get("DEWY_PLUG_CLIENT_ID") or str(act_cfg.get("client_id") or f"dewy_plug_{node_id}")
ap_password = os.environ.get("DEWY_PLUG_AP_PASSWORD") or str(act_cfg.get("ap_password") or "dewyplug")
if len(ap_password) < 8 or not ap_password.isascii():
    raise ValueError("Plug ap_password must be ASCII and at least 8 characters (WPA2 requirement)")

maint_key = os.environ.get("DEWY_PLUG_MAINTENANCE_KEY")
if maint_key is None:
    maint_key = str(act_cfg.get("maintenance_key") or "")
if maint_key and (len(maint_key) < 32 or not maint_key.isascii()):
    raise ValueError("Plug maintenance_key must be ASCII and at least 32 characters")

build_id = os.environ.get("DEWY_BUILD_ID") or secrets.token_hex(16)
board_id = env.BoardConfig().id

definitions = {
    "WIFI_SSID": wifi_ssid,
    "WIFI_PASSWORD": wifi_password,
    "MQTT_HOST": mqtt_host,
    "MQTT_CLIENT_ID": client_id,
    "MQTT_TOPIC": mqtt_topic,
    "AP_PASSWORD": ap_password,
    "DEWY_NTP_SERVER_1": ntp_server_1,
    "DEWY_NTP_SERVER_2": ntp_server_2,
    "DEWY_NODE_ID": node_id,
    "DEWY_BOARD": board_id,
    "DEWY_BUILD_ID": build_id,
    "DEWY_MAINTENANCE_KEY": maint_key,
    "DEWY_FW_VERSION": "dewy-plug-1.0.7",
}

env.Append(CPPDEFINES=[("MQTT_PORT", mqtt_port)] + [
    (k, env.StringifyMacro(v)) for k, v in definitions.items()
])

print(f"Light plug target: node={node_id} actuator={actuator_id} topic={mqtt_topic} client={client_id}")
if not maint_key:
    print("WARNING: Plug maintenance_key is empty; authenticated MQTT debug/OTA is disabled")
