# Dewy 自研 ESP8266 补光灯插座固件指南

适用于基于 **ESP-12F / ESP8266（4 MB Flash）** 的智能插座（`firmware/light_plug/`）。

## 核心特性
- **向下兼容**：完全兼容原有 `<topic>` 开关协议（`a1`/`b1`/`q1`/`c1=N` 与 `n1`/`f1`），可两只插座分批刷入与卖家固件混用。
- **防掉死四级恢复**：
  - 禁用 Wi-Fi Modem-Sleep（`WIFI_NONE_SLEEP`）+ 满功率发射（`20.5 dBm`），解决弱网下行丢包；
  - MQTT 指数退避重连（`1s → 30s`）；
  - Wi-Fi 断连 ≥ 45s 或假连接（MQTT 失联 ≥ 120s）自动重建 STA；
  - 连续失联 ≥ 5 分钟（连续重启 ≥ 3 次后放宽至 10 分钟）保存继电器状态与软时钟到 **RTC Memory** 后软重启，**不闪灯、不丢时钟**。
  - **Boot-Loop 安全模式**：开机 15 秒内连续异常复位 3 次自动跳过业务进最小维护模式，便于远程 OTA 修复。
- **离线自治**：树莓派实时将当天生效的 `on_min / off_min` 与 UTC 时间戳推送到 `<topic>/schedule`（仅日程变化时写 LittleFS）；MQTT 断开 ≥ 3 分钟后插座自动接管，按本地日程准时开关灯，物理冷启动安全默认关灯。
- **红蓝双色灯与物理按键**：
  - 蓝灯：在线常亮、连接/重连快闪、未连接/离线自治慢闪、配网 AP **双闪停顿**；
  - 红灯：随继电器通断亮灭（若硬件并接继电器，引脚留 `-1` 即可）；
  - 按键：短按本地切灯（在线与离线均与网页手动开关一致，覆盖至下一开/关边界）；长按 5 秒临时开启应急配网热点 `DewyPlug-XXXX`（`192.168.4.1`，默认密码 `dewyplug`，支持改 Wi-Fi/MQTT 与应急本地 OTA，10 分钟无操作自动退回 STA）。
- **主站统一调试与 OTA**：平时关闭 80 端口，所有状态遥测、免拆板安全 GPIO 探测/引脚保存、远程重启和无线 OTA 全部在 Dewy 网页设置页完成，走 `water_key` + 每插座独立 `maintenance_key` HMAC-SHA256 双向鉴权。

---

## 首次串口刷机步骤（每只插座只需 1 次）

> ⚠️ **安全底线**：连接 USB-TTL 前必须**彻底拔离 220V 市电**！把 CH340G 跳线帽插在 **3.3V** 档，严禁接 5V。

### 1. 为插座生成独立 `maintenance_key`
```bash
python3 -c "import secrets; print(secrets.token_hex(32))"
```
分别写入电脑与树莓派的私有 `hardware_config.toml`（不要提交 Git）：
```toml
[nodes.main.actuators.light]
driver = "MQTT_Relay"
topic = "aqua_light"
client_id = "dewy_plug_main"
maintenance_key = "<64位随机hex>"
```
（Wi-Fi SSID / 密码 / `mqtt_host` 会自动从该段、所属节点段、`[global]` 或配置中的其他节点继承。）

### 2. 接线进入下载模式
- CH340G ↔ 插座（优先插主板背面 6P 烧录孔；若无则接 ESP-12F 背面金色半孔）：
  - `3V3` ↔ `3V3`
  - `GND` ↔ `GND`
  - `TXD` ↔ `RX`
  - `RXD` ↔ `TX`
  - 上电瞬间将 `IO0` 短接到 `GND`（进入刷机模式后即可松开）。

### 3. 备份原厂 4 MB 固件（必做，随时可无损回滚）
直接使用 PlatformIO 已下载的 `esptool.py`（把 `<PORT>` 替换为实际串口如 `/dev/cu.usbserial-*`）：
```bash
python3 ~/.platformio/packages/tool-esptoolpy/esptool.py \
  --port <PORT> --baud 115200 \
  read_flash 0x00000 0x400000 data/backups/plug_vendor_backup.bin
```

### 4. 编译并刷入自研固件
```bash
# 刷水杉插座（main）
DEWY_NODE=main pio run -d firmware/light_plug -e esp12e -t upload --upload-port <PORT>

# 刷鱼缸插座（aqua）
DEWY_NODE=aqua pio run -d firmware/light_plug -e esp12e -t upload --upload-port <PORT>
```
刷完拔掉 `IO0–GND` 短接线和 CH340G，装回外壳插上 220V 电源。

### 5. 在 Dewy 网页端免拆板识别并保存引脚（1 分钟）
1. 同步树莓派代码、更新树莓派 `hardware_config.toml` 中对应的 `maintenance_key` 并重启 `dewy`，部署 Worker。
2. 打开你的 Dewy 网页端（`https://<your-worker-domain>/`）→ 选择对应设备 → **设置** → 展开 **补光灯插座调试与固件**。
3. 展开 **GPIO 探测与引脚映射**：
   - 逐个点击安全 GPIO 的 `H 2s` / `L 2s`，听继电器“咔哒”声并观察红/蓝灯亮灭，记录引脚号及是否低电平有效；
   - 按住插座侧面物理按键，点击 **读取 GPIO 电平**，电平变为 `LOW` 的那个脚即为按键引脚；
   - 选好后点击 **保存引脚配置**，插座立刻写入 LittleFS 并生效。

---

## 后续无线 OTA 升级（免拆壳）
1. 本地编译新镜像：
   ```bash
   DEWY_NODE=main pio run -d firmware/light_plug -e esp12e
   ```
2. 在 Dewy 网页端 → 设置 → **补光灯插座调试与固件** 中选择 `firmware/light_plug/.pio/build/esp12e/firmware.bin`，点击 **更新固件** 即可通过 MQTT 分块 + SHA-256 校验无线升级。
3. 若极端情况下连不上树莓派，长按插座物理按键 5 秒（蓝灯双闪停顿），手机/电脑连上热点 `DewyPlug-XXXX`（密码 `dewyplug`），访问 `http://192.168.4.1` 即可改网或本地上传 `.bin` 救砖。
