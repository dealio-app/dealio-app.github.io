#!/usr/bin/env python3
"""Sync public Carrefour Online offers into Dealio using the retailer price-transparency files."""
from __future__ import annotations

import gzip
import json
import re
import sys
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from zoneinfo import ZoneInfo

PORTAL = "https://prices.carrefour.co.il/"
SOURCE_PAGE = PORTAL
CHAIN, SUBCHAIN, STORE = "7290055700007", "001", "471"
STORE_LABEL = "קרפור ONLINE (סניף 471)"
TZ = ZoneInfo("Asia/Jerusalem")
USER_AGENT = "DealioPublicPriceFeed/1.0 (+https://dealio-app.github.io/)"
ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "data" / "products.json"

# Exclude alcohol and product classes excluded from the price transparency law.
EXCLUDED = re.compile(
    r"(וויסקי|ויסקי|וודקה|ערק|קוניאק|רום|ג['׳]?ין|טקילה|שמפניה|יין|בירה|אלכוהול|"
    r"ליקר|קמפרי|דניאלס|ג['׳]ק|משקה חריף|אפרול|אוזו|בנדיקטין|ברנדי|סיידר|"
    r"מרלו|קברנה|סוביניון|שרדונה|שאטו|שאבלי|יקב|מבעבע|"
    r"whisky|whiskey|vodka|arak|cognac|brandy|rum|gin|tequila|champagne|wine|beer|liquor|spirits|cocktail|"
    r"aperol|ouzo|benedictine|carlsberg|captain morgan|johnnie walker|macallan|glenfiddich|chivas|jameson|"
    r"absolut|smirnoff|bacardi|beefeater|bombay sapphire|cuervo|patron|moet|veuve|perignon|corona|"
    r"heineken|guinness|tuborg|goldstar|maccabee|baileys|jagermeister|malibu|kahlua|strongbow|"
    r"chateau|merlot|cabernet|sauvignon|chardonnay|"
    r"טלוויז|טלויז|שואב אבק|מיקסר|בלנדר|נינג'ה|טוסטר|קומקום|מכונת כביסה|מקרר|"
    r"מיקרוגל|תנור|מדיח|רמקול|אוזניות|טלפון|מחשב|טאבלט|שעון חכם|"
    r"שמיכה|ציפה|סדין|בגד|חולצה|נעליים|גרביים|טקסטיל|תכשיט|משקפ|צעצוע|לגו|"
    r"עט\b|מחברת|ספר\b|עיתון|תיק\b|סיר\b|מחבת|כלי בית|קערה|צלחות|כוסות חד|"
    r"פח פדל|ארונית|ארון\b|שמשיה|מנגל|עגלת קמפינג|כירת גז|סוללות|"
    r"ויטמין|מולטי.?ויטמין|תוסף תזונה|כמוסות|טבליות|קולגן|מד חום|מד רווי חמצן)",
    re.IGNORECASE,
)


