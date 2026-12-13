// corral quota display: draws the rows served by relay.py on a 320x820 panel.
//
// Data arrives either over Wi-Fi (polling the relay's /display.json) or as a
// single JSON line on the USB serial port (same schema; handy for testing and
// for running the screen tethered to a host). The relay does all the quota
// logic; this firmware only lays out text, bars and colours.
#include <Adafruit_GFX.h>
#include <Arduino.h>
#include <ArduinoJson.h>
#include <ArduinoOTA.h>
#include <Fonts/FreeSans9pt7b.h>
#include <Fonts/FreeSansBold12pt7b.h>
#include <Fonts/FreeSansBold18pt7b.h>
#include <Fonts/FreeSansBold24pt7b.h>
#include <Fonts/FreeSansBold9pt7b.h>
#include <HTTPClient.h>
#include <WebServer.h>
#include <WiFi.h>

#include "imu.h"
#include "panel.h"

#if __has_include("secrets.h")
#include "secrets.h"
#else
#include "secrets.example.h"
#define NO_SECRETS 1
#endif

namespace {

constexpr uint32_t FETCH_EVERY_MS = 15 * 1000;
constexpr uint32_t REDRAW_EVERY_MS = 30 * 1000;
constexpr uint32_t STALE_AFTER_MS = 10 * 60 * 1000;
// Self-healing: the ESP32's own auto-reconnect can stay stuck after a router
// hiccup, so rejoin by hand and, as a last resort, reboot.
constexpr uint32_t WIFI_RETRY_MS = 30 * 1000;
constexpr uint32_t REBOOT_WITHOUT_DATA_MS = 15 * 60 * 1000;
constexpr uint16_t HTTP_TIMEOUT_MS = 6000;
constexpr int MAX_ROWS = 12;
constexpr uint32_t IMU_EVERY_MS = 250;
constexpr uint32_t ROTATE_AFTER_MS = 1500;

// Accelerometer axes, as measured on this board: reading per g along the panel's
// top edge (native portrait top) and along its right edge. Axis 0..2 = x, y, z.
constexpr int TOP_AXIS = 1;
constexpr float TOP_SIGN = 1.0f;  // +y points to the top edge (right-handed with +z into the screen)
constexpr int RIGHT_AXIS = 0;
constexpr float RIGHT_SIGN = -1.0f;  // measured: +x points to the panel's left edge

uint16_t rgb(uint8_t r, uint8_t g, uint8_t b) {
  return ((r & 0xF8) << 8) | ((g & 0xFC) << 3) | (b >> 3);
}

const uint16_t C_BG = rgb(0, 0, 0);
const uint16_t C_TEXT = rgb(235, 235, 235);
const uint16_t C_DIM = rgb(140, 140, 140);
const uint16_t C_LINE = rgb(45, 45, 45);
const uint16_t C_TRACK = rgb(38, 38, 38);
const uint16_t C_BOX = rgb(17, 17, 17);
const uint16_t C_GREEN = rgb(46, 204, 113);
const uint16_t C_AMBER = rgb(243, 156, 18);
const uint16_t C_RED = rgb(231, 76, 60);
const uint16_t C_BLUE = rgb(93, 173, 226);

uint16_t colorOf(const char *name) {
  if (!name) return C_DIM;
  if (!strcmp(name, "green")) return C_GREEN;
  if (!strcmp(name, "amber")) return C_AMBER;
  if (!strcmp(name, "red")) return C_RED;
  if (!strcmp(name, "blue")) return C_BLUE;
  if (!strcmp(name, "white")) return C_TEXT;
  return C_DIM;
}

struct Row {
  bool balance = false;  // kind "b": metered balance; otherwise a quota window
  String name, win, big, reset, pace, flag;
  int pct = -1, p5 = -1;
  uint16_t color = C_DIM, pc = C_DIM;
};

struct Screen {
  String title = "AI quota";
  String updated;
  String error;
  bool ok = false;
  int rotation = -1;  // -1 = follow the accelerometer
  int brightness = 200;
  Row rows[MAX_ROWS];
  int count = 0;
} screen;

GFXcanvas16 *canvas = nullptr;
bool haveData = false;
uint32_t lastDataMs = 0, lastFetchMs = 0, lastDrawMs = 0;
String lastProblem = "starting";
String dataSource;
String serialLine;
int preferredUrl = 0;
WebServer web(80);
bool haveImu = false;
float acc[3] = {0, 0, 0};
int autoRotation = 0, candidate = 0;
uint32_t candidateSince = 0, lastImuMs = 0;

int rotationNow() { return screen.rotation >= 0 ? screen.rotation : autoRotation; }

// Which edge points up, from the smoothed gravity reading (it reads +1 g upwards).
// Lying flat or ambiguous keeps the current orientation.
int orientationFrom(const float a[3], int current) {
  float top = TOP_SIGN * a[TOP_AXIS], right = RIGHT_SIGN * a[RIGHT_AXIS];
  float at = fabsf(top), ar = fabsf(right);
  if (max(at, ar) < 0.5f || fabsf(at - ar) < 0.2f) return current;
  if (at > ar) return top > 0 ? 0 : 2;
  return right > 0 ? 1 : 3;  // right edge up: content rotated so that edge is its top
}

String ascii(const char *text) {
  // Adafruit GFX fonts cover printable ASCII only.
  String out;
  if (!text) return out;
  for (const unsigned char *p = (const unsigned char *)text; *p; ++p) {
    if (*p >= 0x20 && *p < 0x7F) {
      out += (char)*p;
    } else if (*p == 0xC2 && p[1] == 0xB7) {  // middle dot
      out += '-';
      ++p;
    }
  }
  return out;
}

bool parse(const char *json, size_t len, const String &source) {
  JsonDocument doc;
  if (deserializeJson(doc, json, len)) {
    lastProblem = "bad JSON from " + source;
    return false;
  }
  if ((doc["v"] | 0) != 2) {
    lastProblem = "unknown schema from " + source;
    return false;
  }
  screen.title = ascii(doc["title"] | "AI quota");
  screen.updated = ascii(doc["updated"] | "");
  screen.error = ascii(doc["error"] | "");
  screen.ok = doc["ok"] | false;
  screen.rotation = constrain(doc["rotation"] | -1, -1, 3);
  screen.brightness = constrain(doc["brightness"] | 200, 0, 255);
  JsonArray rows = doc["rows"].as<JsonArray>();
  screen.count = 0;
  for (JsonObject r : rows) {
    if (screen.count >= MAX_ROWS) break;
    Row &row = screen.rows[screen.count++];
    row.balance = !strcmp(r["kind"] | "w", "b");
    row.name = ascii(r["name"] | "?");
    row.win = ascii(r["win"] | "");
    row.big = ascii(r["big"] | "");
    row.reset = ascii(r["reset"] | "");
    row.pace = ascii(r["pace"] | "");
    row.flag = ascii(r["flag"] | "");
    row.pct = r["pct"] | -1;
    row.p5 = r["p5"] | -1;
    row.color = colorOf(r["color"] | "grey");
    row.pc = colorOf(r["pc"] | "grey");
  }
  haveData = true;
  lastDataMs = millis();
  dataSource = source;
  lastProblem = screen.ok ? "" : ("relay: " + screen.error);
  return true;
}

int textWidth(const String &s, const GFXfont *font) {
  int16_t x, y;
  uint16_t w, h;
  canvas->setFont(font);
  canvas->getTextBounds(s, 0, 0, &x, &y, &w, &h);
  return w + x;
}

void text(const String &s, int x, int baseline, const GFXfont *font, uint16_t color) {
  canvas->setFont(font);
  canvas->setTextColor(color);
  canvas->setCursor(x, baseline);
  canvas->print(s);
}

void textRight(const String &s, int right, int baseline, const GFXfont *font, uint16_t color) {
  text(s, right - textWidth(s, font), baseline, font, color);
}

String fit(String s, int maxWidth, const GFXfont *font) {
  if (textWidth(s, font) <= maxWidth) return s;
  while (s.length() > 1 && textWidth(s + "..", font) > maxWidth) s.remove(s.length() - 1);
  return s + "..";
}

void bar(int x, int y, int w, int h, int pct, uint16_t color) {
  canvas->fillRect(x, y, w, h, C_TRACK);
  int fill = (w * constrain(pct, 0, 100)) / 100;
  if (fill > 0) canvas->fillRect(x, y, fill, h, color);
}

void box(int x, int y, int w, int h, uint16_t stripe) {
  canvas->fillRoundRect(x, y, w, h, 6, C_BOX);
  canvas->drawRoundRect(x, y, w, h, 6, C_LINE);
  canvas->fillRoundRect(x, y, w, 6, 3, stripe);
  canvas->fillRect(x, y + 4, w, 2, C_BOX);
}

void drawWindow(const Row &r, int x, int y, int w, int h, bool stale) {
  const uint16_t main = stale ? C_DIM : r.color, pace = stale ? C_DIM : r.pc, blue = stale ? C_DIM : C_BLUE;
  const int left = x + 9, right = x + w - 9, inner = w - 18;
  box(x, y, w, h, main);
  if (h < 150) {  // landscape grids: name / big + reset / bar / pace
    const GFXfont *nf = textWidth(r.name, &FreeSansBold12pt7b) <= inner - 50 ? &FreeSansBold12pt7b : &FreeSansBold9pt7b;
    text(fit(r.name, inner - 50, nf), left, y + 26, nf, C_TEXT);
    if (r.flag.length()) textRight(r.flag, right, y + 25, &FreeSans9pt7b, C_AMBER);
    text(r.big, left, y + 63, &FreeSansBold18pt7b, main);
    if (r.pct >= 0) text("%", left + textWidth(r.big, &FreeSansBold18pt7b) + 2, y + 63, &FreeSans9pt7b, main);
    textRight("resets in", right, y + 44, &FreeSans9pt7b, C_DIM);
    textRight(r.reset, right, y + 64, &FreeSansBold9pt7b, C_TEXT);
    bar(left, y + 72, inner, 8, r.pct, main);
    if (r.p5 >= 0) bar(left, y + 83, inner, 3, r.p5, blue);
    String five = r.p5 >= 0 ? "5h " + String(r.p5) + "%" : "";
    int fw = five.length() ? textWidth(five, &FreeSans9pt7b) + 8 : 0;
    if (r.pace.length()) text(fit(r.pace, inner - fw, &FreeSans9pt7b), left, y + h - 10, &FreeSans9pt7b, pace);
    if (fw) textRight(five, right, y + h - 10, &FreeSans9pt7b, blue);
    return;
  }
  // name, then window + flag
  const GFXfont *nameFont = textWidth(r.name, &FreeSansBold12pt7b) <= inner ? &FreeSansBold12pt7b : &FreeSansBold9pt7b;
  text(fit(r.name, inner, nameFont), left, y + 30, nameFont, C_TEXT);
  text(r.win, left, y + 50, &FreeSans9pt7b, C_DIM);
  if (r.flag.length()) textRight(fit(r.flag, inner - textWidth(r.win, &FreeSans9pt7b) - 8, &FreeSans9pt7b),
                                 right, y + 50, &FreeSans9pt7b, C_AMBER);
  // big % used
  text(r.big, left, y + 98, &FreeSansBold24pt7b, main);
  if (r.pct >= 0) text("%", left + textWidth(r.big, &FreeSansBold24pt7b) + 3, y + 98, &FreeSansBold12pt7b, main);
  bar(left, y + 108, inner, 10, r.pct, main);
  // 5h window: thin blue bar with its label and value
  if (r.p5 >= 0) {
    String v = String(r.p5) + "%";
    int vw = textWidth(v, &FreeSans9pt7b), lw = textWidth("5h", &FreeSans9pt7b);
    text("5h", left, y + 135, &FreeSans9pt7b, blue);
    bar(left + lw + 6, y + 126, inner - lw - vw - 12, 5, r.p5, blue);
    textRight(v, right, y + 135, &FreeSans9pt7b, blue);
  }
  int base = y + h - 58;
  text("resets in", left, base, &FreeSans9pt7b, C_DIM);
  text(r.reset, left, base + 24, &FreeSansBold12pt7b, C_TEXT);
  if (r.pace.length()) text(fit(r.pace, inner, &FreeSans9pt7b), left, base + 46, &FreeSans9pt7b, pace);
}

void drawBalance(const Row &r, int x, int y, int w, int h, bool stale) {
  const uint16_t main = stale ? C_DIM : r.color;
  const int left = x + 9, right = x + w - 9, inner = w - 18;
  box(x, y, w, h, main);
  text(fit(r.name, inner, &FreeSansBold9pt7b), left, y + 24, &FreeSansBold9pt7b, C_TEXT);
  if (r.flag.length()) textRight(r.flag, right, y + 24, &FreeSans9pt7b, C_AMBER);
  if (h >= 100) {
    text(r.big, left, y + 72, &FreeSansBold24pt7b, main);
    if (r.pace.length()) text(r.pace, left, y + h - 10, &FreeSans9pt7b, stale ? C_DIM : r.pc);
    return;
  }
  text(r.big, left, y + h - 12, &FreeSansBold18pt7b, main);
  if (r.pace.length() && textWidth(r.big, &FreeSansBold18pt7b) + textWidth(r.pace, &FreeSans9pt7b) + 8 < inner)
    textRight(r.pace, right, y + h - 12, &FreeSans9pt7b, stale ? C_DIM : r.pc);
}

String ago(uint32_t ms) {
  uint32_t minutes = ms / 60000;
  if (minutes < 1) return "just now";
  if (minutes < 60) return String(minutes) + " min ago";
  return String(minutes / 60) + "h " + String(minutes % 60) + "m ago";
}

void draw() {
  canvas->setRotation(rotationNow());
  canvas->fillScreen(C_BG);
  const int W = canvas->width(), H = canvas->height();
  const int headerH = 40, footerH = 26;

  text(screen.title, 10, 28, &FreeSansBold12pt7b, C_TEXT);
  if (screen.updated.length()) textRight(screen.updated, W - 10, 27, &FreeSans9pt7b, C_DIM);
  canvas->drawFastHLine(0, headerH, W, C_LINE);

  uint32_t age = millis() - lastDataMs;
  bool stale = !haveData || age > STALE_AFTER_MS || !screen.ok;

  if (!haveData || screen.count == 0) {
    String msg = !haveData ? (WiFi.status() == WL_CONNECTED ? "waiting for relay" : "connecting to Wi-Fi") : "no pools";
#ifdef NO_SECRETS
    if (!haveData) msg = "no secrets.h - USB only";
#endif
    textRight(msg, W / 2 + textWidth(msg, &FreeSans9pt7b) / 2, H / 2, &FreeSans9pt7b, C_DIM);
  } else {
    const bool wide = W >= 600;
    const int cols = wide ? 4 : 2, gap = 6;
    int nw = 0, nb = 0;
    for (int i = 0; i < screen.count; ++i) (screen.rows[i].balance && !wide ? nb : nw)++;
    const int wRows = (nw + cols - 1) / cols, bRows = (nb + cols - 1) / cols;
    const int bh = 64, top = headerH + gap, bottom = H - footerH - gap;
    const int cw = (W - gap * (cols + 1)) / cols;
    int area = bottom - top - bRows * (bh + gap) - (wRows > 0 ? (wRows - 1) * gap : 0);
    const int wh = wRows ? area / wRows : 0;
    int wi = 0, bi = 0;
    for (int i = 0; i < screen.count; ++i) {
      const Row &r = screen.rows[i];
      if (r.balance && !wide) {
        int x = gap + (bi % cols) * (cw + gap);
        int y = top + wRows * (wh + gap) + (bi / cols) * (bh + gap);
        drawBalance(r, x, y, cw, bh, stale);
        ++bi;
      } else {
        int x = gap + (wi % cols) * (cw + gap), y = top + (wi / cols) * (wh + gap);
        if (r.balance) drawBalance(r, x, y, cw, wh, stale);
        else drawWindow(r, x, y, cw, wh, stale);
        ++wi;
      }
    }
  }

  canvas->drawFastHLine(0, H - footerH, W, C_LINE);
  String status;
  uint16_t statusColor = C_DIM;
  if (haveData) status = "updated " + ago(age) + " via " + dataSource;
  if (lastProblem.length()) {
    status = haveData ? lastProblem + " (" + ago(age) + ")" : lastProblem;
    statusColor = stale ? C_RED : C_AMBER;
  }
  text(fit(status, W - 20, &FreeSans9pt7b), 10, H - 8, &FreeSans9pt7b, statusColor);

  panelBacklight(screen.brightness);
  panelPush(canvas->getBuffer());
  lastDrawMs = millis();
}

void fetch() {
  lastFetchMs = millis();
#ifdef NO_SECRETS
  return;
#endif
  if (WiFi.status() != WL_CONNECTED) {
    lastProblem = "Wi-Fi not connected";
    return;
  }
  String urls = RELAY_URLS;
  urls.trim();
  int n = 0;
  String list[6];
  while (urls.length() && n < 6) {
    int sp = urls.indexOf(' ');
    list[n++] = sp < 0 ? urls : urls.substring(0, sp);
    urls = sp < 0 ? "" : urls.substring(sp + 1);
    urls.trim();
  }
  for (int k = 0; k < n; ++k) {
    int i = (preferredUrl + k) % n;
    HTTPClient http;
    http.setTimeout(HTTP_TIMEOUT_MS);
    http.setConnectTimeout(HTTP_TIMEOUT_MS);
    if (!http.begin(list[i])) continue;
    if (strlen(DISPLAY_TOKEN)) http.addHeader("Authorization", String("Bearer ") + DISPLAY_TOKEN);
    int code = http.GET();
    if (code == 200) {
      String body = http.getString();
      http.end();
      if (parse(body.c_str(), body.length(), "relay")) {
        preferredUrl = i;
        return;
      }
    } else {
      lastProblem = code < 0 ? "relay unreachable" : "relay HTTP " + String(code);
      http.end();
    }
  }
}

void pollSerial() {
  while (Serial.available()) {
    char c = (char)Serial.read();
    if (c == '\n' || c == '\r') {
      if (serialLine == "#dump") {
        // Raw RGB565 frame (physical orientation) for host-side screenshots.
        Serial.printf("DUMP %d %d\n", PANEL_WIDTH, PANEL_HEIGHT);
        Serial.write((const uint8_t *)canvas->getBuffer(), PANEL_WIDTH * PANEL_HEIGHT * 2);
        Serial.flush();
      } else if (serialLine.length() && serialLine[0] == '{') {
        if (parse(serialLine.c_str(), serialLine.length(), "usb")) {
          Serial.println("ok");
          draw();
        } else {
          Serial.println("error: " + lastProblem);
        }
      }
      serialLine = "";
    } else if (serialLine.length() < 16384) {
      serialLine += c;
    }
  }
}

void pollImu() {
  if (!haveImu || millis() - lastImuMs < IMU_EVERY_MS) return;
  lastImuMs = millis();
  float x, y, z;
  if (!imuRead(x, y, z)) return;
  const float k = 0.3f;  // smoothing
  acc[0] += k * (x - acc[0]);
  acc[1] += k * (y - acc[1]);
  acc[2] += k * (z - acc[2]);
  int next = orientationFrom(acc, autoRotation);
  if (next != candidate) {
    candidate = next;
    candidateSince = millis();
  } else if (next != autoRotation && millis() - candidateSince >= ROTATE_AFTER_MS) {
    autoRotation = next;
    if (screen.rotation < 0) draw();
  }
}

bool webAuthorized() {
  if (!strlen(DISPLAY_TOKEN)) return true;
  if (web.header("Authorization") == String("Bearer ") + DISPLAY_TOKEN) return true;
  web.send(401, "application/json", "{\"error\":\"unauthorized\"}");
  return false;
}

void startWeb() {
  static const char *headers[] = {"Authorization"};
  web.collectHeaders(headers, 1);
  web.on("/imu", [] {
    if (!webAuthorized()) return;
    char body[200];
    snprintf(body, sizeof body,
             "{\"imu\":%s,\"x\":%.3f,\"y\":%.3f,\"z\":%.3f,\"auto\":%d,\"candidate\":%d,\"rotation\":%d}",
             haveImu ? "true" : "false", acc[0], acc[1], acc[2], autoRotation, candidate, rotationNow());
    web.send(200, "application/json", body);
  });
  web.on("/frame", [] {
    if (!webAuthorized()) return;
    // Raw RGB565 little-endian frame, 320x820, panel orientation.
    const size_t n = PANEL_WIDTH * PANEL_HEIGHT * 2;
    web.setContentLength(n);
    web.send(200, "application/octet-stream", "");
    const uint8_t *buf = (const uint8_t *)canvas->getBuffer();
    for (size_t off = 0; off < n; off += 4096) web.client().write(buf + off, min((size_t)4096, n - off));
  });
  web.begin();
}

}  // namespace

