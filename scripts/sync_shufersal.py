#!/usr/bin/env python3
"""Sync simple, public Shufersal Online offers into Dealio."""
from __future__ import annotations

import gzip
import html
import json
import re
import sys
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from html.parser import HTMLParser
from pathlib import Path
from zoneinfo import ZoneInfo

PORTAL = "https://prices.shufersal.co.il/FileObject/UpdateCategory"
SOURCE_PAGE = "https://prices.shufersal.co.il/FileObject/UpdateCategory?catID=4&storeId=0"
CHAIN, SUBCHAIN, STORE = "7290027600007", "002", "413"
STORE_LABEL = "שופרסל ONLINE"
TZ = ZoneInfo("Asia/Jerusalem")
USER_AGENT = "DealioPublicPriceFeed/1.0 (+https://dealio-app.github.io/)"
ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "data" / "products.json"

# Exclude alcohol and product classes excluded from the price transparency law.
# Keep only product classes included in the statutory transparency feed.
# The current Shufersal source is a food-retailer feed; omit legally excluded
# categories such as perfume, makeup, preparations, electronics, clothing,
# optics, toys, office supplies and household goods.
EXCLUDED = re.compile(
    r"(וויסקי|ויסקי|וודקה|ערק|קוניאק|רום|ג['׳]?ין|טקילה|שמפניה|יין|בירה|אלכוהול|"
    r"ליקר|קמפרי|דניאלס|ג['׳]ק|משקה חריף|אפרול|אוזו|בנדיקטין|ברנדי|סיידר|מרלו|קברנה|סוביניון|שרדונה|שאטו|שאבלי|יקב|מבעבע|"
    r"קפטן מורגן|גלנפידיך|גלנפידיק|גלנמורנגי|גלנמורנג'י|ג['׳]וני ווקר|ג['׳]ק דניאלס|ג['׳]ק דניאל|אבסולוט|סמירנוף|בקרדי|בומביי ספייר|"
    r"גולדסטאר|מכבי|קרלסברג|הייניקן|גינס|טובורג|סטלה ארטואה|בקס|whisky|whiskey|vodka|arak|cognac|brandy|rum|gin|tequila|champagne|wine|beer|liquor|spirits|cocktail|"
    r"aperol|ouzo|benedictine|carlsberg|captain morgan|johnnie walker|macallan|glenfiddich|chivas|jameson|absolut|smirnoff|bacardi|beefeater|bombay sapphire|cuervo|patron|moet|veuve|perignon|corona|"
    r"heineken|guinness|tuborg|goldstar|maccabee|baileys|jagermeister|malibu|kahlua|strongbow|chateau|merlot|cabernet|sauvignon|chardonnay|"
    r"בושם|בשמים|מי בושם|אדט|אדפ|אדק|או דה|eau de|perfume|parfum|cologne|"
    r"מייק.?אפ|איפור|מסקרה|צללית|שפתון|סומק|אייליינר|קונסילר|פודרה|מוצרי איפור|lipstick|mascara|eyeshadow|foundation|blush|eyeliner|"
    r"תכשיר|תרופה|מרשם|ויטמין|מולטי.?ויטמין|תוסף תזונה|כמוסות|טבליות|קולגן|מד חום|מד רווי חמצן|"
    r"טלוויז|טלויז|שואב אבק|מיקסר|בלנדר|נינג.?ה חכם|טוסטר|קומקום|מכונת כביסה|מקרר|מיקרוגל|תנור|מדיח|רמקול|אוזניות|טלפון|מחשב|טאבלט|שעון חכם|מנקה חלונות חשמלי|"
    r"שמיכה|ציפה|סדין|בגד|חולצה|נעליים|גרביים|טקסטיל|תכשיט|משקפ|צעצוע|לגו|מחברת|ספר\b|עיתון|תיק\b|ארנק|"
    r"ציוד משרדי|כלי בית|קערה|צלחות|כוסות חד|מחבת|סיר\b|פח פדל|ארונית|ארון\b|שמשיה|מנגל|עגלת קמפינג|כירת גז|סוללות)",
    re.IGNORECASE,
)


class LinkParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.links: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() != "a":
            return
        href = dict(attrs).get("href")
        if href:
            self.links.append(html.unescape(href.strip()))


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


def portal_url(href: str) -> str:
    href = html.unescape(href).replace("&amp;", "&")
    if href.startswith("//"):
        return "https:" + href
    if href.startswith("http://") or href.startswith("https://"):
        return href
    if ".blob.core.windows.net/" in href:
        return "https://" + href.lstrip("/")
    return urllib.parse.urljoin("https://prices.shufersal.co.il/", href)


def latest_file(category: int, label: str) -> tuple[datetime, str]:
    prefix = "PriceFull" if category == 2 else "PromoFull"
    pattern = re.compile(
        rf"{prefix}{CHAIN}-{SUBCHAIN}-{STORE}-(\d{{8}})-(\d{{6}})\.gz",
        re.IGNORECASE,
    )
    found: list[tuple[datetime, str]] = []
    for page in [None, 2, 3, 4, 5]:
        params = {"catID": str(category), "storeId": "0", "sort": "Time", "sortdir": "DESC"}
        if page:
            params["page"] = str(page)
        page_url = PORTAL + "?" + urllib.parse.urlencode(params)
        parser = LinkParser()
        parser.feed(fetch(page_url, limit=3_000_000).decode("utf-8", errors="replace"))
        for href in parser.links:
            match = pattern.search(urllib.parse.unquote(href))
            if not match:
                continue
            timestamp = datetime.strptime("".join(match.groups()), "%Y%m%d%H%M%S")
            found.append((timestamp, portal_url(href)))
        if found:
            break
    if not found:
        raise RuntimeError(f"Could not find the current {label} file for Shufersal Online.")
    timestamp, url = max(found, key=lambda pair: pair[0])
    age = datetime.now(TZ).replace(tzinfo=None) - timestamp
    if age < timedelta(days=-1) or age > timedelta(hours=48):
        raise RuntimeError(f"The latest {label} file is not recent enough.")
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
        product_url = "https://www.shufersal.co.il/online/he/search?" + urllib.parse.urlencode({"text": code})
        key = code
        candidate: dict[str, object] = {
            "id": f"shufersal-{code}-{text(promotion, 'PromotionID')}",
            "title": title,
            "price": float(sale_price),
            "old_price": float(regular_price),
            "discount": discount,
            "currency": "ILS",
            "url": product_url,
            "merchant": STORE_LABEL,
            "category": "מבצעי שופרסל",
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
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    temporary = OUTPUT.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(products, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(OUTPUT)
    print(f"Imported {len(products)} verified single-item offers from {STORE_LABEL}.")
    print(f"Source files: price={price_time.isoformat()} promotion={promo_time.isoformat()}")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"Feed sync failed: {exc}", file=sys.stderr)
        raise
