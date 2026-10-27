"""Live /soft verification against a running server (default 127.0.0.1:8000).

Reads admin credentials from .env at runtime (never prints them); creates no
persistent state. Exit code 0 = all critical checks passed.

Usage: .venv/Scripts/python.exe scripts/verify_soft_prefix.py
"""
from __future__ import annotations

import re
import sys
import time
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import httpx
from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[1]
BASE = "http://127.0.0.1:8000"
PREFIX = "/soft"

env = dotenv_values(ROOT / ".env")
ADMIN_EMAIL = env.get("BOOTSTRAP_ADMIN_EMAIL", "")
ADMIN_PASSWORD = env.get("BOOTSTRAP_ADMIN_PASSWORD", "")
assert ADMIN_EMAIL and ADMIN_PASSWORD, ".env missing bootstrap admin credentials"

results: list[tuple[str, str, str]] = []  # (status, name, detail)


def record(status: str, name: str, detail: str = "") -> None:
    results.append((status, name, detail))
    mark = {"PASS": "[PASS]", "FAIL": "[FAIL]", "INFO": "[INFO]"}[status]
    print(f"{mark} {name}" + (f" :: {detail}" if detail else ""))


def expect(name: str, cond: bool, detail: str = "") -> bool:
    record("PASS" if cond else "FAIL", name, detail if not cond else "")
    return cond


