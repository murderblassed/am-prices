# scraper.py v6.0 — полный сбор цен StarPets (Adopt Me!) по всем 12 вариантам петов:
# Normal, R, F, FR, N, NR, NF, NFR, M, MR, MF, MFR + все остальные категории.
# Разделение петов по pumping (default / neon / mega_neon) × rarity полностью обходит
# лимит ~10 000 офсетов API и корректно обновляет цены как вниз, так и вверх.

from datetime import datetime, timezone
import json
import os
import time
import requests

# ================= CONFIG =================
API = "https://market.apineural.com/api/v4/goods"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Content-Type": "application/json",
    "Origin": "https://starpets.gg",
    "Referer": "https://starpets.gg/",
}
LIMIT = 72
PAUSE = 1.0
STATE_FILE = "state.json"
PRICES_FILE = "prices.json"

PET_PUMPINGS = ["default", "neon", "mega_neon"]
OTHER_TYPES = ["egg", "gift", "petwear", "potion", "stroller", "toy", "transport"]
RARITIES = ["common", "uncommon", "rare", "ultra_rare", "legendary"]

SAFE_MAX_OFFSET = 9800  # страховка от лимита офсета API


def make_combos():
    """
    Для петов разбиваем на pumping × rarity (15 подмножеств, каждое < 6500 лотов —
    100% покрытие без обрезания на 9800). Для остальных категорий — type × rarity.
    """
    out = []
    for p in PET_PUMPINGS:
        for r in RARITIES:
            out.append([
                {"key": "type", "values": ["pet"]},
                {"key": "pumping", "values": [p]},
                {"key": "rarity", "values": [r]},
            ])
    for t in OTHER_TYPES:
        for r in RARITIES:
            out.append([
                {"key": "type", "values": [t]},
                {"key": "rarity", "values": [r]},
            ])
    return out


def _as_bool(val) -> bool:
    return str(val or "").strip().lower() in ("true", "1", "yes")


def build_item_key(item: dict) -> tuple[str, str, str]:
    """
    Строит точный ключ для prices.json:
      - Обычный пет / не-пет: "Shadow Dragon", "Ride Potion", "Unicorn Cycle"
      - Варианты петов: "R ...", "F ...", "FR ...", "N ...", "NR ...", "NF ...",
        "NFR ...", "M ...", "MR ...", "MF ...", "MFR ..."
    Возвращает (key, rarity, item_type).
    """
    name = (item.get("display_name") or "").strip()
    if not name:
        return "", "", ""

    feats = item.get("features") or []
    fmap = {}
    for f in feats:
        k = f.get("key")
        if k:
            fmap[k] = f.get("value")

    item_type = str(fmap.get("type") or "").strip().lower()
    rarity = str(fmap.get("rarity") or "").strip().lower()

    if item_type != "pet":
        return name, rarity, item_type

    pumping = str(fmap.get("pumping") or "default").strip().lower()
    flyable = _as_bool(fmap.get("flyable"))
    rideable = _as_bool(fmap.get("rideable"))

    prefix = ""
    if pumping in ("mega_neon", "mega"):
        prefix = "M"
    elif pumping == "neon":
        prefix = "N"
    if flyable:
        prefix += "F"
    if rideable:
        prefix += "R"

    key = f"{prefix} {name}" if prefix else name
    return key, rarity, item_type


def extract_price_rub(item: dict) -> float | None:
    """Берём актуальную min_price (или avg_price если min_price пустая)."""
    for field in ("min_price", "avg_price"):
        raw = item.get(field)
        if raw is None or raw == "":
            continue
        try:
            val = float(raw)
            if val > 0:
                return round(val, 2)
        except (TypeError, ValueError):
            continue
    return None


def save_prices(prices: dict):
    out = {
        "updated": datetime.now(timezone.utc).isoformat(),
        "currency": "rub",
        "variants": True,
        "count": len(prices),
        "prices": prices,
    }
    with open(PRICES_FILE, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False)


