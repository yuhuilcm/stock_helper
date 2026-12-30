# -*- coding: utf-8 -*-
"""临时验证脚本：测试东方财富行业归属与板块资金流接口"""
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

# 1) 股票所属行业 f127 / 地区 f128
for secid in ("1.600519", "0.000858", "1.512690", "0.159327", "116.00700"):
    q = urlencode({"secid": secid, "fltt": 2, "invt": 2, "fields": "f12,f14,f127,f128,f129"})
    try:
        data = fetch("https://push2.eastmoney.com/api/qt/stock/get?" + q).get("data") or {}
        print(secid, "->", {k: data.get(k) for k in ("f12", "f14", "f127", "f128", "f129")})
    except Exception as exc:
        print(secid, "ERROR", exc)

print("-" * 60)

# 2) 行业板块资金流排行 fs=m:90+t:2  fid=f62(今日主力净额)
q = urlencode({
    "pn": 1, "pz": 100, "po": 1, "np": 1, "fltt": 2, "invt": 2,
    "fid": "f62",
    "fs": "m:90+t:2+f:!50",
    "fields": "f12,f14,f2,f3,f62,f66,f72,f78,f84,f164,f174,f184,f204",
})
try:
    payload = fetch("https://push2.eastmoney.com/api/qt/clist/get?" + q)
    rows = (payload.get("data") or {}).get("diff") or []
    print("行业板块数量:", len(rows))
    for row in rows[:6]:
        print({k: row.get(k) for k in ("f12", "f14", "f3", "f62", "f66", "f72", "f78", "f84", "f184", "f204")})
except Exception as exc:
    print("ERROR", exc)