class Links(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.links: set[str] = set()

    def handle_starttag(self, tag, attrs):
        for k, v in attrs:
            if k in ("href", "src") and v and not v.startswith(("#", "data:", "mailto:", "javascript:")):
                self.links.add(v)


def main() -> int:
    c = httpx.Client(base_url=BASE, timeout=20, follow_redirects=False)

    # ---------- A. entry & pages ----------
    r = c.get(PREFIX)
    expect("A1 /soft 307 -> /soft/", r.status_code == 307 and r.headers.get("location") == PREFIX + "/", f"{r.status_code} {r.headers.get('location')}")
    r = c.get(PREFIX + "?x=1")
    expect("A2 /soft?x=1 keeps query", r.status_code == 307 and r.headers.get("location") == PREFIX + "/?x=1", str(r.headers.get("location")))
    r = c.get(PREFIX + "/")
    expect("A3 /soft/ anon -> 302 /soft/login", r.status_code == 302 and r.headers.get("location") == PREFIX + "/login", f"{r.status_code} {r.headers.get('location')}")
    r = c.get(PREFIX + "/login")
    login_html = r.text
    expect("A4 /soft/login 200", r.status_code == 200)
    expect("A5 login meta app-root=/soft", 'content="/soft"' in login_html)
    expect("A6 login assets prefixed", 'src="/soft/static/login.js"' in login_html and 'href="/soft/static/styles.css"' in login_html)
    expect("A7 login no bare /static refs", not re.search(r'(?:href|src)="(?:/static/|/api/|/docs)', login_html))
    for asset in ("/static/login.js", "/static/styles.css", "/static/theme-init.js"):
        r = c.get(PREFIX + asset)
        expect(f"A8 GET {asset}", r.status_code == 200, str(r.status_code))
    r = c.get(PREFIX + "/favicon.ico")
    expect("A9 /soft/favicon.ico", r.status_code == 200)
    for legacy in ("/", "/login", "/static/app.js", "/docs", "/openapi.json"):
        r = c.get(legacy)
        expect(f"A10 legacy {legacy} -> 404", r.status_code == 404, str(r.status_code))

    # ---------- B. auth & cookies ----------
    r = c.post(PREFIX + "/api/v1/auth/login", json={"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD})
    ok = expect("B1 login 200", r.status_code == 200, f"{r.status_code} {r.text[:200]}")
    if not ok:
        return finish()
    set_cookies = r.headers.get_list("set-cookie")
    access = [ck for ck in set_cookies if ck.startswith("radar_access=")]
    csrf_ck = [ck for ck in set_cookies if ck.startswith("radar_csrf=")]
    expect("B2 access cookie Path=/soft HttpOnly", bool(access) and "Path=/soft" in access[0] and "HttpOnly" in access[0], "; ".join(access))
    expect("B3 csrf cookie Path=/soft", bool(csrf_ck) and "Path=/soft" in csrf_ck[0], "; ".join(csrf_ck))
    csrf = r.json().get("csrf_token", "")
    expect("B4 csrf token in body", bool(csrf))
    headers = {"X-CSRF-Token": csrf}
    r = c.get(PREFIX + "/api/v1/auth/me")
    expect("B5 /auth/me 200 with cookie", r.status_code == 200, f"{r.status_code}")
    csrf = r.json().get("csrf_token", csrf)  # /auth/me rotates the CSRF token
    headers = {"X-CSRF-Token": csrf}
    r = c.get(PREFIX + "/")
    index_html = r.text
    expect("B6 /soft/ with cookie 200", r.status_code == 200)
    expect("B7 index assets prefixed", 'src="/soft/static/app.js' in index_html and 'href="/soft/static/styles.css?v=' in index_html)
    expect("B8 index meta app-root=/soft", 'content="/soft"' in index_html)
    expect("B9 index links/docs prefixed", "/soft/docs" in index_html and "/soft/openapi.json" in index_html and "/soft/static/api-guide.html" in index_html)
    # CSRF enforcement
    r = c.post(PREFIX + "/api/v1/auth/logout")
    expect("B10 logout w/o CSRF -> 403", r.status_code == 403, str(r.status_code))
    r = c.get(PREFIX + "/api/v1/dashboard/stats")
    expect("B11 auth me still valid after 403", r.status_code == 200)

    # ---------- C. internal API ----------
    internals = [
        "/api/v1/dashboard/stats",
        "/api/v1/events?limit=1",
        "/api/v1/listings?limit=1",
        "/api/v1/library/stats",
        "/api/v1/sources",
        "/api/v1/tasks/summary",
        "/api/v1/quality/summary",
        "/api/v1/notifications?limit=1",
        "/api/v1/channels",
        "/api/v1/team",
        "/api/v1/api-keys",
        "/api/v1/system/config",
        "/api/v1/audit-logs?limit=1",
        "/api/v1/ready",
        "/api/v1/health",
    ]
    for path in internals:
        r = c.get(PREFIX + path, headers=headers)
        expect(f"C1 GET {path}", r.status_code == 200, f"{r.status_code} {r.text[:150]}")
    r = c.get(PREFIX + "/api/v1/dashboard/stats")
    expect("C2 private API Cache-Control no-store", r.headers.get("cache-control") == "no-store", str(r.headers.get("cache-control")))
    r = c.get(PREFIX + "/api/v1/system/config", headers=headers)
    if r.status_code == 200:
        dbu = r.json().get("dashboard_base_url", "")
        expect("C3 dashboard_base_url=/soft suffix", dbu.rstrip("/").endswith("/soft"), dbu)
    # paging/listing content sanity: events body is an object with items
    r = c.get(PREFIX + "/api/v1/events?limit=1", headers=headers)
    body = r.json() if r.status_code == 200 else {}
    record("INFO", "C4 events payload keys", ",".join(str(k) for k in list(body)[:6]))

    # ---------- D. open API & Swagger ----------
    r = c.get(PREFIX + "/api/v1/ping")
    expect("D1 /soft ping 200", r.status_code == 200)
    r = c.get(PREFIX + "/openapi.json")
    schema = r.json() if r.status_code == 200 else {}
    servers = schema.get("servers", [])
    expect("D2 openapi servers ['/soft']", {"url": PREFIX} in servers, str(servers))
    paths = list(schema.get("paths", {}))
    expect("D3 openapi only open paths", bool(paths) and all(p.startswith("/api/v1/open") or p == "/api/v1/ping" for p in paths), f"{len(paths)} paths")
    expect("D4 openapi hides internal surface", "/api/v1/dashboard/stats" not in paths and "/api/v1/auth/login" not in paths)
    r = c.get(PREFIX + "/docs")
    docs_html = r.text
    expect("D5 /soft/docs 200 + openapi url", r.status_code == 200 and f'data-openapi-url="{PREFIX}/openapi.json"' in docs_html)
    expect("D6 docs vendor assets prefixed", f'{PREFIX}/static/vendor/swagger-ui/swagger-ui.css' in docs_html and f'{PREFIX}/static/swagger-init.js' in docs_html)
    for asset in ("/static/vendor/swagger-ui/swagger-ui.css", "/static/vendor/swagger-ui/swagger-ui-bundle.js", "/static/swagger-init.js"):
        r = c.get(PREFIX + asset)
        expect(f"D7 GET {asset}", r.status_code == 200, str(r.status_code))
    # open surface probes
    r = c.get(PREFIX + "/api/v1/open/capabilities")
    expect("D8 open capabilities key-gated (401 anon)", r.status_code == 401, str(r.status_code))
    r = c.get(PREFIX + "/api/v1/open/listings?limit=1")
    expect("D9 open listings no key -> 401 envelope", r.status_code == 401 and isinstance(r.json().get("detail"), dict), f"{r.status_code} {r.text[:120]}")
    r = c.get(PREFIX + "/api/v1/open/nonexistent")
    expect("D10 open unknown route envelope", r.status_code == 404)
    # live open key lifecycle: create via internal API, use, then delete
    key_created = False
    key_id = None
    try:
        r = c.post(PREFIX + "/api/v1/api-keys", headers=headers, json={
            "name": f"audit-soft-live-{int(time.time())}", "scopes": ["catalog:read"], "rate_limit_per_hour": 60,
        })
        if r.status_code in (200, 201):
            data = r.json()
            key_id = data.get("id")
            open_key = data.get("key") or data.get("plain_key") or data.get("secret")
            if open_key:
                key_created = True
                h = {"Authorization": f"Bearer {open_key}"}
                r = c.get(PREFIX + "/api/v1/open/listings?limit=1", headers=h)
                expect("D11 open listings with key 200", r.status_code == 200, f"{r.status_code} {r.text[:150]}")
                r = c.get(PREFIX + "/api/v1/open/meta", headers=h)
                expect("D12 open meta with key 200", r.status_code == 200, str(r.status_code))
                r = c.get(PREFIX + "/api/v1/open/listings?limit=1", headers=h)
                expect("D13 open response rate headers", any(k.lower().startswith("x-ratelimit") or k.lower() in ("ratelimit-limit", "ratelimit-remaining") for k in r.headers.keys()), str([k for k in r.headers.keys() if 'rate' in k.lower()]))
            else:
                record("INFO", "D11 key create response fields", ",".join(data.keys()))
        else:
            record("INFO", "D11 key create skipped", f"{r.status_code} {r.text[:150]}")
    finally:
        if key_id:
            r = c.delete(PREFIX + f"/api/v1/api-keys/{key_id}", headers=headers)
            record("INFO", "D14 test key deleted", str(r.status_code))

    # ---------- E. downloads & docs assets ----------
    for asset in ("/static/api-examples/radar_sync.py", "/static/api-examples/radar_query.mjs", "/static/api-examples/radar_business.py"):
        r = c.get(PREFIX + asset)
        expect(f"E1 GET {asset}", r.status_code == 200, str(r.status_code))
    r = c.get(PREFIX + "/api/v1/library/import-template.xlsx", headers=headers)
    expect("E2 import template xlsx", r.status_code == 200 and "spreadsheet" in r.headers.get("content-type", ""), f"{r.status_code} {r.headers.get('content-type')}")
    r = c.get(PREFIX + "/static/api-guide.html")
    guide = r.text
    expect("E3 api-guide.html 200", r.status_code == 200)
    parser = Links(); parser.feed(guide)
    bad = []
    for link in sorted(parser.links):
        target = urlsplit(urljoin(BASE + PREFIX + "/static/api-guide.html", link))
        if target.netloc == urlsplit(BASE).netloc and target.path.startswith(PREFIX):
            rr = c.get(target.path + (("?" + target.query) if target.query else ""))
            if rr.status_code not in (200, 304):
                bad.append((target.path, rr.status_code))
    expect("E4 api-guide.html assets all 200", not bad, str(bad))
    for asset in ("/static/api-live-examples.json", "/static/api-guide.md", "/static/api-extended-reference.md", "/static/api-business-operations.md"):
        r = c.get(PREFIX + asset)
        expect(f"E5 GET {asset}", r.status_code == 200, str(r.status_code))
    # whole-page link sweep on index + login + docs
    bad = []
    for page_path, body in ((PREFIX + "/", index_html), (PREFIX + "/login", login_html), (PREFIX + "/docs", docs_html)):
        parser = Links(); parser.feed(body)
        for link in parser.links:
            target = urlsplit(urljoin(BASE + page_path, link))
            if target.netloc == urlsplit(BASE).netloc and target.path.startswith(PREFIX):
                rr = c.get(target.path + (("?" + target.query) if target.query else ""))
                if rr.status_code not in (200, 304):
                    bad.append((page_path, target.path, rr.status_code))
    expect("E6 all page links 200/304", not bad, str(bad[:8]))

    # ---------- F. notification link config ----------
    dbu = (env.get("DASHBOARD_BASE_URL") or "").rstrip("/")
    # .env may omit DASHBOARD_BASE_URL; config default is already http://127.0.0.1:8000/soft
    if not dbu:
        r = c.get(PREFIX + "/api/v1/system/config", headers=headers)
        dbu = (r.json() or {}).get("dashboard_base_url", "") if r.status_code == 200 else ""
    expect("F1 dashboard_base_url endswith /soft", dbu.rstrip("/").endswith(PREFIX), dbu)
    r = c.get(PREFIX + "/?event=1")
    expect("F2 /soft/?event=1 serves dashboard", r.status_code == 200 and "app.js" in r.text, str(r.status_code))
    r = c.get(PREFIX + "/api/v1/email-report/settings", headers=headers)
    expect("F3 email-report settings endpoint", r.status_code == 200, str(r.status_code))

    # ---------- G. headers, gzip, misc ----------
    r = c.get(PREFIX + "/", headers={"Accept-Encoding": "gzip"})
    expect("G1 gzip applied", r.headers.get("content-encoding") == "gzip", str(r.headers.get("content-encoding")))
    expect("G2 CSP header", "default-src 'self'" in r.headers.get("content-security-policy", ""))
    expect("G3 X-Frame-Options DENY", r.headers.get("x-frame-options") == "DENY")
    expect("G4 X-Request-ID present", bool(r.headers.get("x-request-id")))
    r = c.get(PREFIX + "/api/v1/dashboard/stats", headers=headers)
    expect("G5 private API no-store", r.headers.get("cache-control") == "no-store")
    r = c.head(PREFIX + "/")
    expect("G6 HEAD /soft/ 200/302 (not 405)", r.status_code in (200, 302), str(r.status_code))
    r = c.get(PREFIX + "/metrics")
    expect("G7 /soft/metrics guarded", r.status_code in (401, 404), str(r.status_code))
    r = c.get(PREFIX + "/api/v1/ping/")
    record("INFO", "G8 ping trailing slash", f"{r.status_code} loc={r.headers.get('location')}")
    r = c.get(PREFIX + "/static/../config.py")
    expect("G9 static traversal blocked", r.status_code == 404, str(r.status_code))
    r = c.get("/SOFT/api/v1/ping")
    expect("G10 case-sensitive mount", r.status_code == 404, str(r.status_code))

    return finish()


def finish() -> int:
    failed = [x for x in results if x[0] == "FAIL"]
    infos = [x for x in results if x[0] == "INFO"]
    print(f"\n=== {len(results) - len(failed) - len(infos)} passed, {len(failed)} failed, {len(infos)} info ===")
    for _, name, detail in failed:
        print("FAILED:", name, "::", detail)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
