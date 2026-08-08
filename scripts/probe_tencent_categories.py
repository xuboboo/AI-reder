import httpx
from app.collectors.tencent import TencentCollector
from app.config import get_settings

c = TencentCollector(get_settings())
with httpx.Client(timeout=20, headers={"User-Agent": "Mozilla/5.0"}) as client:
    for cat in ["c0", "c1", "c2", "c12", "c99"]:
        url = f"https://pc.qq.com/category/{cat}.html"
        html = client.get(url).text
        items, nexts = c.parse_list_page(html, url)
        print(cat, "items", len(items), "names", [i.name for i in items[:3]], "nexts", len(nexts))
    # multi-cat unique
    all_ids = set()
    for cat in range(0, 19):
        url = f"https://pc.qq.com/category/c{cat}.html"
        html = client.get(url).text
        items, _ = c.parse_list_page(html, url)
        before = len(all_ids)
        all_ids.update(i.store_item_id for i in items)
        print("accum", cat, "page", len(items), "unique_total", len(all_ids), "new", len(all_ids) - before)