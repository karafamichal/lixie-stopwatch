// Implementation of REST API calls.
//   - fetchClients(), fetchProjects(), fetchApps() use HTTP GET
//     and parse JSON responses into Entity arrays.
//   - postTimelog() sends the measured duration to the server.
// On error (no WiFi, bad JSON, timeout) they return -1 or false.
// ============================================================================

#include "api.h"
#include "config.h"
#include "utf8cp1250.h"
#include "wifimgr.h"
#include <WiFi.h>
#include <HTTPClient.h>
#include <ArduinoJson.h>
#include <Preferences.h>
#include <mutex>

namespace {

// Offline queue: one JSON array in NVS namespace "queue", key "q".
// Entry shape: {"c":clientId,"p":projectId,"a":appId,"s":"ISO start","d":seconds}
int sQueued = -1;   // cached size, -1 = not read yet

void loadQueue(JsonDocument& doc) {
    Preferences p;
    p.begin("queue", true);
    String raw = p.getString("q", "[]");
    p.end();
    if (deserializeJson(doc, raw) || !doc.is<JsonArray>()) doc.to<JsonArray>();
    sQueued = doc.as<JsonArray>().size();
}

void saveQueue(JsonDocument& doc) {
    String raw;
    serializeJson(doc, raw);
    Preferences p;
    p.begin("queue", false);
    p.putString("q", raw);
    p.end();
    sQueued = doc.as<JsonArray>().size();
}

// Both the loop task and the network task use the token and the offline
// queue; these locks keep each read-modify-write whole.
std::mutex sTokenMx;
std::mutex sQueueMx;

// Device token, persisted in NVS namespace "auth" (survives OTA updates).
String sToken;
bool   sTokenLoaded = false;
Api::AuthState sAuth = Api::AUTH_UNKNOWN;

void saveToken(const String& t) {
    std::lock_guard<std::mutex> lock(sTokenMx);
    Preferences p;
    p.begin("auth", false);
    if (t.length()) p.putString("token", t); else p.remove("token");
    p.end();
    sToken = t;
    sTokenLoaded = true;
}

// https URLs are checked against the pinned CA (SERVER_CA_PEM).
bool beginUrl(HTTPClient& http, const String& url) {
    return SERVER_TLS ? http.begin(url, SERVER_CA_PEM) : http.begin(url);
}

void addAuthHeaders(HTTPClient& http) {
    http.addHeader("X-Device-Id", Api::hardwareId());
    http.addHeader("X-Device-Ssid", Api::ssid());
    http.addHeader("X-Device-Token", Api::token());
}

// Common GET helper. Caller provides a JsonDocument; we fill it from the
// response body. Returns HTTP status code or a negative transport code on
// failure:
//   -1 = WiFi not connected
//   -2 = http.begin() refused the URL
//   -3 = JSON deserialization failed on a 200 response
// All paths print a one-line diagnostic so failures aren't silent.
int httpGetJson(const String& url, JsonDocument& doc) {
    if (WiFi.status() != WL_CONNECTED) {
        Serial.printf("[api] GET %s skipped (no WiFi)\n", url.c_str());
        return -1;
    }
    HTTPClient http;
    http.setTimeout(5000);
    if (!beginUrl(http, url)) {
        Serial.printf("[api] GET %s begin() failed\n", url.c_str());
        return -2;
    }
    addAuthHeaders(http);
    int code = http.GET();
    if (code == 200) {
        DeserializationError err = deserializeJson(doc, http.getStream());
        if (err) {
            Serial.printf("[api] GET %s json err: %s\n", url.c_str(), err.c_str());
            code = -3;
        }
    } else {
        // A negative `code` here is one of HTTPClient's error constants
        // (e.g. -1 = connection refused, -11 = read timeout). A positive
        // non-2xx is what the server actually returned.
        String body = http.getString();
        Serial.printf("[api] GET %s -> HTTP %d body=%s\n",
                      url.c_str(), code, body.substring(0, 120).c_str());
    }
    http.end();
    return code;
}

}  // namespace

