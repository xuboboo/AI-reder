"""Probe the lestore.lenovo.com JSON API and dump real payloads.

Pulls real responses into data/lenovo_probe/*.json so the collector parser
and tests/fixtures are written against ground truth. Safe to re-run; the
API needs no authentication and the script issues a handful of requests.
"""
from __future__ import annotations

import base64
import json
import sys
import time
from pathlib import Path

import httpx
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

BASE = "https://lestore.lenovo.com"
KEY = b"65023EC4BA7420BB"

REQUESTS = {
    "homepage": ("page/contents", {"pageType": "webHomepage"}),
    "class_list": ("class/class_list", {"code": "soft"}),
    "class_apps_p1": ("class/class_apps_list", {"code": "soft", "id": "1", "limit": 35, "skip": 0, "tagId": "-1"}),
    "class_apps_limit100": ("class/class_apps_list", {"code": "soft", "id": "1", "limit": 100, "skip": 0, "tagId": "-1"}),
    "detail_wechat": ("app/details", {"softId": "11488"}),
    "detail_qq": ("app/details", {"softId": "L105867"}),
    "search_wechat": ("search/contents", {"searchKey": "微信"}),
}


def _pkcs7_pad(data: bytes) -> bytes:
    pad_len = 16 - (len(data) % 16)
    return data + bytes([pad_len]) * pad_len


def encrypt(body: dict, key: bytes = KEY) -> str:
    # Verified against the site's own webpack bundle: CryptoJS.AES.encrypt(
    # JSON.stringify(body), key, {iv: key, mode: CBC, padding: Pkcs7}) with
    # the raw (non-Salted__) base64 ciphertext.
    cipher = Cipher(algorithms.AES(key), modes.CBC(key))
    enc = cipher.encryptor()
    ct = enc.update(_pkcs7_pad(json.dumps(body, separators=(",", ":")).encode())) + enc.finalize()
    return base64.b64encode(ct).decode()


def main() -> None:
    out_dir = Path("data/lenovo_probe")
    out_dir.mkdir(parents=True, exist_ok=True)
    headers = {
        "User-Agent": "PCSoftwareRadar/6.0 (+https://example.com/bot; ops contact) LenovoProbe",
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.6",
        "Content-Type": "application/json;charset=UTF-8",
        "Origin": BASE,
        "Referer": BASE + "/",
    }
    client = httpx.Client(timeout=25.0, follow_redirects=True, headers=headers)
    for name, (path, body) in REQUESTS.items():
        url = f"{BASE}/api/webstorecontents/{path}"
        payload = {"data": encrypt(body)}
        try:
            resp = client.post(url, json=payload)
        except Exception as exc:  # noqa: BLE001
            print(f"[{name}] FAILED {exc}", flush=True)
            continue
        text = resp.text
        (out_dir / f"{name}.json").write_text(text, encoding="utf-8")
        print(f"[{name}] HTTP {resp.status_code} bytes={len(text)}", flush=True)
        if resp.status_code == 200:
            try:
                data = json.loads(text)
            except ValueError:
                print("  non-json:", text[:120])
                continue
            if "data" not in data:
                print("  keys:", list(data))
                continue
            inner = data["data"]
            if isinstance(inner, list) and inner and isinstance(inner[0], dict) and "dataList" in inner[0]:
                print("  pages:", inner[0].get("pageType"), "sections:",
                      [(s.get("code"), s.get("name"), len(s.get("apps") or [])) for s in inner[0]["dataList"]])
            elif isinstance(inner, dict) and "apps" in inner:
                print("  count:", inner.get("count"), "apps:", [a.get("softName") for a in inner["apps"][:8]])
                if inner["apps"]:
                    print("  sample keys:", sorted(inner["apps"][0].keys()))
            elif isinstance(inner, list):
                print("  class count:", len(inner))
                print("  classes:", [(c.get("classId"), c.get("className"), len(c.get("tags") or [])) for c in inner])
        time.sleep(0.5)
    client.close()


if __name__ == "__main__":
    sys.exit(main())