def fetch(url: str, limit: int = 20_000_000) -> bytes:
    request = urllib.request.Request(url, headers={
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/gzip,application/octet-stream,*/*",
    })
    with urllib.request.urlopen(request, timeout=45) as response:
        data = response.read(limit + 1)
    if len(data) > limit:
        raise RuntimeError("Source file exceeded the safety size limit.")
    return data


def latest_file(category: int, label: str) -> tuple[datetime, str]:
    prefix = {2: "PriceFull", 4: "PromoFull"}.get(category)
    if not prefix:
        raise ValueError(f"Unsupported Carrefour file category: {category}")

    listing = fetch(PORTAL, limit=3_000_000).decode("utf-8", errors="replace")
    match = re.search(
        r"""const\s+path\s*=\s*['"](\d{8})['"]\s*;\s*const\s+files\s*=\s*(\[[\s\S]*?\])\s*;""",
        listing,
    )
    if not match:
        raise RuntimeError("Could not read Carrefour's public file listing.")

    path, raw_files = match.groups()
    files = json.loads(raw_files)
    filename_pattern = re.compile(
        rf"^{prefix}{CHAIN}-{SUBCHAIN}-{STORE}-(\d{{8}})-(\d{{6}})\.gz$",
        re.IGNORECASE,
    )
    found: list[tuple[datetime, str]] = []
    for entry in files:
        filename = str(entry.get("name", ""))
        filename_match = filename_pattern.fullmatch(filename)
        if not filename_match:
            continue
        timestamp = datetime.strptime("".join(filename_match.groups()), "%Y%m%d%H%M%S")
        found.append((timestamp, urllib.parse.urljoin(PORTAL, f"{path}/{filename}")))

    if not found:
        raise RuntimeError(f"Could not find the current {label} file for Carrefour Online.")

    timestamp, url = max(found, key=lambda pair: pair[0])
    age = datetime.now(TZ).replace(tzinfo=None) - timestamp
    if age < timedelta(days=-1) or age > timedelta(hours=48):
        raise RuntimeError(f"The latest Carrefour {label} file is not recent enough.")
    return timestamp, url


def read_xml_gz(data: bytes) -> ET.Element:
    root = ET.fromstring(gzip.decompress(data))
    if root.tag != "Root":
        raise RuntimeError("Unexpected XML document from the retailer.")
    expected = {"ChainID": CHAIN, "SubChainID": SUBCHAIN, "StoreID": STORE}
    for tag, value in expected.items():
        actual = (root.findtext(tag) or "").strip()
        if actual != value:
            raise RuntimeError(f"Retailer file identity mismatch in {tag}.")
    return root


def text(parent: ET.Element, path: str) -> str:
    return (parent.findtext(path) or "").strip()


def decimal(parent: ET.Element, path: str) -> Decimal | None:
    value = text(parent, path)
    if not value:
        return None
    try:
        return Decimal(value.replace(",", "."))
    except InvalidOperation:
        return None


def local_time(value: str) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
        return parsed.replace(tzinfo=TZ) if parsed.tzinfo is None else parsed.astimezone(TZ)
    except ValueError:
        return None


def main() -> None:
    price_time, price_url = latest_file(2, "price list")
    promo_time, promo_url = latest_file(4, "promotion list")
    price_root = read_xml_gz(fetch(price_url))
    promo_root = read_xml_gz(fetch(promo_url))

    items: dict[str, ET.Element] = {}
    for item in price_root.findall("./Items/Item"):
        code = text(item, "ItemCode")
        if code and code.isdigit():
            items[code] = item
    if len(items) < 1000:
        raise RuntimeError("The price list looks incomplete; keeping the current feed.")

    now = datetime.now(TZ)
    offers: dict[str, dict[str, object]] = {}
    promotions = promo_root.findall("./Promotions/Promotion")
    if len(promotions) < 100:
        raise RuntimeError("The promotion list looks incomplete; keeping the current feed.")

    for promotion in promotions:
        starts = local_time(text(promotion, "PromotionStartDateTime"))
        ends = local_time(text(promotion, "PromotionEndDateTime"))
        if not starts or not ends or starts > now or ends < now:
            continue
        if text(promotion, "AdditionalIsCoupon") == "1":
            continue
        if text(promotion, "ClubID") != "0 - כלל הלקוחות":
            continue
        if text(promotion, "AdditionalRestrictions") or text(promotion, "Remarks"):
            continue
        if text(promotion, "PromotionStartHour") or text(promotion, "PromotionEndHour") or text(promotion, "PromotionDays"):
            continue

        groups = promotion.findall("./Groups/Group")
        if len(groups) != 1:
            continue
        group = groups[0]
        minimum = decimal(group, "MinPurchaseAmount")
        if minimum is not None and minimum > 0:
            continue
        promotion_items = group.findall("./PromotionItems/PromotionItem")
        if len(promotion_items) != 1:
            continue
        offer = promotion_items[0]
        min_qty = decimal(offer, "MinQty")
        if min_qty is not None and min_qty > 1:
            continue

        code = text(offer, "ItemCode")
        product = items.get(code)
        if product is None:
            continue
        title = text(product, "ItemName")
        if not title or EXCLUDED.search(title):
            continue

        sale_price = decimal(offer, "DiscountedPrice")
        regular_price = decimal(product, "ItemPrice")
        if sale_price is None or regular_price is None or sale_price <= 0 or regular_price <= sale_price:
            continue

        discount = round(float((regular_price - sale_price) * 100 / regular_price), 1)
        product_url = "https://www.carrefour.co.il/"
        key = code
        candidate: dict[str, object] = {
            "id": f"carrefour-{code}-{text(promotion, 'PromotionID')}",
            "title": title,
            "price": float(sale_price),
            "old_price": float(regular_price),
            "discount": discount,
            "currency": "ILS",
            "url": product_url,
            "merchant": STORE_LABEL,
            "category": "מבצעי קרפור",
            "image": "",
            "date": starts.isoformat(),
            "updated_at": max(price_time, promo_time).replace(tzinfo=TZ).isoformat(),
            "promo_end": ends.isoformat(),
            "promotion": text(promotion, "PromotionDescription"),
            "source": SOURCE_PAGE,
        }
        current = offers.get(key)
        if current is None or float(candidate["price"]) < float(current["price"]):
            offers[key] = candidate

    products = sorted(
        offers.values(),
        key=lambda item: (float(item["discount"]), str(item["title"])),
        reverse=True,
    )
    if len(products) < 10:
        raise RuntimeError("Too few current offers from Carrefour; keeping the existing product feed.")

    existing: list[dict[str, object]] = []
    if OUTPUT.exists():
        existing = json.loads(OUTPUT.read_text(encoding="utf-8"))
    retained = [item for item in existing if item.get("merchant") != STORE_LABEL]
    combined = sorted(
        retained + products,
        key=lambda item: (float(item.get("discount", 0)), str(item.get("title", ""))),
        reverse=True,
    )
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    temporary = OUTPUT.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(combined, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(OUTPUT)
    print(f"Imported {len(products)} verified single-item offers from {STORE_LABEL}.")
    print(f"Source files: price={price_time.isoformat()} promotion={promo_time.isoformat()}")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"Feed sync failed: {exc}", file=sys.stderr)
        raise
