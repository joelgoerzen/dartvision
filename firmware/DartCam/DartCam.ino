// =====================================================================================
//  DartCam – network camera firmware for DartVision (ESP32-S3 + OV5640 / OV3660 / OV2640)
//
//  Port 80 : /            info page
//            /status      JSON: device, sensor, WLAN, stream statistics
//            /capture     single JPEG
//            /settings    GET current image settings (JSON), POST partial JSON to change them
//                         (incl. the sensor crop: crop, crop_x/y/w/h, crop_scale, crop_edit – OV5640 only)
//            /lock        POST {"lock": true|false}: freeze exposure, gain and white balance
//            /reboot      POST
//  Port 81 : /stream      MJPEG stream (multipart/x-mixed-replace) – read by the DartVision server
//
//  Board settings (Arduino IDE / Sketchforge):
//    Freenove / generic ESP32-S3-CAM : "ESP32S3 Dev Module", PSRAM "OPI PSRAM", Flash 8 MB,
//                            Partition "8M with spiffs (3MB APP/1.5MB SPIFFS)",
//                            USB CDC On Boot "Disabled" when flashing via the "TTL" USB port (CH340),
//                            "Enabled" when using the native USB port of the ESP32-S3
//    XIAO ESP32S3 Sense    : "XIAO_ESP32S3", PSRAM "OPI PSRAM"
// =====================================================================================

#include <WiFi.h>
#include <ESPmDNS.h>
#include <ArduinoOTA.h>
#include <Preferences.h>
#include "esp_camera.h"
#include "esp_http_server.h"
#include "esp_timer.h"
#include <atomic>

#include "config.h"
#include "camera_pins.h"

// ------------------------------------------------------------------------------ settings
struct CamSettings {
  uint32_t magic;
  int framesize;
  int quality;
  int brightness, contrast, saturation, sharpness;
  int ae_level, aec_value, agc_gain;
  int max_fps;
  bool aec, agc, awb, hmirror, vflip;
  bool locked;
  uint8_t lock_regs[11];
};

static const uint32_t SETTINGS_MAGIC = 0xDA7C0002;
static CamSettings cfg;
static Preferences prefs;

// OV5640 registers that hold exposure (0x3500-02), gain (0x350A-0B) and AWB gains (0x3400-05)
static const uint16_t LOCK_REGS[11] = {0x3500, 0x3501, 0x3502, 0x350A, 0x350B,
                                       0x3400, 0x3401, 0x3402, 0x3403, 0x3404, 0x3405};

// Sensor crop (OV5640): only the chosen part of the sensor is read out, scaled and JPEG-compressed, so the
// WLAN carries the dartboard and not the wall around it. Coordinates are sensor pixels of the full 4:3
// field (SENSOR_W x SENSOR_H) as seen in the (mirrored/flipped) image. Stored separately from CamSettings
// so older saved settings stay valid.
struct CropSettings {
  uint32_t magic;
  bool enabled;
  int x, y, w, h;   // full-field sensor pixels; x, y multiples of 16, w multiple of 64, h multiple of 32
  int scale;        // output size in percent of the crop: 100, 75 or 50 (50 = 2x2 binning)
};

static const uint32_t CROP_MAGIC = 0xDA7CC001;
static const int SENSOR_W = 2560, SENSOR_H = 1920;
static CropSettings crop;
static bool crop_edit = false;            // preview of the whole sensor field (SVGA) while choosing a crop
static uint32_t crop_edit_since = 0;
static const uint32_t CROP_EDIT_TIMEOUT_MS = 5 * 60 * 1000;

struct FsName { framesize_t fs; const char *name; int w, h; };
static const FsName FRAMESIZES[] = {
  {FRAMESIZE_VGA, "VGA", 640, 480}, {FRAMESIZE_SVGA, "SVGA", 800, 600}, {FRAMESIZE_XGA, "XGA", 1024, 768},
  {FRAMESIZE_HD, "HD", 1280, 720}, {FRAMESIZE_SXGA, "SXGA", 1280, 1024}, {FRAMESIZE_UXGA, "UXGA", 1600, 1200},
  {FRAMESIZE_FHD, "FHD", 1920, 1080}, {FRAMESIZE_QXGA, "QXGA", 2048, 1536},
};

