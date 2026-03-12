"""Try to find Senukai search API by inspecting page and network."""
import requests
import re
import json

PROXY = "socks5://dkwittqq:zvbs59ktmrrn@194.39.32.164:6461"
url = "https://www.senukai.lt/paieska?q=4058075206663"
session = requests.Session()
session.proxies = {"http": PROXY, "https": PROXY}
session.headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/120.0.0.0"}
r = session.get(url, timeout=20)
text = r.text

# Next.js often embeds data in script or uses /_next/data/
# Look for JSON with product or search data
# Common: __NEXT_DATA__, window.__PRELOADED_STATE__, etc.
patterns = [
    (r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', "next_data"),
    (r'window\.__[A-Z_]+__\s*=\s*(\{.*?\});', "window_data"),
    (r'/_next/data/[^"]+', "next_data_url"),
    (r'["\']/(api|v1|v2)/[^"\']*search[^"\']*["\']', "api_search"),
]
for pat, name in patterns:
    for m in re.finditer(pat, text, re.DOTALL):
        if name == "next_data_url":
            print(name, m.group(0)[:120])
        elif name == "next_data" and m.group(1):
            try:
                data = json.loads(m.group(1))
                # Save for inspection
                with open("next_data_sample.json", "w", encoding="utf-8") as f:
                    json.dump(data, f, indent=2, ensure_ascii=False)[:5000]
                print("Saved next_data_sample.json")
                # Look for product/search in structure
                def find_keys(obj, path=""):
                    if isinstance(obj, dict):
                        for k, v in obj.items():
                            if "product" in k.lower() or "search" in k.lower() or "item" in k.lower():
                                print("  Key:", path + "." + k, type(v).__name__)
                            find_keys(v, path + "." + k)
                    elif isinstance(obj, list) and obj and path:
                        find_keys(obj[0], path + "[0]")
                find_keys(data)
            except Exception as e:
                print("Parse error:", e)
        else:
            print(name, m.group(0)[:150] if m.lastindex else m.group(0)[:150])

# Try common Kesko/Senukai API paths (they might use a CDN or backend)
for path in ["/api/search", "/api/products/search", "/search", "/paieska"]:
    try:
        r2 = session.get("https://www.senukai.lt" + path, params={"q": "4058075206663"}, timeout=10)
        if r2.status_code == 200 and ("product" in r2.text.lower() or "json" in r2.headers.get("content-type", "")):
            print("Possible API:", path, "status", r2.status_code, "len", len(r2.text))
    except Exception as e:
        pass
