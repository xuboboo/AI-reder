from pathlib import Path
import re

js = Path("app/static/app.js").read_text(encoding="utf-8")
html = Path("app/templates/index.html").read_text(encoding="utf-8")

print("js size", len(js))
print("async def loadMonitoring", "async def loadMonitoring" in js)
print("async function loadMonitoring", "async function loadMonitoring" in js)
print("libraryOffset: 0", "libraryOffset: 0" in js)
print("close-dialog wire", "data-close-dialog" in js)
print("nav duplicate comment", "nav-item already bound" in js)
i = js.find("loadMonitoring")
print("loadMonitoring snip:", repr(js[max(0, i - 40) : i + 60]))
i2 = js.find("library: []")
print("state snip:", repr(js[i2 : i2 + 120]))
i3 = js.find("data-close-drawer")
print("wire snip:", repr(js[max(0, i3 - 180) : i3 + 80]))
print("html data-close-dialog", html.count("data-close-dialog"))
print("secret buttons", re.findall(r"<button[^>]*data-close-secret[^>]*>", html))
print("review buttons", re.findall(r"<button[^>]*data-close-review[^>]*>", html))
print("drawer buttons", re.findall(r"<button[^>]*data-close-drawer[^>]*>", html))
print("source-enable", re.findall(r"<button[^>]*id=\"source-enable\"[^>]*>", html))
print("cancel sample", re.findall(r"<button[^>]*value=\"cancel\"[^>]*>", html)[:3])