static httpd_handle_t ctrl_httpd = nullptr;
static httpd_handle_t stream_httpd = nullptr;
static framesize_t max_framesize = FRAMESIZE_UXGA;
static std::atomic<uint32_t> stream_frames{0};
static std::atomic<int> stream_clients{0};
static volatile float stream_fps = 0;
static uint32_t fb_errors = 0;
static String hostname;

static const char *framesizeName(int fs) {
  for (auto &f : FRAMESIZES) if (f.fs == fs) return f.name;
  return "?";
}

static int framesizeFromName(const String &n) {
  for (auto &f : FRAMESIZES) if (n.equalsIgnoreCase(f.name)) return f.fs;
  return -1;
}

static void defaultSettings() {
  memset(&cfg, 0, sizeof(cfg));
  cfg.magic = SETTINGS_MAGIC;
  cfg.framesize = DEFAULT_FRAMESIZE;
  cfg.quality = DEFAULT_QUALITY;
  cfg.max_fps = DEFAULT_MAX_FPS;
  cfg.aec = cfg.agc = cfg.awb = true;
  cfg.aec_value = 300;
}

static void defaultCrop() {
  memset(&crop, 0, sizeof(crop));
  crop.magic = CROP_MAGIC;
  crop.enabled = false;
  crop.x = 0; crop.y = 0; crop.w = SENSOR_W; crop.h = SENSOR_H;
  crop.scale = 50;
}

static void loadSettings() {
  prefs.begin("dartcam", false);
  size_t n = prefs.getBytes("cfg", &cfg, sizeof(cfg));
  if (n != sizeof(cfg) || cfg.magic != SETTINGS_MAGIC) defaultSettings();
  n = prefs.getBytes("crop", &crop, sizeof(crop));
  if (n != sizeof(crop) || crop.magic != CROP_MAGIC) defaultCrop();
}

static void saveSettings() {
  prefs.putBytes("cfg", &cfg, sizeof(cfg));
  prefs.putBytes("crop", &crop, sizeof(crop));
}

// ------------------------------------------------------------------------------ camera
static bool isOV5640() {
  sensor_t *s = esp_camera_sensor_get();
  return s && s->id.PID == OV5640_PID;
}

static void applyLock(sensor_t *s, bool restoreSaved) {
  if (s->id.PID == OV5640_PID) {
    if (cfg.locked) {
      if (!restoreSaved) {
        for (int i = 0; i < 11; i++) cfg.lock_regs[i] = (uint8_t)s->get_reg(s, LOCK_REGS[i], 0xff);
      }
      s->set_reg(s, 0x3503, 0xff, 0x03);              // manual exposure + manual gain
      for (int i = 0; i < 5; i++) s->set_reg(s, LOCK_REGS[i], 0xff, cfg.lock_regs[i]);
      s->set_reg(s, 0x3406, 0xff, 0x01);              // manual white balance
      for (int i = 5; i < 11; i++) s->set_reg(s, LOCK_REGS[i], 0xff, cfg.lock_regs[i]);
    } else {
      s->set_reg(s, 0x3503, 0xff, cfg.aec ? 0x00 : 0x01);
      s->set_reg(s, 0x3406, 0xff, cfg.awb ? 0x00 : 0x01);
    }
  } else {
    // other sensors: freeze by switching the automatics off (uses the manual values)
    s->set_exposure_ctrl(s, cfg.locked ? 0 : cfg.aec);
    s->set_gain_ctrl(s, cfg.locked ? 0 : cfg.agc);
    s->set_whitebal(s, cfg.locked ? 0 : cfg.awb);
  }
}

static int maxOutputPixels() { return max_framesize == FRAMESIZE_QXGA ? 2048 * 1536 : 1600 * 1200; }

static bool cropActive() { return crop.enabled && !crop_edit && isOV5640(); }

// Snap the crop to what the sensor/JPEG engine can do. The steps keep the aspect ratio exact for all
// three scales (square pixels): w multiple of 64 and h multiple of 32 give outputs that are multiples
// of 16 x 8 (JPEG blocks) at 100, 75 and 50 %.
static void normalizeCrop() {
  if (crop.scale != 100 && crop.scale != 75 && crop.scale != 50) crop.scale = 100;
  crop.w = constrain((crop.w + 32) / 64 * 64, 256, SENSOR_W);
  crop.h = constrain((crop.h + 16) / 32 * 32, 128, SENSOR_H);
  crop.x = constrain(crop.x / 16 * 16, 0, SENSOR_W - crop.w);
  crop.y = constrain(crop.y / 16 * 16, 0, SENSOR_H - crop.h);
  // the frame buffers were allocated for the largest frame size: stay below it
  while (crop.scale > 50 && (long)crop.w * crop.scale / 100 * ((long)crop.h * crop.scale / 100) > maxOutputPixels()) {
    crop.scale = crop.scale == 100 ? 75 : 50;
  }
}

