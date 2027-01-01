"""Point README.md's relative links and images at a tag on GitHub, for the PyPI page."""

import re
import sys
from pathlib import Path

REPO = "dnlrshv/corral"
tag = sys.argv[1]
page = f"https://github.com/{REPO}/blob/{tag}/"
raw = f"https://raw.githubusercontent.com/{REPO}/{tag}/"
path = Path("README.md")
text = path.read_text(encoding="utf-8")
text = re.sub(r"!\[([^\]]*)\]\((?!https?:)", lambda m: f"![{m[1]}]({raw}", text)
text = re.sub(r'\b(src|srcset)="(?!https?:)', lambda m: f'{m[1]}="{raw}', text)
text = re.sub(r"(?<!!)\[([^\]]*)\]\((?!https?:|#)", lambda m: f"[{m[1]}]({page}", text)
path.write_text(text, encoding="utf-8")
