#!/usr/bin/env python3
"""Feed the quota display over USB, next to its own Wi-Fi polling.

Run this on the computer the screen is plugged into. Every few seconds it fetches
the relay's ``/display.json`` and writes it to the board's USB serial port as one
JSON line. The firmware takes whichever source answered last, so the screen stays
fresh when its Wi-Fi drops.

Needs pyserial. Settings come from the environment:

- ``QUOTA_DISPLAY_URLS``: space-separated relay URLs, tried in order;
- ``QUOTA_DISPLAY_TOKEN``: the relay's display token;
- ``QUOTA_DISPLAY_SERIAL``: serial port; default: the first ``/dev/cu.usbmodem*``;
- ``QUOTA_DISPLAY_FEED_EVERY``: seconds between feeds (default 20).
"""

from __future__ import annotations

import glob
import os
import sys
import time
import urllib.request

import serial

MAX_BYTES = 16000  # the firmware's serial line limit is 16384


def fetch(urls: list[str], token: str) -> bytes | None:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    for url in urls:
        request = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"} if token else {})
        try:
            with opener.open(request, timeout=8) as response:
                body = response.read(MAX_BYTES + 1)
        except OSError:
            continue
        if len(body) <= MAX_BYTES and body.lstrip().startswith(b"{"):
            return b" ".join(body.split(b"\n"))
    return None


def open_port(path: str | None) -> serial.Serial | None:
    path = path or next(iter(sorted(glob.glob("/dev/cu.usbmodem*"))), None)
    if not path:
        return None
    try:
        # Opened once and kept open. With DTR asserted the board also sends its log
        # back, which shows whether it accepted each feed.
        return serial.Serial(path, 115200, timeout=0, write_timeout=5)
    except serial.SerialException:
        return None


def main() -> int:
    urls = os.environ.get("QUOTA_DISPLAY_URLS", "").split()
    if not urls:
        print("set QUOTA_DISPLAY_URLS", file=sys.stderr)
        return 2
    token = os.environ.get("QUOTA_DISPLAY_TOKEN", "")
    every = float(os.environ.get("QUOTA_DISPLAY_FEED_EVERY", "20"))
    port = None
    failures = 0
    confirmed = False
    while True:
        if port is None:
            port = open_port(os.environ.get("QUOTA_DISPLAY_SERIAL"))
        body = fetch(urls, token)
        if port is not None and body is not None:
            try:
                reply = port.read(65536).decode(errors="replace")  # the board's log and replies
                if "error:" in reply:
                    print("board: " + reply[reply.index("error:"):].splitlines()[0], flush=True)
                elif not confirmed and "\nok" in "\n" + reply:
                    print("board accepted the USB feed", flush=True)
                    confirmed = True
                port.write(body + b"\n")  # no flush(): it can block forever, write() times out
                failures = 0
            except (serial.SerialException, serial.SerialTimeoutException, OSError):
                port.close()
                port = None
        else:
            failures += 1
            if failures in (1, 30):  # once at the start of an outage, then after ~10 min
                print(f"{time.strftime('%F %T')} feed failed: port={'ok' if port else 'missing'} relay={'ok' if body else 'unreachable'}",
                      flush=True)
        time.sleep(every)


if __name__ == "__main__":
    sys.exit(main())