// Size of the images the camera sends right now and the optical centre (image of the sensor centre)
// in those pixels. The DartVision server needs the centre for the lens model when the crop is off-centre.
static void outputGeometry(int &w, int &h, float &cx, float &cy) {
  if (cropActive()) {
    w = crop.w * crop.scale / 100;
    h = crop.h * crop.scale / 100;
    cx = (SENSOR_W / 2 - crop.x) * crop.scale / 100.0f;
    cy = (SENSOR_H / 2 - crop.y) * crop.scale / 100.0f;
    return;
  }
  int fs = crop_edit ? FRAMESIZE_SVGA : cfg.framesize;
  w = 0; h = 0;
  for (auto &f : FRAMESIZES) if (f.fs == fs) { w = f.w; h = f.h; }
  cx = w / 2.0f;
  cy = h / 2.0f;
}

// Window registers for the crop. The driver's full 4:3 mode reads the array window 0..2623 x 0..1951 and the
// ISP drops a margin of 32/16 px (16/8 px when binning) on each side, so the ISP sees window - 2*offset.
static void applyCrop(sensor_t *s) {
  s->set_framesize(s, FRAMESIZE_UXGA);   // PLL/clock setup of the large JPEG modes, then override the window
  int ow = crop.w * crop.scale / 100;
  int oh = crop.h * crop.scale / 100;
  bool binning = crop.scale == 50;
  bool scale = crop.scale == 75;
  // the crop is given in image coordinates; with mirror/flip the sensor reads the array the other way round
  int x0 = cfg.hmirror ? SENSOR_W - crop.x - crop.w : crop.x;
  int y0 = cfg.vflip ? SENSOR_H - crop.y - crop.h : crop.y;
  int err;
  if (binning) {
    err = s->set_res_raw(s, x0, y0, x0 + crop.w + 63, y0 + crop.h + 31, 16, 8,
                         ow > 920 ? 2644 : 2060, 984, ow, oh, false, true);
  } else {
    err = s->set_res_raw(s, x0, y0, x0 + crop.w + 63, y0 + crop.h + 31, 32, 16, 2844, 1968, ow, oh, scale, false);
  }
  if (err) Serial.printf("Ausschnitt setzen fehlgeschlagen (%d)\n", err);
}

static void applySettings(bool restoreLock) {
  sensor_t *s = esp_camera_sensor_get();
  if (!s) return;
  if (cfg.framesize > max_framesize) cfg.framesize = max_framesize;
  if (crop_edit) s->set_framesize(s, FRAMESIZE_SVGA);
  else if (cropActive()) applyCrop(s);
  else s->set_framesize(s, (framesize_t)cfg.framesize);
  s->set_quality(s, cfg.quality);
  s->set_brightness(s, cfg.brightness);
  s->set_contrast(s, cfg.contrast);
  s->set_saturation(s, cfg.saturation);
  s->set_sharpness(s, cfg.sharpness);
  s->set_hmirror(s, cfg.hmirror);
  s->set_vflip(s, cfg.vflip);
  s->set_whitebal(s, cfg.awb);
  s->set_exposure_ctrl(s, cfg.aec);
  s->set_gain_ctrl(s, cfg.agc);
  s->set_ae_level(s, cfg.ae_level);
  if (!cfg.aec) s->set_aec_value(s, cfg.aec_value);
  if (!cfg.agc) s->set_agc_gain(s, cfg.agc_gain);
  if (cfg.locked) applyLock(s, restoreLock);
}

