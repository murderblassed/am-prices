"""Standalone StarPets MM2 RUB price scraper for GitHub Actions -> mm2_prices.json."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import math
from pathlib import Path
import time
import urllib.error
import urllib.request

MARKET_URL = "https://mm2-market.apineural.com/api/v2/store/items/all"
OUT_FILE = Path(__file__).resolve().parent / "mm2_prices.json"
AMOUNT = 72
PAUSE_SEC = 0.45


def scrape_mm2_prices() -> dict:
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
        "Origin": "https://starpets.gg",
        "Referer": "https://starpets.gg/",
    }
    prices: dict = {}
    total_pages = 1
    page = 1

    while page <= total_pages and page <= 40:
        body = json.dumps(
            {
                "amount": AMOUNT,
                "currency": "rub",
                "filter": {"types": [{"type": "weapon"}, {"type": "pet"}]},
                "page": page,
                "sort": {"popularity": "desc"},
            }
        ).encode("utf-8")

        data = None
        for attempt in range(6):
            try:
                req = urllib.request.Request(MARKET_URL, data=body, headers=headers, method="POST")
                with urllib.request.urlopen(req, timeout=20) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                break
            except urllib.error.HTTPError as exc:
                if exc.code == 429:
                    wait_s = float(exc.headers.get("Retry-After") or (2.0 * (attempt + 1)))
                    print(f"[mm2] 429 on page {page}, sleeping {wait_s:.1f}s...", flush=True)
                    time.sleep(min(wait_s, 15.0))
                    continue
                raise
            except Exception as exc:
                print(f"[mm2] retry {attempt + 1} page {page}: {exc}", flush=True)
                time.sleep(1.5 * (attempt + 1))

        if not isinstance(data, dict):
            raise RuntimeError(f"Failed to fetch page {page}")

        if page == 1:
            total_count = int(data.get("count") or 0)
            if total_count > 0:
                total_pages = max(1, math.ceil(total_count / AMOUNT))
            print(f"[mm2] total={total_count}, pages={total_pages}", flush=True)

        items = data.get("items") or []
        if not items:
            break

        for it in items:
            real_name = str(it.get("realName") or it.get("name") or "").strip()
            if not real_name:
                continue
            p_val = float(it.get("price") or 0) if isinstance(it.get("price"), (int, float)) else 0.0
            a_val = float(it.get("avgPrice") or 0) if isinstance(it.get("avgPrice"), (int, float)) else 0.0
            eff = p_val or a_val
            if eff <= 0:
                continue
            prev = prices.get(real_name)
            if prev is None or eff < float(prev["min"]):
                prices[real_name] = {
                    "min": round(eff, 2),
                    "avg": round(a_val or eff, 2),
                    "name": str(it.get("name") or real_name).strip(),
                    "type": str(it.get("type") or "weapon"),
                    "rare": str(it.get("rare") or ""),
                    "chroma": bool(it.get("chroma")),
                }

        page += 1
        if page <= total_pages:
            time.sleep(PAUSE_SEC)

    return {
        "updated": datetime.now(timezone.utc).isoformat(),
        "currency": "rub",
        "game": "mm2",
        "count": len(prices),
        "prices": prices,
    }


def main() -> int:
    payload = scrape_mm2_prices()
    OUT_FILE.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[mm2] saved {payload['count']} items to {OUT_FILE}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
