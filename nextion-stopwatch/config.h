// This file is the single place where you configure:
//   - which ESP32 pins are connected to the Nextion display and LED strip
//   - WiFi SSID and password
//   - server address (API)
//   - colors, font sizes, NTP servers, etc.
// Anyone wiring up the hardware must edit WIFI_SSID, WIFI_PASSWORD,
// WS_HOST / WS_PORT (or set them on the Wi-Fi setup page) and DEVICE_KEY.
// ============================================================================

#ifndef CONFIG_H
#define CONFIG_H

// Hardware pins

#define NEXTION_TX_PIN   17         //display
#define NEXTION_RX_PIN   18         //display
#define NEXTION_UART_NUM 1
#define NEXTION_BAUD     115200   // target speed after bootstrap
#define NEXTION_DEFAULT_BAUD 9600 // Nextion factory default

// Display geometry (NX4024T032 = 400 x 240 px, landscape)
#define DISP_W  400
#define DISP_H  240

// 6 digit matrices (10 LEDs each) + 2 colon LEDs = 62 LEDs total.
// Wired as a single chain on GPIO5.
#define LED_PIN          5
#define LED_NUM          75
#define LED_BRIGHTNESS   250          // 0..255 — keep modest for current draw
#define LED_COLON_LEFT   27
#define LED_COLON_RIGHT  32

// WiFi / API
// These are the *factory defaults* — they're tried only when no credentials
// have been saved via the on-device web setup page yet. After the first
// successful provisioning the saved (NVS) credentials take precedence.

#define WIFI_SSID     ""
#define WIFI_PASSWORD ""

// Soft-AP that comes up when the ESP32 can't connect to any known network.
// Connect a phone to it, then browse to http://192.168.4.1 to configure.
#define AP_SSID                 "LixieStopWatch-Setup"
#define AP_PASSWORD             ""           // empty = open AP
#define WIFI_CONNECT_TIMEOUT_MS 15000UL      // give up on station mode after this

// Dashboard server — factory defaults only. The captive setup page can
// override host and port (saved in NVS); see WifiMgr::serverHost().
// REST lives at https://<host>:<port>/api/v1, the WebSocket at WS_PATH.
#define WS_HOST       "https://changeme"
#define WS_PORT       5000
#define WS_PATH       "/api/v1/ws"

// HTTPS: the server's private CA certificate. Copy the block from the
// dashboard (Settings → HTTPS) over this line. With it set, every connection
// is HTTPS/WSS and the device only talks to a server holding a certificate
// from that CA, for the host name / IP used above or on the setup page.
// Left empty, the device uses plain HTTP (only for a server without HTTPS).
#define SERVER_CA_PEM ""
#define SERVER_TLS    (sizeof(SERVER_CA_PEM) > 1)

// Device key — copy it from the dashboard (Settings → Device key). A new
// device signs up with it and then waits until you accept it on the Devices
// page; after that it uses its own token (kept in NVS across updates), so
// changing the key later only affects devices that still have to sign up.
// The hardware ID is no longer set here: it is "lixie-" + the chip's MAC.
#define DEVICE_KEY    "changeme"

// Shown on the dashboard's Devices page. Bump it for every build you push
// over the air so you can see which devices already run the new image.
#define FW_VERSION    "3.0.0"

// Sessions that could not reach the server are kept in NVS and retried
// once a minute while idle. NVS strings max out at ~4 KB, which fits
// about this many entries.
#define OFFLINE_QUEUE_MAX 16

// ============================================================================
// Idle-screen content sources (weather + news headlines)
// ============================================================================
// Weather location is derived from the device's public IP via ip-api.com,
// then current conditions are pulled from Open-Meteo. No API key required.
// RSS feed for the rotating headline at the bottom of the idle screen.
//   Swap freely. https URLs are supported (TLS via setInsecure()).
#define NEWS_RSS_URL "https://www.theverge.com/rss/tech/index.xml"
#define WEATHER_REFRESH_MS  (60UL * 60UL * 1000UL)   // 1 hour
#define NEWS_REFRESH_MS     (15UL * 60UL * 1000UL)
#define NEWS_ROTATE_MS      8000UL

// Used when ip-api.com geolocation fails (corporate networks, VPNs, rate
// limits). Defaults to Bratislava so we still show a sane weather strip.
#define WEATHER_FALLBACK_CITY "Bratislava"
#define WEATHER_FALLBACK_LAT  48.1486f
#define WEATHER_FALLBACK_LON  17.1077f

// ============================================================================
// NTP
// ============================================================================
#define NTP_SERVER_1  "pool.ntp.org"
#define NTP_SERVER_2  "time.google.com"
// Europe/Bratislava — CET (UTC+1 winter) / CEST (UTC+2 summer DST).
// Note: in POSIX TZ syntax the sign is inverted; "CET-1" means "CET is one
// hour AHEAD of UTC" (i.e. UTC+1). DST switches last Sun of Mar / last Sun of Oct.
#define TZ_STRING     "CET-1CEST,M3.5.0,M10.5.0/3"

// UI

#define FONT_SMALL    0   // ~16 px
#define FONT_MEDIUM   1   // ~24 px
#define FONT_LARGE    2   // ~40 px
#define FONT_HUGE     3   // ~64 px digits for the timer

// 16-bit RGB565 colour palette.
#define COL_BLACK     0x0000
#define COL_WHITE     0xFFFF
#define COL_BG        0x10A2  // very dark blue-grey
#define COL_PANEL     0x2104  // panel surface
#define COL_TEXT      0xFFFF
#define COL_MUTED     0xAD75  // grey text
#define COL_ACCENT    0xFB00  // Lixie orange (#FF8000)
#define COL_GREEN     0x07E0
#define COL_RED       0xF800
#define COL_BLUE      0x2D9F
#define COL_GREY      0x6B4D  // #6B6B6B — pause-button neutral

#endif