static bool initCamera() {
  camera_config_t c = {};
  c.ledc_channel = LEDC_CHANNEL_0;
  c.ledc_timer = LEDC_TIMER_0;
  c.pin_d0 = Y2_GPIO_NUM; c.pin_d1 = Y3_GPIO_NUM; c.pin_d2 = Y4_GPIO_NUM; c.pin_d3 = Y5_GPIO_NUM;
  c.pin_d4 = Y6_GPIO_NUM; c.pin_d5 = Y7_GPIO_NUM; c.pin_d6 = Y8_GPIO_NUM; c.pin_d7 = Y9_GPIO_NUM;
  c.pin_xclk = XCLK_GPIO_NUM; c.pin_pclk = PCLK_GPIO_NUM; c.pin_vsync = VSYNC_GPIO_NUM; c.pin_href = HREF_GPIO_NUM;
  c.pin_sccb_sda = SIOD_GPIO_NUM; c.pin_sccb_scl = SIOC_GPIO_NUM;
  c.pin_pwdn = PWDN_GPIO_NUM; c.pin_reset = RESET_GPIO_NUM;
  c.xclk_freq_hz = XCLK_FREQ_HZ;
  c.pixel_format = PIXFORMAT_JPEG;
  c.jpeg_quality = DEFAULT_QUALITY;
  c.fb_count = 2;
  c.fb_location = CAMERA_FB_IN_PSRAM;
  c.grab_mode = CAMERA_GRAB_LATEST;

  if (!psramFound()) {
    Serial.println("FEHLER: kein PSRAM gefunden – im Board-Menü 'OPI PSRAM' aktivieren!");
    return false;
  }
  // Allocate frame buffers for the largest size we may switch to later.
  c.frame_size = FRAMESIZE_QXGA;
  esp_err_t err = esp_camera_init(&c);
  if (err != ESP_OK) {
    Serial.printf("Init mit QXGA fehlgeschlagen (0x%x), versuche UXGA\n", err);
    c.frame_size = FRAMESIZE_UXGA;
    err = esp_camera_init(&c);
  }
  if (err != ESP_OK) {
    Serial.printf("Kamera-Init fehlgeschlagen: 0x%x\n", err);
    return false;
  }
  sensor_t *s = esp_camera_sensor_get();
  max_framesize = (s->id.PID == OV5640_PID && c.frame_size == FRAMESIZE_QXGA) ? FRAMESIZE_QXGA : FRAMESIZE_UXGA;
  if (s->id.PID == OV3660_PID) {
    s->set_vflip(s, 1);   // OV3660 modules are mounted upside down on most boards
  }
  Serial.printf("Sensor PID 0x%04x, max %s\n", s->id.PID, framesizeName(max_framesize));
  normalizeCrop();
  applySettings(true);
  return true;
}

// ------------------------------------------------------------------------------ tiny JSON helpers
static bool jsonValue(const String &body, const char *key, String &out) {
  String k = String("\"") + key + "\"";
  int i = body.indexOf(k);
  if (i < 0) return false;
  i = body.indexOf(':', i + k.length());
  if (i < 0) return false;
  i++;
  while (i < (int)body.length() && isspace((unsigned char)body[i])) i++;
  if (i >= (int)body.length()) return false;
  if (body[i] == '"') {
    int e = body.indexOf('"', i + 1);
    if (e < 0) return false;
    out = body.substring(i + 1, e);
    return true;
  }
  int e = i;
  while (e < (int)body.length() && body[e] != ',' && body[e] != '}') e++;
  out = body.substring(i, e);
  out.trim();
  return true;
}

static bool jsonInt(const String &body, const char *key, int &target, int lo, int hi) {
  String v;
  if (!jsonValue(body, key, v)) return false;
  target = constrain(v.toInt(), lo, hi);
  return true;
}

static bool jsonBool(const String &body, const char *key, bool &target) {
  String v;
  if (!jsonValue(body, key, v)) return false;
  target = (v == "true" || v == "1");
  return true;
}