void setup() {
  Serial.begin(115200);
  Serial.setRxBufferSize(16384);
  if (!panelBegin()) Serial.println("panel init failed");
  canvas = new GFXcanvas16(PANEL_WIDTH, PANEL_HEIGHT);
  if (!canvas || !canvas->getBuffer()) {
    Serial.println("no memory for frame buffer");
    return;
  }
  haveImu = imuBegin();
  Serial.println(haveImu ? "imu ok" : "imu missing");
  draw();

#ifndef NO_SECRETS
  WiFi.mode(WIFI_STA);
  WiFi.setHostname(DEVICE_HOSTNAME);
  WiFi.setAutoReconnect(true);
  WiFi.setSleep(false);  // modem sleep makes the link drop more often
  WiFi.onEvent([](arduino_event_id_t event, arduino_event_info_t info) {
    if (event == ARDUINO_EVENT_WIFI_STA_DISCONNECTED)
      Serial.printf("wifi lost, reason %d\n", info.wifi_sta_disconnected.reason);
  });
  WiFi.begin(WIFI_SSID, WIFI_PASS);
  if (strlen(OTA_PASSWORD)) {
    ArduinoOTA.setHostname(DEVICE_HOSTNAME);
    ArduinoOTA.setPassword(OTA_PASSWORD);
    ArduinoOTA.onStart([] {
      lastProblem = "updating firmware...";
      draw();
    });
  }
#endif
  lastFetchMs = millis() - FETCH_EVERY_MS + 3000;  // first fetch shortly after boot
}

