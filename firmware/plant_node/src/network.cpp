#include "network.h"
#include "config.h"
#include <WiFi.h>
#include <ESPmDNS.h>
#include <PubSubClient.h>
#include <ArduinoJson.h>
#include "maintenance.h"

#ifndef WIFI_SSID
#define WIFI_SSID "YOUR_WIFI_SSID"
#endif

#ifndef WIFI_PASSWORD
#define WIFI_PASSWORD "YOUR_WIFI_PASSWORD"
#endif

#ifndef MQTT_HOST
#define MQTT_HOST ""
#endif

#ifndef MQTT_PORT
#define MQTT_PORT 1883
#endif

#ifndef DEWY_NTP_SERVER_1
#define DEWY_NTP_SERVER_1 "pool.ntp.org"
#endif

#ifndef DEWY_NTP_SERVER_2
#define DEWY_NTP_SERVER_2 "time.cloudflare.com"
#endif

#ifndef MQTT_CLIENT_ID
#define MQTT_CLIENT_ID "ESP32_Aqua_Node"
#endif

#ifndef MQTT_DATA_TOPIC
#define MQTT_DATA_TOPIC "sensor/esp32/aqua_data"
#endif

#ifndef MQTT_CONFIG_TOPIC
#define MQTT_CONFIG_TOPIC "device/aqua/config"
#endif

