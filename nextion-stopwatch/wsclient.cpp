#include "wsclient.h"
#include "config.h"
#include "ui.h"
#include "settings.h"
#include "lang.h"
#include "api.h"
#include "wifimgr.h"
#include "weather.h"
#include "news.h"
#include <WiFi.h>
#include <mutex>
#include <vector>
#include <WiFiClientSecure.h>
#include <WebSocketsClient.h>
#include <HTTPUpdate.h>
#include <ArduinoJson.h>

// Threads: the network task (core 0) owns `ws` and does every slow network
// call — WebSocket, sign-up, offline-queue retries, weather/news — so a Wi-Fi
// drop or an unreachable server never freezes the screen or the LEDs. The
// Arduino loop (core 1) builds the state JSON and applies incoming messages;
// the two only meet in the mutex-guarded outbox / inbox below.
static WebSocketsClient ws;
static volatile bool sConnected = false;   // written by the network task
static volatile bool sStarted   = false;   // network task: ws begun with a token
static volatile bool sRevoked   = false;   // server rejected our token
static volatile bool sWeatherNow = true;   // fetch weather on the next idle pass
static volatile bool sNewsNow    = true;
static std::mutex          sMx;
static String              sOutbox;        // latest state JSON, "" = nothing new
static std::vector<String> sInbox;         // server messages for the loop task
static uint32_t sLastPushMs    = 0;
static const char* sLastStateName  = "";   // detect changes for immediate push
static const char* sLastScreenName = "";   // finer-grained change detection

// Firmware update requested by the dashboard. sOtaPath is relative to
// WifiMgr::apiBase(); sOtaStatus is reported in every state push ("" = nothing
// to report, "waiting" = queued until the session ends, "failed").
static String sOtaPath;
static String sOtaStatus;

// Read an integer setting and clamp it to [lo, hi]. Returns false if the
// key is missing or not a number.
static bool readInt(JsonDocument& doc, const char* key, int lo, int hi, int& out) {
    if (!doc[key].is<int>()) return false;
    out = doc[key].as<int>();
    if (out < lo) out = lo;
    if (out > hi) out = hi;
    return true;
}

static void onEvent(WStype_t type, uint8_t* payload, size_t length) {
    switch (type) {
        case WStype_CONNECTED:
            sConnected = true;
            Serial.println("[ws] connected");
            break;
        case WStype_DISCONNECTED:
            sConnected = false;
            Serial.println("[ws] disconnected");
            break;
        case WStype_ERROR:
            Serial.printf("[ws] error len=%u\n", (unsigned)length);
            break;
        case WStype_TEXT: {
            std::lock_guard<std::mutex> lock(sMx);
            if (sInbox.size() < 16) sInbox.push_back(String((const char*)payload, length));
            break;
        }
        default:
            break;
    }
}