static String settingsJson() {
  String j;
  j.reserve(1000);
  j += "{\"framesize\":\""; j += framesizeName(cfg.framesize);
  j += "\",\"quality\":"; j += cfg.quality;
  j += ",\"brightness\":"; j += cfg.brightness;
  j += ",\"contrast\":"; j += cfg.contrast;
  j += ",\"saturation\":"; j += cfg.saturation;
  j += ",\"sharpness\":"; j += cfg.sharpness;
  j += ",\"ae_level\":"; j += cfg.ae_level;
  j += ",\"aec_value\":"; j += cfg.aec_value;
  j += ",\"agc_gain\":"; j += cfg.agc_gain;
  j += ",\"max_fps\":"; j += cfg.max_fps;
  j += ",\"aec\":"; j += cfg.aec ? "true" : "false";
  j += ",\"agc\":"; j += cfg.agc ? "true" : "false";
  j += ",\"awb\":"; j += cfg.awb ? "true" : "false";
  j += ",\"hmirror\":"; j += cfg.hmirror ? "true" : "false";
  j += ",\"vflip\":"; j += cfg.vflip ? "true" : "false";
  j += ",\"locked\":"; j += cfg.locked ? "true" : "false";
  int ow, oh;
  float cx, cy;
  outputGeometry(ow, oh, cx, cy);
  j += ",\"crop_supported\":"; j += isOV5640() ? "true" : "false";
  j += ",\"crop\":"; j += crop.enabled ? "true" : "false";
  j += ",\"crop_edit\":"; j += crop_edit ? "true" : "false";
  j += ",\"crop_x\":"; j += crop.x;
  j += ",\"crop_y\":"; j += crop.y;
  j += ",\"crop_w\":"; j += crop.w;
  j += ",\"crop_h\":"; j += crop.h;
  j += ",\"crop_scale\":"; j += crop.scale;
  j += ",\"sensor_w\":"; j += SENSOR_W;
  j += ",\"sensor_h\":"; j += SENSOR_H;
  j += ",\"max_pixels\":"; j += maxOutputPixels();
  j += ",\"out_w\":"; j += ow;
  j += ",\"out_h\":"; j += oh;
  j += ",\"center_x\":"; j += String(cx, 1);
  j += ",\"center_y\":"; j += String(cy, 1);
  j += ",\"framesizes\":[";
  bool first = true;
  for (auto &f : FRAMESIZES) {
    if (f.fs > max_framesize) continue;
    if (!first) j += ",";
    j += "\""; j += f.name; j += "\"";
    first = false;
  }
  j += "]}";
  return j;
}

static String readBody(httpd_req_t *req) {
  String body;
  size_t len = req->content_len;
  if (len == 0 || len > 2048) return body;
  char buf[256];
  while (len > 0) {
    int r = httpd_req_recv(req, buf, min(len, sizeof(buf)));
    if (r <= 0) {
      if (r == HTTPD_SOCK_ERR_TIMEOUT) continue;
      return String();
    }
    body.concat(buf, r);
    len -= r;
  }
  return body;
}

static esp_err_t sendJson(httpd_req_t *req, const String &json) {
  httpd_resp_set_type(req, "application/json");
  httpd_resp_set_hdr(req, "Access-Control-Allow-Origin", "*");
  httpd_resp_set_hdr(req, "Cache-Control", "no-store");
  return httpd_resp_send(req, json.c_str(), json.length());
}

// ------------------------------------------------------------------------------ HTTP handlers
static esp_err_t capture_handler(httpd_req_t *req) {
  camera_fb_t *fb = esp_camera_fb_get();
  if (!fb) {
    fb_errors++;
    httpd_resp_send_500(req);
    return ESP_FAIL;
  }
  httpd_resp_set_type(req, "image/jpeg");
  httpd_resp_set_hdr(req, "Content-Disposition", "inline; filename=capture.jpg");
  httpd_resp_set_hdr(req, "Access-Control-Allow-Origin", "*");
  httpd_resp_set_hdr(req, "Cache-Control", "no-store");
  esp_err_t res = httpd_resp_send(req, (const char *)fb->buf, fb->len);
  esp_camera_fb_return(fb);
  return res;
}

#define PART_BOUNDARY "dartcamframe"
static const char *STREAM_CONTENT_TYPE = "multipart/x-mixed-replace;boundary=" PART_BOUNDARY;
static const char *STREAM_BOUNDARY = "\r\n--" PART_BOUNDARY "\r\n";

