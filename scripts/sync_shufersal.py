#!/usr/bin/env python3
"""Sync simple, public Shufersal Online offers into Dealio."""
from __future__ import annotations

import gzip
import html
import json
import re
import sys
import time
import urllib.error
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
# Exclude alcohol (age-appropriate) and only clearly named categories outside the public food-price feed scope.
# Common cleaning, hygiene, toiletries, skincare and other consumer goods remain eligible.
EXCLUDED = re.compile(
    r"(וויסקי|ויסקי|וודקה|ערק|קוניאק|(?:^|[^א-ת])רום(?:$|[^א-ת])|ג['׳]?ין|טקילה|שמפניה|(?:^|[^א-ת])יין(?:$|[^א-ת])|בירה|אלכוהול|"
    r"ליקר|קמפרי|דניאלס|ג['׳]ק|משקה חריף|אפרול|אוזו|בנדיקטין|ברנדי|סיידר|מרלו|קברנה|סוביניון|שרדונה|שאטו|שאבלי|יקב|מבעבע|"
    r"קפטן מורגן|גלנפידיך|גלנפידיק|גלנמורנגי|גלנמורנג'י|ג['׳]וני ווקר|ג['׳]ק דניאלס|ג['׳]ק דניאל|אבסולוט|סמירנוף|בקרדי|בומביי ספייר|"
    r"גולדסטאר|מכבי|קרלסברג|הייניקן|גינס|טובורג|סטלה ארטואה|בקס|whisky|whiskey|vodka|arak|cognac|brandy|rum|gin|tequila|champagne|wine|beer|liquor|spirits|cocktail|"
    r"aperol|ouzo|benedictine|carlsberg|captain morgan|johnnie walker|macallan|glenfiddich|chivas|jameson|absolut|smirnoff|bacardi|beefeater|bombay sapphire|cuervo|patron|moet|veuve|perignon|corona|"
    r"heineken|guinness|tuborg|goldstar|maccabee|baileys|jagermeister|malibu|kahlua|strongbow|chateau|merlot|cabernet|sauvignon|chardonnay|"
    r"בושם|בשמים|מי בושם|אדט|אדפ|אדק|א\.?\s*ד\.?\s*[טפ]\.?|פרפיום|פרפיום|או דה|eau de|perfume|parfum|cologne|fragrance|\bedp\b|\bedt\b|"
    r"מייק.?אפ|איפור|מסקרה|צללית|שפתון|סומק|אייליינר|קונסילר|פודרה|מוצרי איפור|lipstick|mascara|eyeshadow|foundation|blush|eyeliner|"
    r"תרופה|תרופות|מרשם|תכשיר רפואי|תכשירים רפואיים|"
    r"מוצרי חשמל|מוצר חשמלי|טלוויז|טלויז|שואב אבק|מיקסר|בלנדר|נינג.?ה חכם|טוסטר|קומקום|מכונת כביסה|מקרר|מיקרוגל|תנור|מדיח|רמקול|אוזניות|טלפון|מחשב|טאבלט|שעון חכם|מנקה חלונות חשמלי|מגהץ|פן|מייבש שיער|מכונת תספורת|מכונת גילוח|כיריים|מזגן|אייר פרייר|מדפסת|מנורת|נורת לד|פנס|"
    r"שמיכה|ציפה|סדין|בגד|חולצה|נעליים|גרביים|טקסטיל|הנעלה|שמלה|שמלות|מכנס|מעיל|כפכף|סנדל|תכשיט|שרשרת|צמיד|עגילים|טבעת|משקפ|עדשות מגע|צעצוע|משחק|לגו|ציוד משרדי|עטים?|עפרונות?|מחברת|קלסר|ספר\b|עיתון|(?:^|[^א-ת])תיק(?:$|[^א-ת])|ארנק|"
    r"כלי בית|רהיט|ריהוט|כיסא|כסא|שולחן|קערה|צלחת|צלחות|כוסות חד|מחבת|(?:^|[^א-ת])סיר(?:$|[^א-ת])|פח פדל|ארונית|ארון\b|שמשיה|מנגל|עגלת קמפינג|כירת גז)",
    re.IGNORECASE,
)