// Runs on the loop task: settings and touches touch UI state.
static void applyMessage(const String& payload) {
    // Server → device control. Settings message shape (all fields
    // optional, any subset may be present):
    //   { "type": "settings",
    //     "color":              "#RRGGBB",   // clock/stopwatch digits
    //     "colon_color":        "#RRGGBB",   // the two dots
    //     "clock_style":        "d:...|c:..."// per-digit / cycle, "" = off
    //     "demo":               bool,        // showcase animation
    //     "brightness":         0..255,      // LED matrix brightness
    //     "display_brightness": 0..100,      // Nextion backlight %
    //     "sleep_timeout_sec":  0..65535,    // 0 disables auto-sleep
    //     "sleep_on_idle":      bool,       // sleep from idle too
    //     "language":           "en"|"de",   // Nextion UI language
    //     "pomodoro_min":       0..120,      // focus block (0 = off)
    //     "break_min":          1..60,
    //     "reminder_min":       0..480,      // idle reminder (0 = off)
    //     "night_start":        0..23,       // night mode window
    //     "night_end":          0..23,
    //     "night_brightness":   0..255 }
    // Firmware update: { "type": "ota", "path": "/firmware/<token>.bin" }
    JsonDocument doc;
    DeserializationError err = deserializeJson(doc, payload);
    if (err) {
        Serial.printf("[ws] bad msg: %s\n", err.c_str());
        return;
    }
    const char* msgType = doc["type"] | "";
    if (strcmp(msgType, "auth") == 0) {
        // Sent just before the server closes a socket whose token it
        // no longer accepts (device revoked or deleted).
        if (strcmp(doc["status"] | "", "revoked") == 0) sRevoked = true;
    } else if (strcmp(msgType, "settings") == 0) {
        if (doc["color"].is<const char*>()) {
            Settings::setClockColorHex(doc["color"].as<String>());
        }
        if (doc["colon_color"].is<const char*>()) {
            Settings::setColonColorHex(doc["colon_color"].as<String>());
        }
        if (doc["clock_style"].is<const char*>()) {
            Settings::setClockStyle(doc["clock_style"].as<String>());
        }
        if (doc["demo"].is<bool>()) {
            Settings::setDemo(doc["demo"].as<bool>());
        }
        if (doc["brightness"].is<int>()) {
            int b = doc["brightness"].as<int>();
            if (b < 0)   b = 0;
            if (b > 255) b = 255;
            Settings::setBrightness((uint8_t)b);
        }
        if (doc["display_brightness"].is<int>()) {
            int p = doc["display_brightness"].as<int>();
            if (p < 0)   p = 0;
            if (p > 100) p = 100;
            Settings::setDisplayBrightness((uint8_t)p);
        }
        if (doc["sleep_timeout_sec"].is<int>()) {
            int s = doc["sleep_timeout_sec"].as<int>();
            if (s < 0)     s = 0;
            if (s > 65535) s = 65535;
            Settings::setSleepTimeoutSec((uint16_t)s);
        }
        if (doc["sleep_on_idle"].is<bool>()) {
            Settings::setSleepOnIdle(doc["sleep_on_idle"].as<bool>());
        }
        if (doc["language"].is<const char*>()) {
            Language l = Lang::fromCode(doc["language"].as<const char*>());
            if (l != Settings::language()) {
                Settings::setLanguage(l);
                UI::redraw();   // repaint the current screen in the new language
            }
        }
        int v;
        if (readInt(doc, "pomodoro_min",     0, 120, v)) Settings::setPomodoroMin((uint8_t)v);
        if (readInt(doc, "break_min",        1, 60,  v)) Settings::setBreakMin((uint8_t)v);
        if (readInt(doc, "reminder_min",     0, 480, v)) Settings::setReminderMin((uint16_t)v);
        if (readInt(doc, "night_start",      0, 23,  v)) Settings::setNightStart((uint8_t)v);
        if (readInt(doc, "night_end",        0, 23,  v)) Settings::setNightEnd((uint8_t)v);
        if (readInt(doc, "night_brightness", 0, 255, v)) Settings::setNightBrightness((uint8_t)v);
        Serial.printf("[ws] settings applied clock=%s colon=%s bright=%u disp=%u sleep=%u idle=%d lang=%s\n",
                      Settings::clockColorHex().c_str(),
                      Settings::colonColorHex().c_str(),
                      Settings::brightness(),
                      Settings::displayBrightness(),
                      Settings::sleepTimeoutSec(),
                      (int)Settings::sleepOnIdle(),
                      Lang::code(Settings::language()));
    } else if (strcmp(msgType, "ota") == 0) {
        const char* path = doc["path"] | "";
        if (path[0] == '/') {
            sOtaPath   = path;
            sOtaStatus = "waiting";
            Serial.printf("[ota] requested %s\n", path);
        }
    } else if (strcmp(msgType, "remote_touch") == 0) {
        // Remote control — inject a synthetic touch as if the user
        // had pressed/released the physical Nextion at (x,y).
        int  x       = doc["x"]       | -1;
        int  y       = doc["y"]       | -1;
        bool pressed = doc["pressed"] | true;
        if (x >= 0 && y >= 0) {
            UI::injectTouch(x, y, pressed);
            Serial.printf("[ws] remote touch x=%d y=%d %s\n",
                          x, y, pressed ? "down" : "up");
        }
    }
}

