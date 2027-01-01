# Quota display

A small desk screen that shows the corral quota display: one box per displayed pool
with the percentage used, a usage bar, the time until reset and the pace. It
runs on its own from any USB charger and polls a read-only relay over Wi-Fi.

```
corral aggregator ──(read token, tailnet)──> relay.py ──(LAN, display token)──> ESP32 screen
GET /v1/quota/display                        GET /display.json                  polls every 15 s
```

- `corral.quota.display` turns the snapshot into display rows on the aggregator
  (`GET /v1/quota/display`), while `relay.py` acts as a thin, standard-library-only
  LAN proxy adding screen-only settings (`title`, `rotation`, `brightness`,
  `QUOTA_DISPLAY_TOKEN`, and optional `QUOTA_DISPLAY_POOLS` /
  `QUOTA_DISPLAY_LABELS` overrides).
- `firmware/` draws the rows. It is written for the Waveshare
  **ESP32-S3-LCD-3.16** (ESP32-S3R8, 16 MB flash, 8 MB PSRAM, 320×820 ST7701
  RGB panel) and is built with PlatformIO (Arduino-ESP32 3.x via pioarduino).

The screen never holds the aggregator's read token. It only knows the relay's
own display token.

## What the screen shows

These rules are implemented in `corral.quota.display` and proxied by `relay.py`,
checked by `tests/test_quota_display.py` and `tests/test_quota_display_relay.py`.

- **Order** follows `QUOTA_DISPLAY_POOLS`. Pools not listed are hidden, unless
  the list contains `*`. With no list, the relay uses the aggregator's rows and order.
  The screen draws up to 12 rows.
- **Subscription pools** (kind `w`) show the binding constraint, which is
  corral's `derived.binding` or else the most used constraint:
  - the big number is the percentage **used**, clamped to 0–100;
  - `reset` is the time until `resets_at`, or `not started` for an idle window;
  - **pace and colour** are taken from the first rule that matches:
    1. it is blocked (`blocked_until` in the future): red, `blocked 2h`;
    2. it is 100% used: red, `full until reset`;
    3. it runs out before reset (`exhausts_at` < `resets_at`): `100% in 17h`,
       red if that is within 24 h, otherwise amber;
    4. there is a projection: `~67% at reset`, green if at least 15% is
       projected to be left, otherwise amber;
    5. otherwise green, with no pace text;
  - `p5` is the percentage used of an active `5h` window that is not the
    binding one. It is drawn as a thin blue bar. It is -1 when there is no such
    window or it is idle.
- **Metered pools** (kind `b`) show their balance. The colour is red at zero or
  below, amber under 5, and green otherwise.
- **Flags**: a collector diagnostic (`timeout`, `unavailable`), else `est.` for
  estimated readings, else any confidence other than live or cached. Readings
  older than 3 h show their age instead.
- If the relay cannot reach the aggregator, it still answers with `ok: false`
  and a short error class name. The screen then greys out the boxes it has and
  shows the problem in its footer. The screen also greys out its data when it
  has heard nothing for 10 minutes.
- `brightness`: with `QUOTA_DISPLAY_FOLLOW_SCREENS=1` on macOS, it is
  `QUOTA_DISPLAY_BRIGHTNESS` while any display of the relay host is awake and
  0 (backlight off) while they all sleep. Without that setting, or when the
  display state is unknown, it is `QUOTA_DISPLAY_BRIGHTNESS` by day and
  `QUOTA_DISPLAY_NIGHT_BRIGHTNESS` during `QUOTA_DISPLAY_NIGHT_HOURS`
  (`23-7` or `00:00-07:30`, local time, may wrap midnight). The screen polls
  every 15 s, so it follows within about that long.
- `rotation` is `-1` by default (`QUOTA_DISPLAY_ROTATION=auto`): the screen
  follows its accelerometer, like a phone. `0`–`3` fixes the orientation. In
  landscape, all boxes share a four-column grid.

## Relay

Run it on a host that can reach the aggregator and the screen's network:

```sh
export CORRAL_QUOTA_DISPLAY_URL=http://100.x.y.z:8787/v1/quota/display
# (or CORRAL_QUOTA_SNAPSHOT_URL=http://100.x.y.z:8787/v1/quota/snapshot, rewritten to /display)
export CORRAL_QUOTA_READ_TOKEN=...         # the aggregator's read token
export QUOTA_DISPLAY_TOKEN=...             # shared with the screen
export QUOTA_DISPLAY_BIND=0.0.0.0          # default 127.0.0.1
export QUOTA_DISPLAY_PORT=8788
export QUOTA_DISPLAY_POOLS="pool-a,pool-b,metered-c"
export QUOTA_DISPLAY_LABELS="pool-a=Pool A,metered-c=Credits"
python3 relay.py --print                   # one-off: print the display JSON
python3 relay.py                           # serve GET /display.json and /healthz
```

