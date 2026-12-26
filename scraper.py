# scraper.py v7.0 — анти-накруточный сбор цен StarPets (Adopt Me!) по всем 12 вариантам петов:
# Normal, R, F, FR, N, NR, NF, NFR, M, MR, MF, MFR + все остальные категории.
#
# Защита от фейковых/накрученных цен (v7.0):
#   1. Сравнивает текущую min_price с реальной аналитикой продаж StarPets (avg_price + week_sales):
#      - Если min_price <= avg_price * 1.25 -> берёт честный min_price.
#      - Если min_price > avg_price * 1.25 (накрутка/перелив) -> откатывается на avg_price.
#   2. Если у лота 0 продаж за неделю (avg_price == 0, week_sales == 0):
#      - Не-легендарный / не-неон / не-мега мусор выше потолка редкости (common>10₽, uncommon>18₽,
#        rare>30₽, ultra_rare>60₽) отбрасывается (убивает фейковые очки за 735₽ и Bandicoot за 16к₽).
#   3. Кросс-вариантная проверка 12 версий одного пета:
#      - Если у F/R/FR варианта <= 3 продаж за неделю и цена аномально оторвана от базы/соседей
#        (например F Sea Skeleton Panda за 65 625₽ при базе 5₽) — режется до реальной планки.
#   4. При успешном прогоне старые протухшие ключи (вроде исчезнувших фейков) НЕ переносятся.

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

# Максимальная допустимая цена для лота с 0 продаж (avg_price == 0, week_sales == 0)
# среди обычных (не legendary, не neon/mega) предметов — всё выше считается фейком/переливом.
ZERO_SALES_CAP_BY_RARITY = {
    "common": 10.0,
    "uncommon": 18.0,
    "rare": 30.0,
    "ultra_rare": 60.0,
}

# Допустимое превышение min_price над avg_price до переключения на аналитику продаж
MAX_MIN_TO_AVG_RATIO = 1.25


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


def _to_float(raw) -> float:
    if raw is None or raw == "":
        return 0.0
    try:
        v = float(raw)
        return round(v, 2) if v > 0 else 0.0
    except (TypeError, ValueError):
        return 0.0


def build_item_meta(item: dict) -> tuple[str, str, str, str, str]:
    """
    Возвращает (key, base_name, rarity, item_type, pumping):
      - Обычный пет / не-пет: "Shadow Dragon", "Ride Potion", "Unicorn Cycle"
      - Варианты петов: "R ...", "F ...", "FR ...", "N ...", "NR ...", "NF ...",
        "NFR ...", "M ...", "MR ...", "MF ...", "MFR ..."
    """
    name = (item.get("display_name") or "").strip()
    if not name:
        return "", "", "", "", ""

    feats = item.get("features") or []
    fmap = {}
    for f in feats:
        k = f.get("key")
        if k:
            fmap[k] = f.get("value")

    item_type = str(fmap.get("type") or "").strip().lower()
    rarity = str(fmap.get("rarity") or "").strip().lower()

    if item_type != "pet":
        return name, name, rarity, item_type, "none"

    pumping = str(fmap.get("pumping") or "default").strip().lower()
    flyable = _as_bool(fmap.get("flyable"))
    rideable = _as_bool(fmap.get("rideable"))

    prefix = ""
    if pumping in ("mega_neon", "mega"):
        prefix = "M"
        pumping = "mega_neon"
    elif pumping == "neon":
        prefix = "N"
        pumping = "neon"
    else:
        pumping = "default"
    if flyable:
        prefix += "F"
    if rideable:
        prefix += "R"

    key = f"{prefix} {name}" if prefix else name
    return key, name, rarity, item_type, pumping


