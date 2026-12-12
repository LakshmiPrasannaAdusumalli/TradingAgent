"""Quick API diagnostic — run with: python test_api.py"""
import httpx, json, time, sys, os
sys.path.insert(0, os.path.dirname(__file__))
from dotenv import load_dotenv
load_dotenv()

TOKEN     = os.getenv("DHAN_ACCESS_TOKEN", "")
CLIENT_ID = os.getenv("DHAN_CLIENT_ID", "")
BASE      = "https://api.dhan.co/v2"
HEADERS   = {"access-token": TOKEN, "client-id": CLIENT_ID,
             "Content-Type": "application/json", "Accept": "application/json"}

def post(path, body):
    r = httpx.post(f"{BASE}{path}", json=body, headers=HEADERS, timeout=15)
    return r.status_code, r.json() if r.headers.get("content-type","").startswith("application/json") else r.text

print(f"Client ID : {CLIENT_ID}\nToken     : {TOKEN[:40]}...\n")

# --- 1. Option chain Dec 15 (nearest active expiry)
print("--- Option chain 2026-12-15 ---")
sc, body = post("/optionchain", {
    "UnderlyingScrip": 13, "UnderlyingSeg": "IDX_I", "Expiry": "2026-12-15"
})
if sc == 200 and isinstance(body, dict):
    raw = body.get("data", {}) or {}
    spot = raw.get("last_price", 0)
    oc   = raw.get("oc", {})
    print(f"  Spot: {spot}  Strikes: {len(oc)}")
    # Show ATM +/- 2 strikes
    strikes = sorted(float(k) for k in oc)
    atm = round(spot / 50) * 50 if spot else 0
    near = [s for s in strikes if abs(s - atm) <= 100][:6]
    for s in near:
        leg = oc.get(f"{s:.6f}") or oc.get(str(s)) or {}
        ce = leg.get("ce", {}); pe = leg.get("pe", {})
        ce_oi = ce.get("oi") or ce.get("previous_oi", 0)
        pe_oi = pe.get("oi") or pe.get("previous_oi", 0)
        print(f"  {int(s):6d}  CE ltp={ce.get('last_price',0):7.2f} oi={ce_oi/100000:.1f}L  "
              f"PE ltp={pe.get('last_price',0):7.2f} oi={pe_oi/100000:.1f}L")
else:
    print(f"  Status: {sc}  {str(body)[:300]}")
