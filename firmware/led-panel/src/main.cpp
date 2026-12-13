// TARS's LED panel: a 64x64 HUB75 panel (1/32 scan, E line on pin 8) driven by an Adafruit MatrixPortal S3 plugged
// onto it. It draws nothing of its own: TARS sends whole frames and it shows them. It starts dark, after a power cut
// too. Held Up while it powers up, it shows a test card instead (colour bars, ramps, a white frame round the edge, and
// a dot bottom right, red until it's on Wi-Fi, then green), so the wiring can be checked before any Wi-Fi.
//
// TARS connects on TCP port 8790 and proves it has the key: the panel says "tars-panel 1 <nonce>", TARS answers
// "auth <HMAC-SHA256(key, nonce) in hex>" and gets "ok". Then, a line each:
//   frame        followed by 12288 bytes: 64 rows of 64 pixels, RGB, top left first. "shown", or "failed <why>"
//   clear        all off: "cleared"
//   state        how bright it is now: "state <0-255>", 0 when the buttons turned it off (TARS's preview follows it)
//   keep         what it shows is still wanted: "kept"
//
// It goes dark by itself an hour after TARS last gave it a frame or a keep, so nothing stays lit for good when TARS
// restarts and loses its own timers: TARS darkens pictures and words itself when their time is up, and sends keep
// for what's asked to stay up longer.
//
// Brightness is the board's Up and Down buttons (at the panel's edge), a step a press, held to keep going; the
// lowest step is off. The last lit step is kept across restarts, and a picture from TARS while it's off lights it at
// that step again: off is for now, not for the next picture. The top step is capped so one USB-C supply (5 V, 3 A) powers board
// and panel: full white at full brightness draws more than that.
#include <Arduino.h>
#include <ArduinoOTA.h>
#include <ESP32-HUB75-MatrixPanel-I2S-DMA.h>
#include <ESPmDNS.h>
#include <Preferences.h>
#include <WiFi.h>
#include <mbedtls/md.h>

#include "secrets.h"

static const uint16_t PORT = 8790;
static const int W = 64, H = 64;
static const size_t FRAME = W * H * 3;
static const uint8_t LEVELS[] = {0, 8, 16, 28, 40, 60, 85, 120, 160};  // the last, the cap
static const int NLEVELS = sizeof(LEVELS), START_LEVEL = 4;               // 40: right indoors
static const uint8_t UP = 6, DOWN = 7;                                    // the board's buttons, pressed = low
static const uint32_t REPEAT_MS = 300;
static const uint32_t WATCH_MS = 60UL * 60 * 1000;  // dark by itself this long after TARS last sent a frame or keep

// The MatrixPortal S3's HUB75 pins (Adafruit's pinout).
static const HUB75_I2S_CFG::i2s_pins PINS = {42, 41, 40, 38, 39, 37, 45, 36, 48, 35, 21, 47, 14, 2};

static MatrixPanel_I2S_DMA *panel = nullptr;
static uint8_t frame[FRAME];
static WiFiServer server(PORT);
static WiFiClient tars;
static bool authed = false, shown_any = false;
static String nonce, line;
static Preferences saved;
static int level = START_LEVEL;
static bool lit = false;    // showing a frame from TARS, which the watch darkens when TARS goes quiet
static uint32_t heard = 0;  // when TARS last sent a frame or keep

static String hex(const uint8_t *data, size_t len) {
  static const char *digits = "0123456789abcdef";
  String s;
  s.reserve(len * 2);
  for (size_t i = 0; i < len; i++) {
    s += digits[data[i] >> 4];
    s += digits[data[i] & 15];
  }
  return s;
}

static bool authentic(const String &nonce, const String &answer) {
  uint8_t mac[32];
  mbedtls_md_hmac(mbedtls_md_info_from_type(MBEDTLS_MD_SHA256), (const uint8_t *)TARS_KEY, strlen(TARS_KEY),
                  (const uint8_t *)nonce.c_str(), nonce.length(), mac);
  String expected = hex(mac, sizeof(mac));
  if (answer.length() != expected.length()) return false;
  uint8_t diff = 0;
  for (size_t i = 0; i < expected.length(); i++) diff |= answer[i] ^ expected[i];
  return diff == 0;
}

static void answer(const String &s) { tars.print(s + "\n"); }

static void test_card() {
  static const uint8_t bars[8][3] = {{255, 255, 255}, {255, 255, 0}, {0, 255, 255}, {0, 255, 0},
                                     {255, 0, 255},   {255, 0, 0},   {0, 0, 255},   {0, 0, 0}};
  panel->clearScreen();
  for (int i = 0; i < 8; i++) panel->fillRect(i * 8, 0, 8, 32, panel->color565(bars[i][0], bars[i][1], bars[i][2]));
  for (int x = 0; x < W; x++) {
    uint8_t v = x * 4 + 3;
    panel->drawFastVLine(x, 34, 12, panel->color565(v, v, v));
    panel->drawFastVLine(x, 48, 4, panel->color565(v, 0, 0));
    panel->drawFastVLine(x, 52, 4, panel->color565(0, v, 0));
    panel->drawFastVLine(x, 56, 4, panel->color565(0, 0, v));
  }
  panel->drawRect(0, 0, W, H, panel->color565(255, 255, 255));
  panel->flipDMABuffer();
}