void loop() {
  static bool otaStarted = false;
  static wl_status_t lastWifi = WL_IDLE_STATUS;
  wl_status_t wifi = WiFi.status();
  if (wifi != lastWifi) {
    lastWifi = wifi;
    if (wifi == WL_CONNECTED) {
      Serial.printf("wifi connected, ip %s, rssi %d dBm, channel %d\n",
                    WiFi.localIP().toString().c_str(), WiFi.RSSI(), WiFi.channel());
      if (!otaStarted && strlen(OTA_PASSWORD)) {
        ArduinoOTA.begin();
        otaStarted = true;
      }
      lastFetchMs = millis() - FETCH_EVERY_MS;  // fetch now
      static bool webStarted = false;
      if (!webStarted) {
        startWeb();
        webStarted = true;
      }
    }
  }
#ifndef NO_SECRETS
  static uint32_t lastRejoinMs = 0;
  if (wifi != WL_CONNECTED && millis() - lastRejoinMs >= WIFI_RETRY_MS) {
    lastRejoinMs = millis();
    Serial.println("wifi down, rejoining");
    WiFi.disconnect();
    WiFi.begin(WIFI_SSID, WIFI_PASS);
  }
  if (millis() - lastDataMs >= REBOOT_WITHOUT_DATA_MS) {
    Serial.println("no data for 15 min, rebooting");
    delay(100);
    ESP.restart();
  }
#endif
  if (otaStarted) ArduinoOTA.handle();
  web.handleClient();
  pollSerial();
  pollImu();
  if (millis() - lastFetchMs >= FETCH_EVERY_MS) {
    fetch();
    draw();
  } else if (millis() - lastDrawMs >= REDRAW_EVERY_MS) {
    draw();
  }
  delay(20);
}