def compute_fair_price_rub(
    min_price: float,
    avg_price: float,
    week_sales: int,
    rarity: str,
    item_type: str,
    pumping: str,
) -> tuple[float | None, str]:
    """
    Возвращает (честная_цена_руб_или_None, источник_цены):
      - "min": честная минимальная цена на витрине (в пределах 1.25x от avg_price)
      - "avg": откат на среднюю цену продаж StarPets (min_price была завышена)
      - "min_nosales": цена редкого/дешёвого лота при 0 продаж
      - "filtered": отброшен как фейковая накрутка / перелив
    """
    if min_price <= 0 and avg_price <= 0:
        return None, "empty"

    # Случай 1: есть реальная аналитика продаж StarPets (avg_price > 0)
    if avg_price > 0:
        if min_price <= 0:
            return round(avg_price, 2), "avg"
        if min_price <= avg_price * MAX_MIN_TO_AVG_RATIO:
            return round(min_price, 2), "min"
        # min_price завышена (более чем на +25% к реальным продажам) -> берём аналитику продаж!
        return round(avg_price, 2), "avg"

    # Случай 2: avg_price == 0 (0 продаж за неделю — на витрине только непроданные лоты!)
    # Для high-tier предметов (legendary, mega/neon петы) оставляем min_price.
    is_high_tier = (rarity == "legendary") or (item_type == "pet" and pumping in ("neon", "mega_neon"))
    if is_high_tier:
        return round(min_price, 2), "min_nosales"

    cap = ZERO_SALES_CAP_BY_RARITY.get(rarity, 30.0)
    if min_price <= cap:
        return round(min_price, 2), "min_nosales"

    # Common/uncommon/rare/ultra_rare предмет без единой продажи за неделю и с ценой выше потолка -> мусор/перелив!
    return None, "filtered"


def _split_pet_variant(key: str) -> tuple[str, str]:
    parts = key.split(" ", 1)
    if len(parts) == 2 and parts[0] in ("R", "F", "FR", "N", "NR", "NF", "NFR", "M", "MR", "MF", "MFR"):
        return parts[0], parts[1]
    return "", key


def sanitize_pet_variants(prices: dict) -> int:
    """
    Кросс-вариантная защита от единичных фейковых продаж (wash-trade):
    если у R/F/FR варианта мало продаж (<= 3) и его цена в десятки раз выше базы/соседей
    (например F Sea Skeleton Panda = 65 625₽ или F Bandicoot = 17 123₽), режем до адекватного потолка.
    """
    by_base: dict[str, list[tuple[str, str, dict]]] = {}
    for key, rec in list(prices.items()):
        if not isinstance(rec, dict) or rec.get("type") != "pet":
            continue
        pfx, base = _split_pet_variant(key)
        by_base.setdefault(base, []).append((pfx, key, rec))

    fixed = 0
    for base, entries in by_base.items():
        if len(entries) < 2:
            continue
        # Опорная цена обычного (default) пета: предпочитаем варианты с >= 4 продаж или минимальный default
        default_prices = [
            (rec["min"], int(rec.get("sales") or 0), pfx)
            for pfx, _, rec in entries
            if pfx in ("", "R", "F", "FR") and rec.get("min", 0) > 0
        ]
        if not default_prices:
            continue
        healthy_defaults = [p for p, s, _ in default_prices if s >= 4]
        base_anchor = min(healthy_defaults) if healthy_defaults else min(p for p, _, _ in default_prices)
        healthy_def_max = max(healthy_defaults) if healthy_defaults else base_anchor

        for pfx, key, rec in entries:
            sales = int(rec.get("sales") or 0)
            cur = float(rec.get("min") or 0.0)
            if cur <= 0:
                continue

            if pfx in ("", "R", "F", "FR") and sales <= 3:
                cap = max(base_anchor * 4.0 + 120.0, healthy_def_max * 1.45 + 60.0)
                if cur > cap:
                    rec["min"] = round(cap, 2)
                    rec["src"] = "variant_cap"
                    fixed += 1
            elif pfx in ("N", "NR", "NF", "NFR") and sales <= 2:
                cap = max(base_anchor * 12.0 + 250.0, healthy_def_max * 5.0 + 180.0)
                if cur > cap:
                    rec["min"] = round(cap, 2)
                    rec["src"] = "variant_cap"
                    fixed += 1
            elif pfx in ("M", "MR", "MF", "MFR") and sales <= 2:
                cap = max(base_anchor * 45.0 + 600.0, healthy_def_max * 18.0 + 400.0)
                if cur > cap:
                    rec["min"] = round(cap, 2)
                    rec["src"] = "variant_cap"
                    fixed += 1
    return fixed


