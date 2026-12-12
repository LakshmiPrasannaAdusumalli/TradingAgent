import os
from dotenv import load_dotenv

load_dotenv()

_DATA_DIR = os.environ.get("DATA_DIR", os.path.dirname(os.path.abspath(__file__)))


class Config:
    # Dhan credentials — refresh access token daily from Dhan Console → Apps
    DHAN_CLIENT_ID:    str = os.getenv("DHAN_CLIENT_ID",    "")
    DHAN_ACCESS_TOKEN: str = os.getenv("DHAN_ACCESS_TOKEN", "")

    # Token override file (written by /api/update_token so restarts keep the fresh token)
    _override = os.path.join(_DATA_DIR, "token_override.txt")
    if os.path.exists(_override):
        try:
            with open(_override) as _f:
                _tok = _f.read().strip()
            if _tok:
                DHAN_ACCESS_TOKEN = _tok
        except Exception:
            pass

    # Paper trading — set PAPER_TRADE=true in .env to simulate without real orders
    PAPER_TRADE: bool = os.getenv("PAPER_TRADE", "false").lower() == "true"

    # Trading parameters
    NIFTY_STRIKE_GAP: int   = 50
    POLL_INTERVAL:    int   = 60
    MARKET_OPEN_H:    int   = 9
    MARKET_OPEN_M:    int   = 15
    MARKET_CLOSE_H:   int   = 15
    MARKET_CLOSE_M:   int   = 30