namespace Api {

const String& hardwareId() {
    static String id;
    if (!id.length()) {
        char buf[20];
        uint64_t m = ESP.getEfuseMac();   // byte 0 of the MAC is the low byte
        snprintf(buf, sizeof(buf), "lixie-%02x%02x%02x%02x%02x%02x",
                 (uint8_t)m, (uint8_t)(m >> 8), (uint8_t)(m >> 16),
                 (uint8_t)(m >> 24), (uint8_t)(m >> 32), (uint8_t)(m >> 40));
        id = buf;
    }
    return id;
}

const String& macAddress() {
    static String mac;
    if (!mac.length()) {
        const String& id = hardwareId();   // "lixie-" + 12 hex digits
        for (int i = 0; i < 6; i++) {
            if (i) mac += ':';
            mac += id.substring(6 + 2 * i, 8 + 2 * i);
        }
        mac.toUpperCase();
    }
    return mac;
}

String ssid() {
    String s = WiFi.SSID();
    for (unsigned i = 0; i < s.length(); i++) {
        if ((uint8_t)s[i] < 0x20 || s[i] == 0x7F) s.setCharAt(i, '?');
    }
    return s;
}

AuthState authState() { return hasToken() ? AUTH_OK : sAuth; }

String token() {
    std::lock_guard<std::mutex> lock(sTokenMx);
    if (!sTokenLoaded) {
        Preferences p;
        p.begin("auth", true);
        sToken = p.getString("token", "");
        p.end();
        sTokenLoaded = true;
    }
    return sToken;
}

bool hasToken() { return token().length() > 0; }

void clearToken() {
    Serial.println("[auth] token rejected by server, signing up again");
    saveToken("");
    sAuth = AUTH_UNKNOWN;
}

void enroll() {
    if (hasToken() || WiFi.status() != WL_CONNECTED) return;
    HTTPClient http;
    http.setTimeout(5000);
    if (!beginUrl(http, WifiMgr::apiBase() + "/devices/enroll")) return;
    http.addHeader("X-Device-Id",  hardwareId());
    http.addHeader("X-Device-Key", DEVICE_KEY);
    http.addHeader("X-Device-Mac", macAddress());
    http.addHeader("X-Device-Fw",  FW_VERSION);
    http.addHeader("X-Device-Ssid", ssid());
    int code = http.POST("");
    if (code == 200) {
        JsonDocument doc;
        if (!deserializeJson(doc, http.getString()) && doc["token"].is<const char*>()) {
            saveToken(doc["token"].as<String>());
            Serial.println("[auth] accepted, token stored");
        }
    } else if (code == 202) {
        sAuth = AUTH_PENDING;
    } else if (code == 403 || code == 409) {
        // 403 = wrong DEVICE_KEY, 409 = already enrolled but we lost the
        // token (revoke the device in the dashboard to pair it again).
        sAuth = AUTH_REJECTED;
    }
    http.end();
    Serial.printf("[auth] enroll %s -> %d\n", hardwareId().c_str(), code);
}

int fetchClients(Entity* out, int max) {
    JsonDocument doc;
    int code = httpGetJson(WifiMgr::apiBase() + "/clients", doc);
    if (code != 200) return -1;

    int n = 0;
    for (JsonObject obj : doc.as<JsonArray>()) {
        if (n >= max) break;
        if (!obj["active"].as<bool>()) continue;
        out[n].id    = obj["id"].as<int>();
        out[n].name  = utf8ToAscii(obj["name"].as<const char*>());
        out[n].color = obj["color"].as<const char*>();
        out[n].extra = "";
        n++;
    }
    return n;
}

int fetchProjects(int clientId, Entity* out, int max) {
    JsonDocument doc;
    String url = WifiMgr::apiBase() + "/projects?client_id=" + String(clientId);
    int code = httpGetJson(url, doc);
    if (code != 200) return -1;

    int n = 0;
    for (JsonObject obj : doc.as<JsonArray>()) {
        if (n >= max) break;
        out[n].id    = obj["id"].as<int>();
        out[n].name  = utf8ToAscii(obj["name"].as<const char*>());
        out[n].color = obj["color"].as<const char*>();
        out[n].extra = utf8ToAscii(obj["client_name"].as<const char*>());
        out[n].style = obj["led_style"] | "";
        n++;
    }
    return n;
}

int fetchApps(Entity* out, int max) {
    JsonDocument doc;
    int code = httpGetJson(WifiMgr::apiBase() + "/apps", doc);
    if (code != 200) return -1;

    int n = 0;
    for (JsonObject obj : doc.as<JsonArray>()) {
        if (n >= max) break;
        out[n].id    = obj["id"].as<int>();
        out[n].name  = utf8ToAscii(obj["name"].as<const char*>());
        out[n].color = obj["color"].as<const char*>();
        // Stash the app's category in `extra` so the UI can group apps by
        // category on the on-device picker. (App icons are emoji and the
        // Nextion ASCII fonts can't render them, so we drop those.)
        const char* cat = obj["category"].as<const char*>();
        out[n].extra = cat ? utf8ToAscii(cat) : String("Other");
        n++;
    }
    return n;
}

int postTimelog(int clientId, int projectId, int appId,
                const String& start_ts, uint32_t duration_seconds) {
    if (WiFi.status() != WL_CONNECTED) return -1;

    HTTPClient http;
    http.setTimeout(5000);
    if (!beginUrl(http, WifiMgr::apiBase() + "/timelogs")) return -2;
    http.addHeader("Content-Type", "application/json");
    addAuthHeaders(http);

    JsonDocument req;
    req["client_id"]        = clientId;
    req["project_id"]       = projectId;
    if (appId >= 0) req["app_id"] = appId;
    req["start_timestamp"]  = start_ts;
    req["duration_seconds"] = duration_seconds;
    req["status"]           = "completed";

    String body;
    serializeJson(req, body);

    int code = http.POST(body);
    http.end();
    Serial.printf("[api] POST /timelogs -> %d\n", code);
    return code;
}

bool queueTimelog(int clientId, int projectId, int appId,
                  const String& start_ts, uint32_t duration_seconds) {
    std::lock_guard<std::mutex> lock(sQueueMx);
    JsonDocument doc;
    loadQueue(doc);
    JsonArray arr = doc.as<JsonArray>();
    if (arr.size() >= OFFLINE_QUEUE_MAX) return false;
    JsonObject o = arr.add<JsonObject>();
    o["c"] = clientId;
    o["p"] = projectId;
    o["a"] = appId;
    o["s"] = start_ts;
    o["d"] = duration_seconds;
    saveQueue(doc);
    Serial.printf("[queue] stored offline, %d pending\n", sQueued);
    return true;
}

int queuedCount() {
    std::lock_guard<std::mutex> lock(sQueueMx);
    if (sQueued < 0) {
        JsonDocument doc;
        loadQueue(doc);
    }
    return sQueued;
}

void flushQueue() {
    if (queuedCount() == 0 || WiFi.status() != WL_CONNECTED) return;
    // One entry at a time, without holding the lock during the HTTP call, so
    // a session saved meanwhile (queueTimelog appends) never waits on us.
    // Only this function removes entries, so entry 0 stays the one we sent.
    for (;;) {
        int c, p, a; String s; uint32_t d;
        {
            std::lock_guard<std::mutex> lock(sQueueMx);
            JsonDocument doc;
            loadQueue(doc);
            JsonArray arr = doc.as<JsonArray>();
            if (arr.size() == 0) break;
            JsonObject o = arr[0];
            c = o["c"] | 0; p = o["p"] | 0; a = o["a"] | -1;
            s = o["s"].as<String>(); d = o["d"] | 0;
        }
        int code = postTimelog(c, p, a, s, d);
        if (isRetryable(code)) break;          // still offline — try again later
        if (code >= 400) {
            // e.g. the project was deleted meanwhile — the server will never
            // take this entry, so drop it instead of blocking the queue.
            Serial.printf("[queue] server rejected entry (%d), dropping\n", code);
        }
        std::lock_guard<std::mutex> lock(sQueueMx);
        JsonDocument doc;
        loadQueue(doc);
        doc.as<JsonArray>().remove(0);
        saveQueue(doc);
    }
    Serial.printf("[queue] flush done, %d pending\n", sQueued);
}

}  // namespace Api