def save_prices(prices: dict):
    out = {
        "updated": datetime.now(timezone.utc).isoformat(),
        "currency": "rub",
        "variants": True,
        "anti_inflation": True,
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


def process_items(items, fresh_prices: dict, stats: dict) -> int:
    updated = 0
    for it in items:
        key, _base, rarity, item_type, pumping = build_item_meta(it)
        if not key:
            continue
        raw_min = _to_float(it.get("min_price"))
        avg_p = _to_float(it.get("avg_price"))
        try:
            week_sales = max(0, int(it.get("week_sales") or 0))
        except (TypeError, ValueError):
            week_sales = 0

        fair_p, src = compute_fair_price_rub(raw_min, avg_p, week_sales, rarity, item_type, pumping)
        if fair_p is None:
            if src == "filtered":
                stats["filtered"] = stats.get("filtered", 0) + 1
            continue
        if src == "avg" and raw_min > avg_p * MAX_MIN_TO_AVG_RATIO:
            stats["clamped_to_avg"] = stats.get("clamped_to_avg", 0) + 1

        rec = fresh_prices.get(key)
        if not rec or fair_p < rec["min"]:
            fresh_prices[key] = {
                "min": fair_p,
                "avg": avg_p,
                "sales": week_sales,
                "rarity": rarity,
                "type": item_type,
                "src": src,
            }
            updated += 1
        elif rarity and not rec.get("rarity"):
            rec["rarity"] = rarity
    return updated


def run_combo(session: requests.Session, ci: int, total_combos: int, feats, page_start: int, fresh_prices: dict, stats: dict) -> bool:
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

        added = process_items(items, fresh_prices, stats)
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
    old_is_v7 = False
    try:
        with open(PRICES_FILE, encoding="utf-8") as f:
            old = json.load(f)
            if old.get("variants") and old.get("anti_inflation"):
                old_prices = dict(old.get("prices") or {})
                old_is_v7 = True
    except Exception:
        pass

    combos = make_combos()
    session = requests.Session()
    stats = {"filtered": 0, "clamped_to_avg": 0}

    for ci in range(combo_start, len(combos)):
        p_start = page_start if ci == combo_start else 1
        ok = run_combo(session, ci, len(combos), combos[ci], p_start, fresh_prices, stats)
        if not ok and ci not in failed_combos:
            failed_combos.append(ci)
        save_state(ci + 1, 1, fresh_prices, failed_combos)
        time.sleep(COMBO_PAUSE)

    if failed_combos:
        print(f"\n↻ Повторный прогон {len(failed_combos)} упавших комбинаций (пауза 30с)...")
        time.sleep(30)
        for ci in list(failed_combos):
            ok = run_combo(session, ci, len(combos), combos[ci], 1, fresh_prices, stats)
            if ok:
                failed_combos.remove(ci)
            time.sleep(COMBO_PAUSE)

    # Не тянем старые протухшие/фейковые цены при успешном прогоне!
    if failed_combos and old_is_v7:
        merged = dict(old_prices)
        merged.update(fresh_prices)
    else:
        merged = dict(fresh_prices)

    capped_variants = sanitize_pet_variants(merged)
    save_prices(merged)

    if os.path.exists(STATE_FILE):
        os.remove(STATE_FILE)

    print("=" * 55)
    print(
        f"ГОТОВО v7.0: {len(merged)} предметов | "
        f"отброшено фейков (0 продаж): {stats['filtered']} | "
        f"откатано на avg_price: {stats['clamped_to_avg']} | "
        f"срезано кросс-вариантов: {capped_variants} | "
        f"ошибок комбинаций: {len(failed_combos)}"
    )
    print_coverage(merged)


if __name__ == "__main__":
    scrape()