static esp_err_t stream_handler(httpd_req_t *req) {
  httpd_resp_set_type(req, STREAM_CONTENT_TYPE);
  httpd_resp_set_hdr(req, "Access-Control-Allow-Origin", "*");
  httpd_resp_set_hdr(req, "Cache-Control", "no-store");
  stream_clients++;
  char part[128];
  int64_t last = esp_timer_get_time();
  int64_t window_start = last;
  uint32_t window_frames = 0;
  esp_err_t res = ESP_OK;
  int consecutive_errors = 0;

  while (true) {
    camera_fb_t *fb = esp_camera_fb_get();
    if (!fb) {
      fb_errors++;
      if (++consecutive_errors > 20) { res = ESP_FAIL; break; }
      vTaskDelay(pdMS_TO_TICKS(20));
      continue;
    }
    consecutive_errors = 0;
    int64_t ts = esp_timer_get_time();
    size_t hlen = snprintf(part, sizeof(part),
                           "Content-Type: image/jpeg\r\nContent-Length: %u\r\nX-Timestamp: %lld\r\n\r\n",
                           (unsigned)fb->len, (long long)ts);
    res = httpd_resp_send_chunk(req, STREAM_BOUNDARY, strlen(STREAM_BOUNDARY));
    if (res == ESP_OK) res = httpd_resp_send_chunk(req, part, hlen);
    if (res == ESP_OK) res = httpd_resp_send_chunk(req, (const char *)fb->buf, fb->len);
    esp_camera_fb_return(fb);
    if (res != ESP_OK) break;

    stream_frames++;
    window_frames++;
    int64_t now = esp_timer_get_time();
    if (now - window_start > 2000000) {
      stream_fps = window_frames * 1e6f / (now - window_start);
      window_start = now;
      window_frames = 0;
    }
    // frame rate limit
    int64_t period = 1000000LL / max(1, cfg.max_fps);
    int64_t wait = period - (now - last);
    if (wait > 1000) vTaskDelay(pdMS_TO_TICKS(wait / 1000));
    last = esp_timer_get_time();
  }
  stream_clients--;
  return res;
}

static esp_err_t settings_get_handler(httpd_req_t *req) { return sendJson(req, settingsJson()); }

static esp_err_t settings_post_handler(httpd_req_t *req) {
  String body = readBody(req);
  if (body.isEmpty()) {
    httpd_resp_send_err(req, HTTPD_400_BAD_REQUEST, "JSON body expected");
    return ESP_FAIL;
  }
  String v;
  if (jsonValue(body, "framesize", v)) {
    int fs = framesizeFromName(v);
    if (fs >= 0 && fs <= max_framesize) cfg.framesize = fs;
  }
  jsonInt(body, "quality", cfg.quality, 4, 63);
  jsonInt(body, "brightness", cfg.brightness, -2, 2);
  jsonInt(body, "contrast", cfg.contrast, -2, 2);
  jsonInt(body, "saturation", cfg.saturation, -2, 2);
  jsonInt(body, "sharpness", cfg.sharpness, -2, 2);
  jsonInt(body, "ae_level", cfg.ae_level, -2, 2);
  jsonInt(body, "aec_value", cfg.aec_value, 0, 1200);
  jsonInt(body, "agc_gain", cfg.agc_gain, 0, 30);
  jsonInt(body, "max_fps", cfg.max_fps, 1, 30);
  jsonBool(body, "aec", cfg.aec);
  jsonBool(body, "agc", cfg.agc);
  jsonBool(body, "awb", cfg.awb);
  jsonBool(body, "hmirror", cfg.hmirror);
  jsonBool(body, "vflip", cfg.vflip);
  jsonBool(body, "crop", crop.enabled);
  jsonInt(body, "crop_x", crop.x, 0, SENSOR_W);
  jsonInt(body, "crop_y", crop.y, 0, SENSOR_H);
  jsonInt(body, "crop_w", crop.w, 0, SENSOR_W);
  jsonInt(body, "crop_h", crop.h, 0, SENSOR_H);
  jsonInt(body, "crop_scale", crop.scale, 50, 100);
  normalizeCrop();
  bool edit = crop_edit;
  if (jsonBool(body, "crop_edit", edit)) {
    crop_edit = edit && isOV5640();
    crop_edit_since = millis();
  }
  applySettings(true);
  saveSettings();
  return sendJson(req, settingsJson());
}

static esp_err_t lock_handler(httpd_req_t *req) {
  String body = readBody(req);
  bool lock = cfg.locked;
  if (!jsonBool(body, "lock", lock)) {
    httpd_resp_send_err(req, HTTPD_400_BAD_REQUEST, "{\"lock\": true|false} expected");
    return ESP_FAIL;
  }
  sensor_t *s = esp_camera_sensor_get();
  cfg.locked = lock;
  if (lock) {
    applyLock(s, false);         // read the current automatic values and freeze them
  } else {
    applySettings(false);
    applyLock(s, false);
  }
  saveSettings();
  return sendJson(req, settingsJson());
}