IMAGE_CACHE = ROOT / "data" / "product-image-cache.json"
IMAGE_API = "https://world.openfoodfacts.org/api/v2/product/{code}.json?fields=code,image_front_url"
IMAGE_LOOKUPS_PER_SYNC = 8
IMAGE_LOOKUP_DELAY_SECONDS = 5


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


def enrich_product_images(products: list[dict[str, object]]) -> int:
    """Add a small, rate-limited set of barcode-matched, attributed Open Food Facts images."""
    try:
        cache = json.loads(IMAGE_CACHE.read_text(encoding="utf-8"))
        if not isinstance(cache, dict):
            cache = {}
    except (FileNotFoundError, json.JSONDecodeError):
        cache = {}

    now = datetime.now(TZ)
    lookups = 0
    attempts = 0
    added = 0
    unique_codes: list[str] = []
    for item in products:
        match = re.match(r"^shufersal-(\d+)-\d+$", str(item.get("id", "")))
        if match and match.group(1) not in unique_codes:
            unique_codes.append(match.group(1))

    for code in unique_codes:
        entry = cache.get(code) if isinstance(cache.get(code), dict) else None
        checked_at = None
        if entry:
            checked_at = local_time(str(entry.get("checked_at", "")))
        ttl = timedelta(days=90) if entry and entry.get("image") else timedelta(days=30)
        if entry and checked_at and now - checked_at < ttl:
            continue
        if attempts >= IMAGE_LOOKUPS_PER_SYNC:
            break
        if attempts:
            time.sleep(IMAGE_LOOKUP_DELAY_SECONDS)
        attempts += 1
        request = urllib.request.Request(
            IMAGE_API.format(code=urllib.parse.quote(code)),
            headers={
                "User-Agent": "Dealio/1.0 (https://dealio-app.github.io/)",
                "Accept": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                result = json.loads(response.read(1_000_000).decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code == 429:
                print("Open Food Facts rate limit reached; remaining image checks are deferred.")
                break
            print(f"Open Food Facts image check skipped for barcode {code}: HTTP {exc.code}")
            continue
        except Exception as exc:
            print(f"Open Food Facts image check skipped for barcode {code}: {exc}")
            continue
        lookups += 1
        product = result.get("product") if isinstance(result, dict) else None
        image_url = product.get("image_front_url") if isinstance(product, dict) else None
        returned_code = str(product.get("code", "")) if isinstance(product, dict) else ""
        valid_image = (
            returned_code == code
            and isinstance(image_url, str)
            and image_url.startswith("https://images.openfoodfacts.org/")
        )
        cache[code] = {
            "image": image_url if valid_image else "",
            "source": f"https://world.openfoodfacts.org/product/{code}" if valid_image else "",
            "checked_at": now.isoformat(),
        }
        if valid_image:
            added += 1

    for item in products:
        match = re.match(r"^shufersal-(\d+)-\d+$", str(item.get("id", "")))
        entry = cache.get(match.group(1)) if match else None
        if isinstance(entry, dict) and entry.get("image"):
            item["image"] = entry["image"]
            item["image_source"] = entry.get("source", "")
            item["image_license"] = "CC BY-SA"
        else:
            item["image"] = ""

    IMAGE_CACHE.parent.mkdir(parents=True, exist_ok=True)
    temporary = IMAGE_CACHE.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(cache, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(IMAGE_CACHE)
    print(f"Checked {attempts} product barcodes for licensed images; found {added}.")
    return added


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
        promo_text = text(promotion, "PromotionDescription")
        if not title or EXCLUDED.search(f"{title} {promo_text}"):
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
            "promotion": promo_text,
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
    enrich_product_images(products)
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
