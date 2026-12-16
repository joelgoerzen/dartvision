#pragma once
// =====================================================================================
//  DartCam configuration – adjust before flashing each camera
// =====================================================================================

// ---- WLAN -----------------------------------------------------------------------------
// Credentials live in secrets.h (not in git). Copy secrets.example.h to secrets.h and fill it in.
#if __has_include("secrets.h")
  #include "secrets.h"
#else
  #define WIFI_SSID      "DEIN-WLAN"
  #define WIFI_PASSWORD  "DEIN-PASSWORT"
#endif

// Camera ID: 'a', 'b', ... Used for the hostname (dartcam-a.local) and shown in the app.
#define CAMERA_ID      "a"

// Optional fixed IP. Leave USE_STATIC_IP at 0 and use a DHCP reservation in the router instead
// (recommended, e.g. FRITZ!Box: Heimnetz > Netzwerk > "Diesem Netzwerkgerät immer die gleiche IPv4-Adresse zuweisen").
#define USE_STATIC_IP  0
#define STATIC_IP      192, 168, 178, 50
#define STATIC_GATEWAY 192, 168, 178, 1
#define STATIC_SUBNET  255, 255, 255, 0
#define STATIC_DNS     192, 168, 178, 1

// Password for over-the-air updates from the Arduino IDE (empty = no password).
#define OTA_PASSWORD   ""

// ---- Board ----------------------------------------------------------------------------
// Pick exactly one:
#define CAMERA_MODEL_FREENOVE_S3      // Freenove ESP32-S3-WROOM CAM and the generic "ESP32-S3-CAM" boards
                                      // with two USB-C ports (same pinout as ESP32-S3-EYE)
// #define CAMERA_MODEL_XIAO_S3_SENSE // Seeed Studio XIAO ESP32S3 Sense
// #define CAMERA_MODEL_AI_THINKER    // classic ESP32-CAM (ESP32 + OV2640), e.g. with ESP32-CAM-MB USB board

// ---- Image defaults (can be changed later from the DartVision app) ------------------------
#define DEFAULT_FRAMESIZE   FRAMESIZE_HD   // 1280x720: good balance of detail and frame rate
#define DEFAULT_QUALITY     10             // JPEG quality 4..63, lower = better / bigger
#define DEFAULT_MAX_FPS     12             // limit for the MJPEG stream (saves WLAN bandwidth)
#define XCLK_FREQ_HZ        20000000

#define FIRMWARE_VERSION    "1.1.0"