// Loop task: snapshot the UI into the outbox; the network task sends it.
static void pushState() {
    if (!sConnected) return;

    UI::LiveSnapshot s = UI::getLiveSnapshot();

    JsonDocument doc;
    doc["type"]            = "state";
    doc["hardware_id"]     = Api::hardwareId();
    doc["state"]           = s.state;
    doc["screen"]          = s.screen;
    doc["paused"]          = s.paused;
    doc["elapsed_seconds"] = s.elapsedSec;
    // Lets the dashboard mirror render its labels in the same language as
    // the physical screen.
    doc["language"]        = Lang::code(Settings::language());
    doc["fw"]              = FW_VERSION;
    doc["queued"]          = Api::queuedCount();
    if (sOtaStatus.length()) doc["ota_status"] = sOtaStatus;
    if (s.clientId >= 0) {
        doc["client_id"]    = s.clientId;
        doc["client_name"]  = s.clientName;
        doc["client_color"] = s.clientColor;
    }
    if (s.projectId >= 0) {
        doc["project_id"]    = s.projectId;
        doc["project_name"]  = s.projectName;
        doc["project_color"] = s.projectColor;
    }
    if (s.appId >= 0) {
        doc["app_id"]   = s.appId;
        doc["app_name"] = s.appName;
    }
    if (s.categoryName.length()) {
        doc["category_name"] = s.categoryName;
    }
    if (s.startIso.length()) {
        doc["start_timestamp"] = s.startIso;
    }

    // Screen-specific extras (list rows, weather, news, toast text...) so the
    // dashboard remote can render a faithful mirror without a side fetch.
    UI::writeStateExtras(doc);

    String body;
    serializeJson(doc, body);
    {
        std::lock_guard<std::mutex> lock(sMx);
        sOutbox = body;   // only the newest state matters
    }
    sLastStateName  = s.state;
    sLastScreenName = s.screen;
}

static void startWs() {
    sStarted = true;
    sRevoked = false;
    ws.setExtraHeaders((String("X-Device-Id: ") + Api::hardwareId() +
                        "\r\nX-Device-Token: " + Api::token() +
                        "\r\nX-Device-Ssid: " + Api::ssid()).c_str());
    if (SERVER_TLS) {
        ws.beginSslWithCA(WifiMgr::serverHost().c_str(), WifiMgr::serverPort(),
                          WS_PATH, SERVER_CA_PEM);
    } else {
        ws.begin(WifiMgr::serverHost(), WifiMgr::serverPort(), WS_PATH);
    }
    ws.onEvent(onEvent);
    ws.setReconnectInterval(5000);
    // Liveness pings — sent every 15 s, disconnect if no pong in 3 attempts.
    ws.enableHeartbeat(15000, 3000, 2);
}

static void netTask(void*) {
    uint32_t lastEnroll = 0, lastQueue = 0, lastWeather = 0, lastNews = 0;
    for (;;) {
        vTaskDelay(pdMS_TO_TICKS(10));
        // No link: don't touch the socket at all. The ESP reconnects Wi-Fi by
        // itself; each WebSocket connect attempt would only wait for a timeout.
        // (sConnected follows the library's own events: a short drop may not
        // break the TCP connection at all.)
        if (WiFi.status() != WL_CONNECTED) {
            vTaskDelay(pdMS_TO_TICKS(250));
            continue;
        }
        uint32_t now = millis();
        UI::Screen scr = UI::current();
        bool idle = (scr == UI::SCR_IDLE || scr == UI::SCR_SLEEP);

        // Sign up until the dashboard accepts this device.
        if (!Api::hasToken() && (lastEnroll == 0 || now - lastEnroll >= 10000UL)) {
            lastEnroll = now | 1;
            Api::enroll();
        }
        if (!sStarted && Api::hasToken()) startWs();

        if (sStarted) {
            ws.loop();
            if (sRevoked) {
                // Stop reconnecting with a dead token and sign up again.
                ws.disconnect();
                sStarted = false;
                sConnected = false;
                sRevoked = false;
                Api::clearToken();
                lastEnroll = 0;
                continue;
            }
            String out;
            {
                std::lock_guard<std::mutex> lock(sMx);
                out = sOutbox;
                sOutbox = "";
            }
            if (out.length() && sConnected) ws.sendTXT(out);
        }

        // Sessions saved while the server was unreachable.
        if (Api::hasToken() && now - lastQueue >= 60000UL) {
            lastQueue = now;
            Api::flushQueue();
        }
        // Idle-screen feeds, only while idle (that's where they are shown).
        if (idle && (sWeatherNow || now - lastWeather > WEATHER_REFRESH_MS)) {
            sWeatherNow = false;
            lastWeather = now;
            Weather::refresh();
        }
        if (idle && (sNewsNow || now - lastNews > NEWS_REFRESH_MS)) {
            sNewsNow = false;
            lastNews = now;
            News::refresh();
        }
    }
}

