# Pass OTA_PASSWORD from include/secrets.h to espota without repeating it in platformio.ini.
import re
from pathlib import Path

Import("env")  # noqa: F821 - provided by PlatformIO

secrets = Path(env.subst("$PROJECT_INCLUDE_DIR")) / "secrets.h"  # noqa: F821
match = re.search(r'#define\s+OTA_PASSWORD\s+"([^"]*)"', secrets.read_text()) if secrets.exists() else None
if match and match.group(1):
    env.Append(UPLOADERFLAGS=["--auth=" + match.group(1)])  # noqa: F821
