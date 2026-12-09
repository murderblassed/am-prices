# scraper.py v5.1 — сбор через фильтры (обход бага 10k офсетов)
import json
import time
import os
import requests
from datetime import datetime, timezone

# ================= CONFIG =================
API = "https://market.apineural.com/api/v4/goods"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36 Edg/158.0.0.0",
    "Content-Type": "application/json",
    "Origin": "https://starpets.gg",
    "Referer": "https://starpets.gg/",
}
LIMIT = 72
PAUSE = 1.2
STATE_FILE = "state.json"
PRICES_FILE = "prices.json"

TYPES   = ["pet", "egg", "gift", "petwear", "potion", "stroller", "toy", "transport"]
RARITYS = ["common", "uncommon", "rare", "ultra_rare", "legendary"]
EXCLUDE_TYPES = set()

SAFE_MAX_OFFSET = 9800   # страховка от бага ~10000 офсета


def make_combos():
    """Каждая комбинация type × rarity = отдельное маленькое подмножество."""
    out = []
    for t in TYPES:
        for r in RARITYS:
            out.append([
                {"key": "type",   "values": [t]},
                {"key": "rarity", "values": [r]},
            ])
    return out


def save_state(combo_idx, next_page, seen, types):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump({"combo": combo_idx, "next_page": next_page,
                   "seen": list(seen), "types": sorted(types)}, f, ensure_ascii=False)


def load_state():
    try:
        s = json.load(open(STATE_FILE, encoding="utf-8"))
        print(f"↪ state найден: комбинация #{s['combo']}, страница {s['next_page']}")
        return int(s["combo"]), int(s["next_page"]), set(s.get("seen", [])), set(s.get("types", []))
    except FileNotFoundError:
        print("↪ state нет — старт с первой комбинации")
        return 0, 1, set(), set()
    except Exception as e:
        print(f"↪ state несовместим ({e}) — старт с первой комбинации")
        return 0, 1, set(), set()


def save_prices(prices):
    out = {
        "updated": datetime.now(timezone.utc).isoformat(),
        "currency": "rub",
        "count": len(prices),
        "prices": prices,
    }
    with open(PRICES_FILE, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False)


def get_page(features, page):
    for attempt in range(6):
        try:
            r = requests.post(API, headers=HEADERS, timeout=30, json={
                "game": 0,
                "features": features,
                "limit": LIMIT,
                "page": page,
                "price": {"currency": "rub"},
                "sorting": {"field": "popularity", "direction": "desc"},
            })
            if r.status_code == 429:
                w = 10 * (attempt + 1); print(f"  429, жду {w}с"); time.sleep(w); continue
            if r.status_code == 400:
                return None
            r.raise_for_status()
            body = r.json()
            if body.get("error") or not body.get("data"):
                return None
            return body["data"]
        except requests.exceptions.HTTPError as e:
            code = e.response.status_code if e.response is not None else "?"
            w = 15 * (attempt + 1); print(f"  HTTP {code}, жду {w}с"); time.sleep(w)
        except requests.exceptions.RequestException as e:
            w = 15 * (attempt + 1); print(f"  сеть ({type(e).__name__}), жду {w}с"); time.sleep(w)
        except json.JSONDecodeError:
            w = 15 * (attempt + 1); print(f"  битый JSON, жду {w}с"); time.sleep(w)
    return None


def process_items(items, prices, seen, found_types):
    added = 0
    for it in items:
        gid = it.get("good_id") or it.get("id")
        if gid in seen:
            continue
        seen.add(gid)

        feats = it.get("features", []) or []
        ftypes = {f.get("value") for f in feats if f.get("key") == "type"}
        found_types |= ftypes
        if ftypes & EXCLUDE_TYPES:
            continue

        rarity = ""
        for f in feats:
            if f.get("key") == "rarity":
                rarity = f.get("value", ""); break

        name = (it.get("display_name") or "").strip()
        if not name:
            continue
        try:
            p_min = float(it.get("min_price"))
        except (TypeError, ValueError):
            continue

        rec = prices.get(name)
        if not rec or p_min < rec["min"]:
            prices[name] = {"min": p_min, "rarity": rarity}
        elif rarity and not rec.get("rarity"):
            rec["rarity"] = rarity
        added += 1
    return added


def scrape():
    combo_start, page_start, seen, found_types = load_state()

    prices = {}
    try:
        old = json.load(open(PRICES_FILE, encoding="utf-8"))
        prices = old.get("prices", {})
        print(f"↪ prices.json найден ({len(prices)} имён)")
    except FileNotFoundError:
        pass

    combos = make_combos()
    total_added = 0

    for ci in range(combo_start, len(combos)):
        feats = combos[ci]                      # ← теперь это список фильтров
        label = "|".join(f"{f['key']}={','.join(f['values'])}" for f in feats)
        page = page_start if ci == combo_start else 1
        print(f"\n▶ Комбинация {ci+1}/{len(combos)}: {label}")

        subset_total = None
        while True:
            if (page - 1) * LIMIT >= SAFE_MAX_OFFSET:
                print(f"  офсет-потолок достигнут на стр.{page}, завершаю подмножество")
                break

            data = get_page(feats, page)
            items = (data or {}).get("items", [])
            if not items:
                break
            if subset_total is None and data.get("total"):
                subset_total = int(data["total"])
                need_pages = (subset_total + LIMIT - 1) // LIMIT
                print(f"  в подмножестве {subset_total} лотов (~{need_pages} стр.)")

            added = process_items(items, prices, seen, found_types)
            total_added += added
            print(f"  [{ci+1}:{page}] +{added} (имён всего: {len(prices)})")

            page += 1
            time.sleep(PAUSE)

            if page % 25 == 0:
                save_prices(prices)
                save_state(ci, page, seen, found_types)
                print("   ↳ автосейв")

        save_prices(prices)
        save_state(ci + 1, 1, seen, found_types)

    if os.path.exists(STATE_FILE):
        os.remove(STATE_FILE)
    save_prices(prices)
    print("=" * 45)
    print(f"ГОТОВО: {len(prices)} предметов, новых за прогон: {total_added}")
    print("Типы:", sorted(found_types))


if __name__ == "__main__":
    scrape()