#include "temperature_alarm.h"
#include <atomic>
#include <errno.h>
#include <esp_netif.h>
#include <esp_sntp.h>
#include <esp_task_wdt.h>
#include <freertos/FreeRTOS.h>
#include <freertos/queue.h>
#include <freertos/semphr.h>
#include <freertos/task.h>
#include <lwip/dns.h>
#include <lwip/priv/tcpip_priv.h>
#include <sys/select.h>
#include <sys/socket.h>
class BudgetWiFiClient : public WiFiClient {
public:
    int connect(IPAddress ip,uint16_t port) override { return WiFiClient::connect(ip,port,250); }
    // PubSubClient::connect()/readByte() 会在无数据时自旋等待；在 ESP32 上 yield() 不让出给低优先级 IDLE0，
    // 这里在无可读字节时喂狗并让出 1 tick，彻底避免 Core 0 IDLE0 看门狗复位。
    int available() override {
        int n=WiFiClient::available();
        if(n==0) {
            esp_task_wdt_reset();
            vTaskDelay(1);
        }
        return n;
    }
    // 默认 WiFiClient::write() 最多阻塞 10s（10x1s select），超过默认 5s 任务看门狗。
    // 这里把单次发送总预算钳在 1s 内并按 200ms 步进；若未写完立即 stop() 关闭半截流，
    // 防止 PubSubClient::connect()/loop() 忽略返回值把残缺 MQTT 控制包留在打开的连接上。
    size_t write(const uint8_t* buf,size_t size) override {
        const int sfd=fd();
        if(!_connected || sfd<0 || sfd>=FD_SETSIZE || !buf || size==0) return 0;
        size_t sent=0;
        const uint32_t deadline=millis()+1000UL;
        while(sent<size) {
            esp_task_wdt_reset();
            int32_t rem=int32_t(deadline-millis());
            if(rem<=0) break;
            fd_set wset;
            FD_ZERO(&wset);
            FD_SET(sfd,&wset);
            struct timeval tv;
            tv.tv_sec=0;
            tv.tv_usec=(rem>200 ? 200 : rem)*1000;
            int rc=select(sfd+1,nullptr,&wset,nullptr,&tv);
            if(rc<0) { stop(); break; }
            if(rc==0) continue;
            ssize_t n=send(sfd,buf+sent,size-sent,MSG_DONTWAIT);
            if(n>0) {
                sent+=size_t(n);
            } else if(n==0 || errno==EAGAIN || errno==EWOULDBLOCK) {
                vTaskDelay(pdMS_TO_TICKS(5));
            } else {
                stop();
                break;
            }
        }
        if(sent<size) stop();
        return sent;
    }
    using WiFiClient::write;
};
struct BoundedDnsState {
    SemaphoreHandle_t sem=nullptr;
    std::atomic<uint32_t> addr{0};
    std::atomic<bool> in_flight{false}; // 仅在 lwIP tcpip_thread (tiT) 串行读写
};
static BoundedDnsState g_dns{};
struct DnsApiCall {
    struct tcpip_api_call_data call;
    const char* host;
    uint32_t immediate_addr;
    bool wait_needed;
};
static void bounded_dns_cb(const char*,const ip_addr_t* ipaddr,void* arg) {
    auto* st=static_cast<BoundedDnsState*>(arg);
    uint32_t ip4=(ipaddr && IP_IS_V4(ipaddr)) ? ip_2_ip4(ipaddr)->addr : 0u;
    st->addr.store(ip4,std::memory_order_release);
    st->in_flight.store(false,std::memory_order_release);
    if(st->sem) xSemaphoreGive(st->sem);
}
static err_t dns_start_on_tcpip(struct tcpip_api_call_data* raw) {
    auto* req=reinterpret_cast<DnsApiCall*>(raw);
    req->immediate_addr=0;
    req->wait_needed=false;
    if(g_dns.in_flight.load(std::memory_order_relaxed)) {
        req->wait_needed=true;
        return ERR_INPROGRESS;
    }
    if(g_dns.sem) xSemaphoreTake(g_dns.sem,0);
    g_dns.addr.store(0u,std::memory_order_relaxed);
    ip_addr_t addr{};
    err_t err=dns_gethostbyname_addrtype(req->host,&addr,&bounded_dns_cb,&g_dns,LWIP_DNS_ADDRTYPE_IPV4);
    if(err==ERR_OK) {
        req->immediate_addr=IP_IS_V4(&addr) ? ip_2_ip4(&addr)->addr : 0u;
        return ERR_OK;
    }
    if(err==ERR_INPROGRESS) {
        g_dns.in_flight.store(true,std::memory_order_release);
        req->wait_needed=true;
        return ERR_INPROGRESS;
    }
    return err;
}
// 线程安全的有界 DNS 解析：ESP32 Arduino 未开启 LWIP_TCPIP_CORE_LOCKING，
// 必须通过 tcpip_api_call() 将 dns_gethostbyname_addrtype 派发到 tcpip_thread (tiT)，
// 再用二值信号量按 20ms 步进等待并喂狗，单次上限 1500ms。
static bool resolve_host_bounded(const char* host,IPAddress& out,uint32_t timeout_ms) {
    if(!host || !host[0] || !g_dns.sem) return false;
    if(out.fromString(host)) return out!=IPAddress(0,0,0,0);
    DnsApiCall req{};
    req.host=host;
    err_t err=tcpip_api_call(&dns_start_on_tcpip,&req.call);
    if(err==ERR_OK) {
        out=IPAddress(req.immediate_addr);
        return out!=IPAddress(0,0,0,0);
    }
    if(err!=ERR_INPROGRESS || !req.wait_needed) return false;
    uint32_t start=millis();
    while(uint32_t(millis()-start)<timeout_ms) {
        esp_task_wdt_reset();
        if(xSemaphoreTake(g_dns.sem,pdMS_TO_TICKS(20))==pdTRUE) {
            out=IPAddress(g_dns.addr.load(std::memory_order_acquire));
            return out!=IPAddress(0,0,0,0);
        }
        if(!g_dns.in_flight.load(std::memory_order_acquire)) {
            out=IPAddress(g_dns.addr.load(std::memory_order_acquire));
            return out!=IPAddress(0,0,0,0);
        }
    }
    return false;
}
static BudgetWiFiClient espClient;
static PubSubClient client(espClient);
struct Message { char text[2048]; };
static QueueHandle_t configIn, configOut, dataOut, feedingIn;
static bool enqueue(QueueHandle_t q,const String& text) {
    if(text.length()>=sizeof(Message::text)) { RemoteSerial.println("MQTT JSON too large"); return false; }
    Message m{}; text.toCharArray(m.text,sizeof(m.text)); return xQueueOverwrite(q,&m)==pdPASS;
}
void network_publish_config_state() { enqueue(configOut,config_to_json()); }
static void callback(char* topic,byte* payload,unsigned length) {
    if(String(topic)==String(MQTT_CONFIG_TOPIC)+"/maintenance/set") {
        maintenance_command(payload,length); return;
    }
    if(String(topic)==String(MQTT_CONFIG_TOPIC)+"/feeding/set") {
        StaticJsonDocument<256> doc;
        if(!deserializeJson(doc,payload,length)) {
            const char* act=doc["action"] | "";
            if(strcmp(act,"feed")==0 || strcmp(act,"skip")==0 || strcmp(act,"undo")==0) {
                FeedingRemoteCommand cmd{};
                strncpy(cmd.action,act,sizeof(cmd.action)-1);
                xQueueOverwrite(feedingIn,&cmd);
            } else if(strcmp(act,"set_state")==0 &&
                      doc["action_date"].is<int>() &&
                      doc["fed_utc"].is<int64_t>() &&
                      doc["score"].is<float>()) {
                FeedingRemoteCommand cmd{};
                strncpy(cmd.action,act,sizeof(cmd.action)-1);
                cmd.action_date=doc["action_date"].as<int>();
                cmd.fed_utc=doc["fed_utc"].as<int64_t>();
                cmd.score=doc["score"].as<float>();
                xQueueOverwrite(feedingIn,&cmd);
            }
        }
        return;
    }
    if(strcmp(topic,MQTT_CONFIG_TOPIC "/set")!=0) return;
    if(length>=sizeof(Message::text)) return;
    Message m{}; memcpy(m.text,payload,length); xQueueOverwrite(configIn,&m);
}
static bool publish(const char* topic,const char* json,bool retain=false) {
    // 4096 bytes includes MQTT header, topic and JSON, not just document capacity.
    if(strlen(topic)+strlen(json)+9>4096) return false;
    bool ok=client.publish(topic,json,retain);
    if(!ok) {
        // Close socket immediately on partial write failure so PubSubClient cannot
        // splice the next packet onto a truncated MQTT frame.
        espClient.stop();
        RemoteSerial.println("MQTT publish failed; snapshot retained for reconnect");
    }
    return ok;
}
static void network_task(void*) {
    esp_task_wdt_add(nullptr);
    WiFi.mode(WIFI_STA); WiFi.begin(WIFI_SSID,WIFI_PASSWORD);
    client.setSocketTimeout(1);
    client.setCallback(callback); client.setBufferSize(4096);
    bool wasWifi=false, ntpConfigured=false, mqttDownTracked=false;
    uint32_t retry=0, wifiRetry=millis(), mqttDownSince=0, lastWifiReset=0, backoff=1000;
    Message latest{}, cfg{}; bool dataPending=false, configPending=false;
    for(;;) {
        esp_task_wdt_reset();
        if(xQueueReceive(dataOut,&latest,0)==pdPASS) dataPending=true;
        if(xQueueReceive(configOut,&cfg,0)==pdPASS) configPending=true;
        uint32_t now=millis(); bool wifi=WiFi.status()==WL_CONNECTED;
        if(!wifi) {
            wasWifi=false;
            mqttDownTracked=false;
            if(uint32_t(now-wifiRetry)>=30000) { WiFi.reconnect(); wifiRetry=now; }
        } else {
            if(!wasWifi) {
                MDNS.end();
                MDNS.begin(MQTT_CLIENT_ID);
                if(!ntpConfigured) {
                    // 使用线程安全的 esp_sntp_*（经 tcpip_thread 串行化），且不调用 configTzTime()
                    // 避免并发改写 TZ 环境变量；TZ 已在 setup() 单线程阶段设置完成。
                    esp_netif_init();
                    if(esp_sntp_enabled()) esp_sntp_stop();
                    esp_sntp_setoperatingmode(ESP_SNTP_OPMODE_POLL);
                    esp_sntp_setservername(0,DEWY_NTP_SERVER_1);
                    esp_sntp_setservername(1,DEWY_NTP_SERVER_2);
                    esp_sntp_init();
                    ntpConfigured=true;
                }
                wasWifi=true;
            }
            if(client.connected()) {
                mqttDownTracked=false;
            } else {
                if(!mqttDownTracked) { mqttDownTracked=true; mqttDownSince=now; }
                // Recover zombie Wi-Fi (WL_CONNECTED but broker unreachable for >=120s).
                if(uint32_t(now-mqttDownSince)>=120000 && uint32_t(now-lastWifiReset)>=60000) {
                    lastWifiReset=now;
                    mqttDownSince=now;
                    espClient.stop();
                    WiFi.disconnect(false);
                    WiFi.reconnect();
                    RemoteSerial.println("MQTT stuck on connected WiFi; reconnecting WiFi");
                    vTaskDelay(pdMS_TO_TICKS(100));
                    continue;
                }
            }
            if(!client.connected() && MQTT_HOST[0]!='\0' && uint32_t(now-retry)>=backoff) {
                IPAddress ip;
                bool found=ip.fromString(MQTT_HOST);
                if(!found) { ip=MDNS.queryHost(MQTT_HOST,250); found=ip!=IPAddress(0,0,0,0); }
                if(!found) { found=resolve_host_bounded(MQTT_HOST,ip,1500); }
                esp_task_wdt_reset();
                if(found) {
                    client.setServer(ip,MQTT_PORT);
                    if(client.connect(MQTT_CLIENT_ID)) {
                        bool sub_ok=client.subscribe(MQTT_CONFIG_TOPIC "/set")
                            && client.subscribe(MQTT_CONFIG_TOPIC "/feeding/set")
                            && client.subscribe(MQTT_CONFIG_TOPIC "/maintenance/set",1);
                        if(sub_ok) {
                            maintenance_connected();
                            Message request{}; xQueueOverwrite(configIn,&request);
                            dataPending=latest.text[0]; configPending=cfg.text[0]; backoff=1000;
                            mqttDownTracked=false;
                        } else {
                            espClient.stop();
                            backoff=std::min(backoff*2,30000u);
                            RemoteSerial.println("MQTT subscribe failed; resetting session");
                        }
                    } else backoff=std::min(backoff*2,30000u);
                } else backoff=std::min(backoff*2,30000u);
                // 在尝试结束后刷新 retry，防止 DNS/connect 耗尽整个初始退避窗口
                retry=millis();
            }
            if(client.connected()) {
                esp_task_wdt_reset();
                client.loop();
                if(configPending && publish(MQTT_CONFIG_TOPIC "/state",cfg.text,true)) configPending=false;
                if(dataPending && publish(MQTT_DATA_TOPIC,latest.text)) dataPending=false;
            }
        }
        esp_task_wdt_reset();
        maintenance_tick(client.connected());
        vTaskDelay(pdMS_TO_TICKS(10));
    }
}
void network_init() {
    g_dns.sem=xSemaphoreCreateBinary();
    maintenance_set_transport([](const char* topic,const char* text,bool retain) {
        return publish(topic,text,retain);
    });
    configIn=xQueueCreate(1,sizeof(Message)); configOut=xQueueCreate(1,sizeof(Message)); dataOut=xQueueCreate(1,sizeof(Message)); feedingIn=xQueueCreate(1,sizeof(FeedingRemoteCommand));
    network_publish_config_state();
    // OTA command verification + chunk decoding + signed ACK have nested frames.
    xTaskCreate(network_task,"mqtt",16384,nullptr,1,nullptr);
}
void network_loop() {
    Message m{};
    if(xQueueReceive(configIn,&m,0)==pdPASS) {
        if(m.text[0]) config_apply(m.text);
        network_publish_config_state();
    }
    FeedingRemoteCommand cmd{};
    if(xQueueReceive(feedingIn,&cmd,0)==pdPASS) {
        feeding_remote_command(cmd);
    }
}
bool network_publish_data(const SensorReadings& s,const FeedingState& f) {
    StaticJsonDocument<3072> doc;
    doc["data_version"]=2;
    if(s.temp_ok) doc["temperature"]=s.temperature; else doc["temperature"]=nullptr;
    if(s.hum_ok) doc["humidity"]=s.humidity; else doc["humidity"]=nullptr;
    if(s.press_ok) doc["pressure"]=s.pressure; else doc["pressure"]=nullptr;
    if(s.water_temp_ok) doc["water_temp"]=s.water_temp; else doc["water_temp"]=nullptr;
    doc["water_temp_valid"]=s.water_temp_ok; doc["water_temp_age"]=s.water_temp_age/1000;
    doc["fed"]=f.is_fed ? 1 : 0;
    if(f.fed_time.length()) doc["fed_time"]=f.fed_time; else doc["fed_time"]=nullptr;
    doc["feeding_state"]=f.status; doc["feeding_score"]=f.score;
    doc["meals_fed"]=f.meals_fed; doc["meals_skipped"]=f.meals_skipped; doc["meals_target"]=f.meals_target;
    if(f.next_meal_time.length()) doc["next_meal_time"]=f.next_meal_time; else doc["next_meal_time"]=nullptr;
    if(f.next_date) doc["next_prompt_date"]=f.next_date; else doc["next_prompt_date"]=nullptr;
    doc["time_valid"]=bool(local_time_now().date);
    auto alarms=doc.createNestedArray("alarms");
    const char* names[]={"probe","high","low","change"};
    for(int i=0;i<aqua::AlarmCount;i++) {
        const auto& e=temperature_alarms.events[i]; if(!e.active) continue;
        auto a=alarms.createNestedObject(); a["kind"]=names[i]; a["event_id"]=e.id;
        a["triggered_at"]=e.triggered_utc;
        a["acknowledged"]=e.acknowledged; a["silenced"]=e.silenced; a["silent_until"]=e.silent_until;
        if(i==aqua::Change) a["direction"]=temperature_alarms.direction;
    }
    if(doc.overflowed()) { RemoteSerial.println("MQTT document overflow"); return false; }
    String json; serializeJson(doc,json); return enqueue(dataOut,json);
}