static esp_err_t status_handler(httpd_req_t *req) {
  sensor_t *s = esp_camera_sensor_get();
  int ow, oh;
  float cx, cy;
  outputGeometry(ow, oh, cx, cy);
  char buf[720];
  snprintf(buf, sizeof(buf),
           "{\"id\":\"%s\",\"hostname\":\"%s\",\"firmware\":\"%s\",\"board\":\"%s\",\"sensor_pid\":\"0x%04x\","
           "\"ip\":\"%s\",\"rssi\":%d,\"uptime_s\":%lu,\"free_heap\":%u,\"free_psram\":%u,"
           "\"framesize\":\"%s\",\"output\":\"%dx%d\",\"crop\":%s,\"stream_clients\":%d,\"stream_fps\":%.1f,"
           "\"stream_frames\":%lu,\"fb_errors\":%lu,\"locked\":%s}",
           CAMERA_ID, hostname.c_str(), FIRMWARE_VERSION, CAM_BOARD_NAME, s ? s->id.PID : 0,
           WiFi.localIP().toString().c_str(), WiFi.RSSI(), (unsigned long)(millis() / 1000),
           (unsigned)ESP.getFreeHeap(), (unsigned)ESP.getFreePsram(), framesizeName(cfg.framesize), ow, oh,
           cropActive() ? "true" : "false", stream_clients.load(), stream_fps, (unsigned long)stream_frames.load(),
           (unsigned long)fb_errors, cfg.locked ? "true" : "false");
  return sendJson(req, String(buf));
}

static esp_err_t reboot_handler(httpd_req_t *req) {
  sendJson(req, "{\"ok\":true}");
  delay(300);
  ESP.restart();
  return ESP_OK;
}

static esp_err_t index_handler(httpd_req_t *req) {
  String ip = WiFi.localIP().toString();
  String html;
  html.reserve(1600);
  html += F("<!doctype html><html lang=de><meta charset=utf-8><meta name=viewport content='width=device-width'>"
            "<title>DartCam</title><style>body{font-family:system-ui;background:#0f1419;color:#e8edf2;max-width:760px;"
            "margin:auto;padding:16px}a{color:#3dd68c}img{width:100%;border-radius:10px;background:#000}"
            "code{background:#1b242d;padding:2px 6px;border-radius:6px}</style>");
  html += "<h2>DartCam " CAMERA_ID "</h2><p>Firmware " FIRMWARE_VERSION " · " CAM_BOARD_NAME " · Sensor ";
  html += isOV5640() ? "OV5640" : "andere";
  html += "</p><p>In der DartVision-App als Kamera-Adresse eintragen: <code>" + ip + "</code></p>";
  html += "<p><a href='/capture'>Einzelbild</a> · <a href='/status'>Status</a> · <a href='/settings'>Einstellungen</a></p>";
  html += "<p><img src='/capture' alt='Vorschau' onclick=\"this.src='/capture?'+Date.now()\"></p>"
          "<p style='color:#8b9bab'>Bild antippen zum Aktualisieren. Den Livestream (Port 81) liest der DartVision-Server; "
          "es kann immer nur ein Client gleichzeitig streamen.</p></html>";
  httpd_resp_set_type(req, "text/html");
  return httpd_resp_send(req, html.c_str(), html.length());
}