namespace WsClient {

void start() {
    Api::hardwareId();   // fill the lazy caches before two tasks read them
    Api::macAddress();
    Api::queuedCount();
    // Core 0, next to the Wi-Fi stack; TLS handshakes need a deep stack.
    xTaskCreatePinnedToCore(netTask, "net", 12288, nullptr, 1, nullptr, 0);
}

void refreshWeather() { sWeatherNow = true; }

void loop() {
    std::vector<String> inbox;
    {
        std::lock_guard<std::mutex> lock(sMx);
        inbox.swap(sInbox);
    }
    for (const String& m : inbox) applyMessage(m);

    // Sign-up state changed on the network task → repaint the idle footer.
    static Api::AuthState lastAuth = Api::AUTH_UNKNOWN;
    Api::AuthState auth = Api::authState();
    if (auth != lastAuth) {
        lastAuth = auth;
        UI::redraw();
    }

    if (WiFi.status() != WL_CONNECTED) return;

    UI::LiveSnapshot s = UI::getLiveSnapshot();
    bool isActive = (strcmp(s.state, "running") == 0 ||
                     strcmp(s.state, "paused")  == 0 ||
                     strcmp(s.state, "confirm") == 0);
    uint32_t interval = isActive ? 1000UL : 5000UL;

    uint32_t now = millis();
    bool stateChanged  = (sLastStateName  && strcmp(sLastStateName,  s.state)  != 0);
    bool screenChanged = (sLastScreenName && strcmp(sLastScreenName, s.screen) != 0);

    // Push immediately on any state or screen transition so the remote-
    // control UI mirrors the device within one tick of the user's action.
    if (stateChanged || screenChanged || now - sLastPushMs >= interval) {
        sLastPushMs = now;
        pushState();
    }
}

bool isConnected() { return sConnected; }

void runPendingOta() {
    if (!sOtaPath.length()) return;
    // Never interrupt a session; install once the device is back home.
    UI::Screen scr = UI::current();
    if (UI::sessionActive() || (scr != UI::SCR_IDLE && scr != UI::SCR_SLEEP)) return;
    if (WiFi.status() != WL_CONNECTED) return;

    String url = WifiMgr::apiBase() + sOtaPath;
    sOtaPath = "";
    Serial.printf("[ota] installing from %s\n", url.c_str());
    UI::showBootMessage(TR(S_UPDATING));

    // The server sends an x-MD5 header, which HTTPUpdate checks before it
    // switches partitions — a truncated download never boots.
    WiFiClientSecure tls;
    WiFiClient plain;
    if (SERVER_TLS) tls.setCACert(SERVER_CA_PEM);
    WiFiClient& client = SERVER_TLS ? (WiFiClient&)tls : plain;
    httpUpdate.rebootOnUpdate(true);
    httpUpdate.update(client, url);

    // Only reached when the update did not happen.
    Serial.printf("[ota] failed: %s\n", httpUpdate.getLastErrorString().c_str());
    sOtaStatus = "failed";
    UI::toast(TR(S_UPDATE_FAILED), 2500, UI::SCR_IDLE);
}

}  // namespace WsClient
