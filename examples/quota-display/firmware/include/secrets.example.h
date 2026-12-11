// Copy to secrets.h (git-ignored) and fill in. Never commit secrets.h.
#pragma once

#define WIFI_SSID "your-2.4GHz-network"
#define WIFI_PASS "password"

// One or more relay URLs, tried in order, separated by spaces.
// mDNS names (studio.local) work on most home networks; keep an IP fallback.
#define RELAY_URLS "http://studio.local:8788/display.json http://192.168.1.10:8788/display.json"

// Must match QUOTA_DISPLAY_TOKEN on the relay. Leave "" if the relay has none.
#define DISPLAY_TOKEN ""

// Password for over-the-air updates. Leave "" to disable OTA.
#define OTA_PASSWORD ""

#define DEVICE_HOSTNAME "quota-display"