Other optional settings: `QUOTA_DISPLAY_TITLE`, `QUOTA_DISPLAY_ROTATION`,
`QUOTA_DISPLAY_FOLLOW_SCREENS`,
`QUOTA_DISPLAY_BRIGHTNESS` (default 200), `QUOTA_DISPLAY_NIGHT_BRIGHTNESS`
(default 40) and `QUOTA_DISPLAY_NIGHT_HOURS` (default `23-7`).

The relay only serves GET. `/display.json` requires
`Authorization: Bearer $QUOTA_DISPLAY_TOKEN` when that variable is set. Keep
the relay on a trusted LAN: the display token travels in plain HTTP. It caches
the rows for 20 seconds.

With `QUOTA_DISPLAY_POOLS` set, the relay asks the aggregator for every pool
(`?all=1`) and applies its own order. `QUOTA_DISPLAY_LABELS` overrides aggregator
labels for the pools it names. The relay needs an aggregator that serves
`/v1/quota/display`: upgrade the aggregator before the relay.

Connections from a screen that has gone silent are closed after 10 seconds. Once
a minute the relay also fetches its own `/display.json`; after 5 failures in a row
it logs the reason and exits, so run it under a service manager that restarts it.

To keep it running on macOS, use a LaunchAgent with `KeepAlive`, as you would
for `corral quota serve`. Have it run a small wrapper script that sources the
two token files and then runs `exec python3 relay.py`.


## USB feed (optional)

If the screen stays plugged into a computer by USB, `usb_feeder.py` on that
computer can feed it too: every 20 s it fetches `/display.json` from the relay
and writes it to the board's USB port as one JSON line. The board keeps polling
over Wi-Fi as well and shows whichever arrived last, so a Wi-Fi outage no longer
leaves the screen stale.

```sh
export QUOTA_DISPLAY_URLS="http://relay-host:8788/display.json"
export QUOTA_DISPLAY_TOKEN=...      # the same display token
python3 usb_feeder.py               # needs pyserial; keep it running with a LaunchAgent
```

It opens the port once and keeps it open, and logs the board's first "ok" and
any error it reports.

## Firmware

```sh
cd firmware
cp include/secrets.example.h include/secrets.h   # git-ignored: Wi-Fi, relay URLs, tokens
pio run -e usb                                   # build
```

**First flash over USB.** Use a USB-C cable that carries data: a charge-only
cable powers the board, but it never appears as a serial port. Flash the merged
image at offset 0. Flashing the separate bootloader with a forced flash mode
leaves the board boot-looping (`ets_loader.c 78`).

```sh
esptool --chip esp32s3 --port /dev/cu.usbmodemXXXX -b 921600 \
  write-flash 0x0 .pio/build/usb/firmware.factory.bin
```

It is worth backing up the factory firmware first:
`esptool ... read-flash 0 0x1000000 factory-backup.bin`.

**After that, flash over Wi-Fi.** This needs `OTA_PASSWORD` set in `secrets.h`:

```sh
pio run -e ota -t upload --upload-port <screen-ip>
```

**Over USB serial** the firmware also accepts:
- one line of display JSON (the same schema the relay serves). This is useful
  for testing without Wi-Fi. The firmware answers `ok`.
- `#dump`. The firmware sends `DUMP 320 820\n`, followed by the raw RGB565
  little-endian frame in panel orientation. This gives a screenshot of exactly
  what the panel shows.

Opening the USB serial port resets the board.

**Over Wi-Fi** the screen serves, with the same display token:
- `GET /imu`: the smoothed accelerometer reading in g, plus the automatic and
  effective rotation. Use it to calibrate the axes.
- `GET /frame`: the same raw frame as `#dump`.

### Auto-rotation

The QMI8658 accelerometer (I2C SDA 15, SCL 7, address 0x6B) is read every
250 ms and smoothed.
- The edge whose axis reads closest to +1 g is "up". The orientation changes
  only after the new one has held for 1.5 s.
- A board lying flat, or held near a diagonal, keeps its current orientation.
- `TOP_AXIS`/`TOP_SIGN` and `RIGHT_AXIS`/`RIGHT_SIGN` in `src/main.cpp` hold the
  measured axes. On this board, +y points to the top edge and +x points to the
  left edge.

### Hardware notes (Waveshare ESP32-S3-LCD-3.16)

The pin map, RGB timings and the ST7701 init sequence come from Waveshare's
demo.
- The ST7701 is configured over a bit-banged 3-wire SPI (9-bit words, mode 0)
  on CS 0, SCK 2 and SDA 1. Reset is GPIO 16.
- RGB565 data on D0–D15 is B0–B4 on 21, 5, 45, 48, 47, G0–G5 on 14, 13, 12,
  11, 10, 9, and R0–R4 on 17, 46, 3, 8, 18. HSYNC 38, VSYNC 39, DE 40,
  PCLK 41 at 18 MHz.
- The backlight on GPIO 6 is **active-low** PWM: duty 0 is full brightness.
  With the polarity reversed, the screen looks blank except for a flash at
  reset.
