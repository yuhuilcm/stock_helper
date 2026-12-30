# -*- coding: utf-8 -*-
"""验证 slist 个股所属板块接口 + 板块列表全量与名称匹配"""
import json
from urllib.parse import urlencode
from urllib.request import Request, urlopen

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0 Safari/537.36",
    "Referer": "https://quote.eastmoney.com/",
    "Accept": "application/json,text/plain,*/*",
}

def fetch(url):
    req = Request(url, headers=HEADERS)
    with urlopen(req, timeout=15) as resp:
        return json.loads(resp.read(3_000_000).decode("utf-8"))

# 1) slist: 个股所属板块
for secid in ("1.600519", "1.512690", "116.00700", "105.AAPL"):
    q = urlencode({
        "spt": 3, "secid": secid, "pn": 1, "pz": 30, "po": 1, "np": 1,
        "fltt": 2, "invt": 2, "fid": "f62",
        "fields": "f12,f13,f14,f3,f62,f66,f72,f78,f84,f184",
    })
    try:
        data = fetch("https://push2.eastmoney.com/api/qt/slist/get?" + q).get("data") or {}
        rows = data.get("diff") or []
        print(secid, "板块数:", len(rows))
        for row in rows[:5]:
            print("   ", {k: row.get(k) for k in ("f12", "f13", "f14", "f3", "f62", "f184")})
    except Exception as exc:
        print(secid, "ERROR", exc)

print("-" * 60)

# 2) 行业板块全量 + 查找“白酒”
all_rows = []
page = 1
while page <= 3:
    q = urlencode({
        "pn": page, "pz": 100, "po": 1, "np": 1, "fltt": 2, "invt": 2,
        "fid": "f62", "fs": "m:90+t:2+f:!50",
        "fields": "f12,f14,f3,f62,f184",
    })
    data = fetch("https://push2.eastmoney.com/api/qt/clist/get?" + q).get("data") or {}
    rows = data.get("diff") or []
    total = data.get("total")
    all_rows.extend(rows)
    if len(all_rows) >= (total or 0) or not rows:
        break
    page += 1
print("行业板块总数:", len(all_rows), "total字段:", total)
for row in all_rows:
    if "酒" in str(row.get("f14")) or "白" in str(row.get("f14")):
        print("   命中:", row)