static void startServers() {
  httpd_config_t config = HTTPD_DEFAULT_CONFIG();
  config.server_port = 80;
  config.ctrl_port = 32768;
  config.max_uri_handlers = 12;
  config.lru_purge_enable = true;
  config.stack_size = 6144;

  httpd_uri_t uris[] = {
    {.uri = "/", .method = HTTP_GET, .handler = index_handler, .user_ctx = nullptr},
    {.uri = "/capture", .method = HTTP_GET, .handler = capture_handler, .user_ctx = nullptr},
    {.uri = "/status", .method = HTTP_GET, .handler = status_handler, .user_ctx = nullptr},
    {.uri = "/settings", .method = HTTP_GET, .handler = settings_get_handler, .user_ctx = nullptr},
    {.uri = "/settings", .method = HTTP_POST, .handler = settings_post_handler, .user_ctx = nullptr},
    {.uri = "/lock", .method = HTTP_POST, .handler = lock_handler, .user_ctx = nullptr},
    {.uri = "/reboot", .method = HTTP_POST, .handler = reboot_handler, .user_ctx = nullptr},
  };
  if (httpd_start(&ctrl_httpd, &config) == ESP_OK) {
    for (auto &u : uris) httpd_register_uri_handler(ctrl_httpd, &u);
  }

  httpd_config_t sconfig = HTTPD_DEFAULT_CONFIG();
  sconfig.server_port = 81;
  sconfig.ctrl_port = 32769;
  sconfig.lru_purge_enable = true;
  sconfig.send_wait_timeout = 3;
  httpd_uri_t stream_uri = {.uri = "/stream", .method = HTTP_GET, .handler = stream_handler, .user_ctx = nullptr};
  if (httpd_start(&stream_httpd, &sconfig) == ESP_OK) {
    httpd_register_uri_handler(stream_httpd, &stream_uri);
  }
}

// ------------------------------------------------------------------------------ WLAN
static void connectWifi() {
  WiFi.mode(WIFI_STA);
  WiFi.setHostname(hostname.c_str());
#if USE_STATIC_IP
  WiFi.config(IPAddress(STATIC_IP), IPAddress(STATIC_GATEWAY), IPAddress(STATIC_SUBNET), IPAddress(STATIC_DNS));
#endif
  WiFi.setSleep(false);                 // power save adds a lot of latency to the stream
  WiFi.setAutoReconnect(true);
  WiFi.begin(WIFI_SSID, WIFI_PASSWORD);
  Serial.printf("Verbinde mit WLAN '%s'", WIFI_SSID);
  uint32_t start = millis();
  while (WiFi.status() != WL_CONNECTED && millis() - start < 30000) {
    delay(500);
    Serial.print('.');
  }
  Serial.println();
  if (WiFi.status() != WL_CONNECTED) {
    Serial.println("WLAN-Verbindung fehlgeschlagen – Neustart in 5 s (SSID/Passwort in config.h prüfen)");
    delay(5000);
    ESP.restart();
  }
  WiFi.setTxPower(WIFI_POWER_19_5dBm);
  Serial.printf("Verbunden: http://%s  (RSSI %d dBm)\n", WiFi.localIP().toString().c_str(), WiFi.RSSI());
}

// ------------------------------------------------------------------------------ setup / loop
void setup() {
  Serial.begin(115200);
  delay(300);
  Serial.println();
  Serial.println("DartCam " FIRMWARE_VERSION " (" CAM_BOARD_NAME ")");
  hostname = String("dartcam-") + CAMERA_ID;

  loadSettings();
  if (!initCamera()) {
    Serial.println("Neustart in 10 s");
    delay(10000);
    ESP.restart();
  }
  connectWifi();

  if (MDNS.begin(hostname.c_str())) {
    MDNS.addService("http", "tcp", 80);
    MDNS.addServiceTxt("http", "tcp", "dartcam", CAMERA_ID);
  }
  ArduinoOTA.setHostname(hostname.c_str());
  if (strlen(OTA_PASSWORD) > 0) ArduinoOTA.setPassword(OTA_PASSWORD);
  ArduinoOTA.onStart([]() {
    if (stream_httpd) { httpd_stop(stream_httpd); stream_httpd = nullptr; }
  });
  ArduinoOTA.begin();

  startServers();
  Serial.printf("Bereit: http://%s  Stream: http://%s:81/stream\n", WiFi.localIP().toString().c_str(),
                WiFi.localIP().toString().c_str());
}

void loop() {
  ArduinoOTA.handle();
  // the app normally ends the crop preview; if it was closed without that, go back after a few minutes
  if (crop_edit && millis() - crop_edit_since > CROP_EDIT_TIMEOUT_MS) {
    crop_edit = false;
    applySettings(true);
  }
  static uint32_t lastCheck = 0, offlineSince = 0;
  if (millis() - lastCheck > 5000) {
    lastCheck = millis();
    if (WiFi.status() != WL_CONNECTED) {
      if (!offlineSince) offlineSince = millis();
      WiFi.reconnect();
      if (millis() - offlineSince > 60000) ESP.restart();   // last resort
    } else {
      offlineSince = 0;
    }
  }
  delay(10);
}