static void wifi_dot() {  // bottom right, on the test card only: red, no Wi-Fi; green, on it
  static uint32_t last = 0;
  if (shown_any || millis() - last < 500) return;
  last = millis();
  bool on = WiFi.status() == WL_CONNECTED;
  static bool was = false;
  if (on != was) Serial.printf("wifi: %s %s\n", on ? "on" : "off", WiFi.localIP().toString().c_str());
  was = on;
  for (int b = 0; b < 2; b++) {  // both buffers, so a flip doesn't lose it
    panel->fillRect(60, 60, 3, 3, on ? panel->color565(0, 255, 0) : panel->color565(255, 0, 0));
    panel->flipDMABuffer();
  }
}

static void show_frame() {
  tars.setTimeout(3000);
  size_t got = tars.readBytes(frame, FRAME);
  if (got != FRAME) {
    answer("failed short frame " + String(got));
    return;
  }
  for (int y = 0; y < H; y++)
    for (int x = 0; x < W; x++) {
      const uint8_t *p = frame + (y * W + x) * 3;
      panel->drawPixelRGB888(x, y, p[0], p[1], p[2]);
    }
  panel->flipDMABuffer();
  shown_any = true;
  lit = true;
  heard = millis();
  if (level == 0) {  // turned off with the buttons: a new picture is asked for to be seen
    level = constrain((int)saved.getUChar("level", START_LEVEL), 1, NLEVELS - 1);
    panel->setBrightness8(LEVELS[level]);
  }
  answer("shown");
}

static void dark() {
  for (int b = 0; b < 2; b++) {
    panel->clearScreen();
    panel->flipDMABuffer();
  }
  shown_any = true;
  lit = false;
}

static void watch() {
  if (lit && millis() - heard > WATCH_MS) {
    dark();
    Serial.println("watch: an hour without TARS, dark");
  }
}

static void handle(const String &cmd) {
  if (!authed) {
    authed = cmd.startsWith("auth ") && authentic(nonce, cmd.substring(5));
    if (authed) {
      answer("ok");
    } else {
      answer("failed auth");
      tars.stop();
    }
    return;
  }
  if (cmd == "frame") {
    show_frame();
  } else if (cmd == "clear") {
    dark();
    answer("cleared");
  } else if (cmd == "keep") {
    heard = millis();
    answer("kept");
  } else if (cmd == "state") {
    answer("state " + String(LEVELS[level]));
  } else {
    answer("failed unknown " + cmd);
  }
}

static void buttons() {
  static uint32_t next = 0;
  bool up = digitalRead(UP) == LOW, down = digitalRead(DOWN) == LOW;
  if (!up && !down) {
    next = 0;
    return;
  }
  if (millis() < next) return;
  next = millis() + (next ? REPEAT_MS : 400);  // the first step at once, then a pause before repeating
  int was = level;
  level = constrain(level + (up ? 1 : -1), 0, NLEVELS - 1);
  if (level == was) return;
  panel->setBrightness8(LEVELS[level]);
  if (level > 0) saved.putUChar("level", level);
}

void setup() {
  Serial.begin(115200);
  HUB75_I2S_CFG cfg(W, H, 1, PINS);
  cfg.clkphase = false;
  cfg.double_buff = true;
  // The library's defaults (10 MHz, at least 60 Hz) land near 70 Hz, a faint flicker seen from across the room on a
  // still picture. 20 MHz and at least 120 Hz land near 130 Hz; what it costs is the darkest shades, which the
  // library's brightness curve already leaves unused.
  cfg.i2sspeed = HUB75_I2S_CFG::HZ_20M;
  cfg.min_refresh_rate = 120;
#ifdef PANEL_DRIVER
  cfg.driver = HUB75_I2S_CFG::PANEL_DRIVER;  // panels whose driver chips need setting up first (FM6126A, ICN2038S)
#endif
  panel = new MatrixPanel_I2S_DMA(cfg);
  if (!panel->begin()) Serial.println("panel: begin failed (memory?)");
  saved.begin("panel");
  level = constrain((int)saved.getUChar("level", START_LEVEL), 1, NLEVELS - 1);
  panel->setBrightness8(LEVELS[level]);
  pinMode(UP, INPUT_PULLUP);
  pinMode(DOWN, INPUT_PULLUP);
  if (digitalRead(UP) == LOW) {  // held at power-up: the test card
    test_card();
    test_card();  // into the other buffer too
    while (digitalRead(UP) == LOW) delay(10);  // let go first: holding it isn't a press for brighter
  } else {
    shown_any = true;  // nothing to show, and no Wi-Fi dot either
    for (int b = 0; b < 2; b++) {
      panel->clearScreen();
      panel->flipDMABuffer();
    }
  }

  WiFi.setHostname(NAME);
  WiFi.setAutoReconnect(true);
  WiFi.setSleep(false);  // with power save on, it dropped off the network: ARP went unanswered
  WiFi.begin(WIFI_SSID, WIFI_PASSWORD);
  MDNS.begin(NAME);
  ArduinoOTA.setHostname(NAME);
  ArduinoOTA.setPassword(OTA_PASSWORD);
  ArduinoOTA.begin();
  server.begin();
}

void loop() {
  ArduinoOTA.handle();
  wifi_dot();
  buttons();
  watch();
  if (tars && !tars.connected()) tars.stop();
  if (!tars) {
    tars = server.accept();
    if (tars) {
      authed = false;
      line = "";
      uint8_t raw[16];
      esp_fill_random(raw, sizeof(raw));
      nonce = hex(raw, sizeof(raw));
      answer("tars-panel 1 " + nonce);
    }
  }
  while (tars && tars.available()) {
    char c = tars.read();
    if (c == '\n') {
      line.trim();
      String cmd = line;
      line = "";
      handle(cmd);
    } else if (line.length() < 200) {
      line += c;
    }
  }
  delay(2);
}