def save_state(combo_idx: int, next_page: int, fresh_prices: dict):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(
            {
                "combo": combo_idx,
                "next_page": next_page,
                "fresh_prices": fresh_prices,
            },
            f,
            ensure_ascii=False,
        )


def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            s = json.load(f)
        print(f"↪ state найден: комбинация #{s['combo']}, страница {s['next_page']}")
        return int(s["combo"]), int(s["next_page"]), dict(s.get("fresh_prices") or {})
    except FileNotFoundError:
        return 0, 1, {}
    except Exception as e:
        print(f"↪ state несовместим ({e}) — старт заново")
        return 0, 1, {}


def get_page(features, page):
    for attempt in range(6):
        try:
            r = requests.post(
                API,
                headers=HEADERS,
                timeout=30,
                json={
                    "game": 0,
                    "features": features,
                    "limit": LIMIT,
                    "page": page,
                    "price": {"currency": "rub"},
                    "sorting": {"field": "popularity", "direction": "desc"},
                },
            )
            if r.status_code == 429:
                w = 10 * (attempt + 1)
                print(f"  429, жду {w}с")
                time.sleep(w)
                continue
            if r.status_code == 400:
                return None
            r.raise_for_status()
            body = r.json()
            if body.get("error") or not body.get("data"):
                return None
            return body["data"]
        except requests.exceptions.HTTPError as e:
            code = e.response.status_code if e.response is not None else "?"
            w = 15 * (attempt + 1)
            print(f"  HTTP {code}, жду {w}с")
            time.sleep(w)
        except requests.exceptions.RequestException as e:
            w = 15 * (attempt + 1)
            print(f"  сеть ({type(e).__name__}), жду {w}с")
            time.sleep(w)
        except json.JSONDecodeError:
            w = 15 * (attempt + 1)
            print(f"  битый JSON, жду {w}с")
            time.sleep(w)
    return None


def process_items(items, fresh_prices: dict) -> int:
    """
    Записывает минимальную актуальную цену текущего прогона отдельно для каждого варианта
    (Normal, R, F, FR, N, NR, NF, NFR, M, MR, MF, MFR) и для всех не-петов.
    """
    updated = 0
    for it in items:
        key, rarity, _itype = build_item_key(it)
        if not key:
            continue
        p_min = extract_price_rub(it)
        if p_min is None:
            continue

        rec = fresh_prices.get(key)
        if not rec or p_min < rec["min"]:
            fresh_prices[key] = {"min": p_min, "rarity": rarity}
            updated += 1
        elif rarity and not rec.get("rarity"):
            rec["rarity"] = rarity
    return updated


def scrape():
    combo_start, page_start, fresh_prices = load_state()

    # Старый файл держим только как резерв для позиций, которых временно не было на рынке
    old_prices = {}
    try:
        with open(PRICES_FILE, encoding="utf-8") as f:
            old = json.load(f)
            if old.get("variants"):
                old_prices = dict(old.get("prices") or {})
    except Exception:
        pass

    combos = make_combos()

    for ci in range(combo_start, len(combos)):
        feats = combos[ci]
        label = "|".join(f"{f['key']}={','.join(f['values'])}" for f in feats)
        page = page_start if ci == combo_start else 1
        print(f"\n▶ Комбинация {ci + 1}/{len(combos)}: {label}")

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

            added = process_items(items, fresh_prices)
            print(f"  [{ci + 1}:{page}] +{added} (ключей в прогоне: {len(fresh_prices)})")

            if len(items) < LIMIT:
                break

            page += 1
            time.sleep(PAUSE)

            if page % 25 == 0:
                save_state(ci, page, fresh_prices)

        save_state(ci + 1, 1, fresh_prices)

    # Объединяем: свежие цены всегда перезаписывают старые (и вверх, и вниз!)
    merged = dict(old_prices)
    merged.update(fresh_prices)
    save_prices(merged)

    if os.path.exists(STATE_FILE):
        os.remove(STATE_FILE)

    print("=" * 50)
    print(f"ГОТОВО: {len(merged)} вариантов/предметов (свежих за прогон: {len(fresh_prices)})")


if __name__ == "__main__":
    scrape()
