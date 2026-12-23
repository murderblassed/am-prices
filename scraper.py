# scraper.py v6.1 — полный сбор цен StarPets (Adopt Me!) по всем 12 вариантам петов:
# Normal, R, F, FR, N, NR, NF, NFR, M, MR, MF, MFR + все остальные категории.
# Исправления v6.1:
#   - PAUSE = 1.65s (ниже лимита ~40 req/min, без штормов 429)
#   - Умная обработка 429 (учитывает Retry-After, не бросает комбинацию на 1-й ошибке)
#   - Повторный прогон пропущенных/пустых комбинаций в конце + проверка покрытия 5×3
#   - Старый prices.json сохраняется как фоллбек только для ключей, не встреченных в прогоне

from datetime import datetime, timezone
import json
import os
import random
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
PAUSE = 1.65          # Безопасный темп под лимиты API (~35 req/min)
COMBO_PAUSE = 2.5     # Короткая передышка между комбинациями
STATE_FILE = "state.json"
PRICES_FILE = "prices.json"

PET_PUMPINGS = ["default", "neon", "mega_neon"]
OTHER_TYPES = ["egg", "gift", "petwear", "potion", "stroller", "toy", "transport"]
RARITIES = ["common", "uncommon", "rare", "ultra_rare", "legendary"]

SAFE_MAX_OFFSET = 9800  # страховка от лимита офсета API


def make_combos():
    """
    Для петов: pumping (default / neon / mega_neon) × rarity (15 подмножеств, каждое < 6500 лотов).
    Для остальных категорий: type × rarity.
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


def save_state(combo_idx: int, next_page: int, fresh_prices: dict, failed_combos: list[int]):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(
            {
                "combo": combo_idx,
                "next_page": next_page,
                "fresh_prices": fresh_prices,
                "failed_combos": failed_combos,
            },
            f,
            ensure_ascii=False,
        )


def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            s = json.load(f)
        print(f"↪ state найден: комбинация #{s['combo']}, страница {s['next_page']}")
        return (
            int(s["combo"]),
            int(s["next_page"]),
            dict(s.get("fresh_prices") or {}),
            list(s.get("failed_combos") or []),
        )
    except FileNotFoundError:
        return 0, 1, {}, []
    except Exception as e:
        print(f"↪ state несовместим ({e}) — старт заново")
        return 0, 1, {}, []


def get_page(session: requests.Session, features, page) -> tuple[dict | None, str]:
    """
    Возвращает (data_dict_or_None, status):
      status == "ok"   -> страница получена
      status == "end"  -> штатный конец пагинации (400 / пустой список)
      status == "fail" -> ошибка сети / исчерпаны ретраи 429 (комбинацию нужно повторить!)
    """
    for attempt in range(10):
        try:
            r = session.post(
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
                ra = r.headers.get("Retry-After")
                try:
                    w = max(15.0, float(ra)) if ra else min(90.0, 15.0 * (attempt + 1))
                except ValueError:
                    w = min(90.0, 15.0 * (attempt + 1))
                print(f"  429 (попытка {attempt + 1}/10), жду {w:.0f}с")
                time.sleep(w + random.uniform(0.5, 2.0))
                continue
            if r.status_code == 400:
                return None, "end"
            r.raise_for_status()
            body = r.json()
            if body.get("error") or not body.get("data"):
                return None, "end"
            return body["data"], "ok"
        except requests.exceptions.HTTPError as e:
            code = e.response.status_code if e.response is not None else "?"
            w = min(60.0, 10.0 * (attempt + 1))
            print(f"  HTTP {code} (попытка {attempt + 1}/10), жду {w:.0f}с")
            time.sleep(w)
        except requests.exceptions.RequestException as e:
            w = min(60.0, 10.0 * (attempt + 1))
            print(f"  сеть ({type(e).__name__}, попытка {attempt + 1}/10), жду {w:.0f}с")
            time.sleep(w)
        except json.JSONDecodeError:
            w = min(45.0, 10.0 * (attempt + 1))
            print(f"  битый JSON (попытка {attempt + 1}/10), жду {w:.0f}с")
            time.sleep(w)
    return None, "fail"


def process_items(items, fresh_prices: dict) -> int:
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


def run_combo(session: requests.Session, ci: int, total_combos: int, feats, page_start: int, fresh_prices: dict) -> bool:
    label = "|".join(f"{f['key']}={','.join(f['values'])}" for f in feats)
    page = page_start
    print(f"\n▶ Комбинация {ci + 1}/{total_combos}: {label}")

    subset_total = None
    had_failure = False
    while True:
        if (page - 1) * LIMIT >= SAFE_MAX_OFFSET:
            print(f"  офсет-потолок достигнут на стр.{page}, завершаю подмножество")
            break

        data, status = get_page(session, feats, page)
        if status == "fail":
            print(f"  ⚠ Ошибка на стр.{page} ({label}) — помечаю на повторный прогон")
            had_failure = True
            break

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
        time.sleep(PAUSE + random.uniform(0.0, 0.25))

        if page % 25 == 0:
            save_state(ci, page, fresh_prices, [])

    return not had_failure


def print_coverage(prices: dict):
    print("\n--- Покрытие петов (5 редкостей × 3 тира) ---")
    for rar in RARITIES:
        c_r = sum(1 for k, v in prices.items() if v.get("rarity") == rar and k.startswith(("R ", "F ", "FR ")))
        c_n = sum(1 for k, v in prices.items() if v.get("rarity") == rar and k.startswith(("N ", "NR ", "NF ", "NFR ")))
        c_m = sum(1 for k, v in prices.items() if v.get("rarity") == rar and k.startswith(("M ", "MR ", "MF ", "MFR ")))
        print(f"  {rar:11s} -> default(R/F/FR)={c_r:4d}  neon={c_n:4d}  mega={c_m:4d}")


def scrape():
    combo_start, page_start, fresh_prices, failed_combos = load_state()

    old_prices = {}
    try:
        with open(PRICES_FILE, encoding="utf-8") as f:
            old = json.load(f)
            if old.get("variants"):
                old_prices = dict(old.get("prices") or {})
    except Exception:
        pass

    combos = make_combos()
    session = requests.Session()

    for ci in range(combo_start, len(combos)):
        p_start = page_start if ci == combo_start else 1
        ok = run_combo(session, ci, len(combos), combos[ci], p_start, fresh_prices)
        if not ok and ci not in failed_combos:
            failed_combos.append(ci)
        save_state(ci + 1, 1, fresh_prices, failed_combos)
        time.sleep(COMBO_PAUSE)

    # Повторный прогон всех комбинаций, на которых был 429/сбой сети
    if failed_combos:
        print(f"\n↻ Повторный прогон {len(failed_combos)} упавших комбинаций (пауза 30с)...")
        time.sleep(30)
        for ci in list(failed_combos):
            ok = run_combo(session, ci, len(combos), combos[ci], 1, fresh_prices)
            if ok:
                failed_combos.remove(ci)
            time.sleep(COMBO_PAUSE)

    merged = dict(old_prices)
    merged.update(fresh_prices)
    save_prices(merged)

    if os.path.exists(STATE_FILE):
        os.remove(STATE_FILE)

    print("=" * 50)
    print(f"ГОТОВО: {len(merged)} вариантов/предметов (свежих за прогон: {len(fresh_prices)}, ошибок: {len(failed_combos)})")
    print_coverage(merged)


if __name__ == "__main__":
    scrape()
