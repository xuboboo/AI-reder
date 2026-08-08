from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ENV = ROOT / ".env"

queries = '["' + '","'.join(list("abcdefghijklmnopqrstuvwxyz0123456789")) + '"]'
text = ENV.read_text(encoding="utf-8")
text = re.sub(r"^MSSTORE_ENABLED=.*$", "MSSTORE_ENABLED=true", text, flags=re.M)
text = re.sub(r"^MSSTORE_QUERIES=.*$", f"MSSTORE_QUERIES={queries}", text, flags=re.M)
ENV.write_text(text, encoding="utf-8", newline="\n")

for line in ENV.read_text(encoding="utf-8").splitlines():
    if line.startswith("MSSTORE_"):
        print(line)