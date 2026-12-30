"""Find Bing product-image candidates and attach only reviewed selections."""

import argparse
import csv
import hashlib
import io
import ipaddress
import json
import os
import re
import socket
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from urllib.parse import unquote, urlparse

import django
import requests
from bs4 import BeautifulSoup
from PIL import Image, ImageOps
from django.core.files.base import ContentFile
from django.db import transaction

ROOT = Path(__file__).resolve().parent
CATALOG = ROOT / "vendora_additional_150_products.csv"
REVIEW_DIR = ROOT / "scratch" / "bing-product-review"
BING_SEARCH = "https://www.bing.com/images/search"
ALIASES = {
    "tyre": "tire", "tyres": "tire", "tires": "tire", "mats": "mat",
    "covers": "cover", "gloves": "glove", "bulbs": "bulb", "blades": "blade",
    "containers": "container", "blocks": "block", "cards": "card",
    "rings": "ring", "mirrors": "mirror", "masks": "mask", "brushes": "brush",
    "padded": "pad", "pads": "pad", "nuts": "nut", "biscuits": "biscuit",
    "curtains": "curtain", "bottled": "bottle", "sheets": "sheet",
}
IGNORE_WORDS = {"a", "and", "reusable", "spf", "50"}
SEARCH_NAMES = {
    "Car Floor Mats": "automotive rubber floor mats",
    "Instant Coffee": "instant coffee jar granules",
    "Foundation": "liquid foundation makeup bottle",
    "Foundation Liquid": "liquid foundation makeup bottle",
    "Liquid Foundation": "liquid foundation makeup bottle",
    "Tea": "black tea leaves tea box",
    "Sugar": "white granulated sugar bag",
    "Cooking Oil": "vegetable cooking oil bottle",
    "Mascara": "black mascara tube brush",
}


def catalog_rows():
    with CATALOG.open(encoding="utf-8-sig", newline="") as stream:
        return list(csv.DictReader(stream))


def search_words(value):
    return {ALIASES.get(word, word) for word in re.findall(r"[a-z0-9]+", value.lower())}


def bing_candidates(query, required):
    response = requests.get(BING_SEARCH, params={"q": query, "form": "HDRSC2"}, timeout=12)
    response.raise_for_status()
    soup = BeautifulSoup(response.content, "html.parser")
    for row in soup.select("a.iusc[m]"):
        try:
            metadata = json.loads(row["m"])
        except ValueError:
            continue
        title = metadata.get("t") or row.get("aria-label") or ""
        source = metadata.get("purl") or metadata.get("murl") or ""
        text = search_words(title + " " + unquote(urlparse(source).path))
        if not required <= text:
            continue
        thumbnail = metadata.get("turl", "")
        host = urlparse(thumbnail).hostname or ""
        if not re.fullmatch(r"ts[1-4]\.mm\.bing\.net", host) or not thumbnail.startswith("https://"):
            continue
        yield title, source, thumbnail


def thumbnail_jpeg(url):
    with requests.get(url, timeout=10, stream=True, allow_redirects=False) as response:
        if response.status_code != 200:
            return None
        encoded = bytearray()
        for chunk in response.iter_content(65536):
            encoded.extend(chunk)
            if len(encoded) > 5_000_000:
                return None
    with Image.open(io.BytesIO(encoded)) as image:
        if min(image.size) < 175 or max(image.size) / min(image.size) > 3:
            return None
        output = io.BytesIO()
        ImageOps.exif_transpose(image).convert("RGB").save(output, format="JPEG", quality=90)
        return output.getvalue()


def find_product_images(row):
    name = row["name"].strip()
    sku = row["sku"].strip()
    required = search_words(name) - IGNORE_WORDS
    if name in ("Foundation", "Liquid Foundation"):
        required.add("makeup")
    query = SEARCH_NAMES.get(name, name)
    record = REVIEW_DIR / f"{sku}.json"
    if record.exists():
        return sku, len(json.loads(record.read_text(encoding="utf-8")))
    candidates = []
    seen = set()
    for phrase in dict.fromkeys((query, name, f"{query} product", f"{query} product photo")):
        try:
            for title, source, thumbnail in bing_candidates(phrase, required):
                if thumbnail in seen:
                    continue
                seen.add(thumbnail)
                try:
                    data = thumbnail_jpeg(thumbnail)
                except (OSError, requests.RequestException):
                    continue
                if not data:
                    continue
                digest = hashlib.sha256(data).hexdigest()
                if any(candidate["sha256"] == digest for candidate in candidates):
                    continue
                filename = f"{sku}-{len(candidates) + 1}.jpg"
                (REVIEW_DIR / filename).write_bytes(data)
                candidates.append({"file": filename, "title": title, "source": source, "sha256": digest})
                if len(candidates) == 3:
                    break
        except requests.RequestException as exc:
            print(f"{sku}: Bing request failed ({type(exc).__name__})", flush=True)
        if len(candidates) == 3:
            break
    if candidates:
        record.write_text(json.dumps(candidates, ensure_ascii=False, indent=2), encoding="utf-8")
    return sku, len(candidates)


def public_image_url(url):
    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.port not in (None, 443):
        return False
    addresses = socket.getaddrinfo(parsed.hostname, 443, type=socket.SOCK_STREAM)
    return bool(addresses) and all(ipaddress.ip_address(address[4][0]).is_global for address in addresses)


def download_sourced_candidates(row, sources):
    sku = row["sku"]
    record = REVIEW_DIR / f"{sku}.json"
    candidates = json.loads(record.read_text(encoding="utf-8")) if record.exists() else []
    for source in sources:
        if len(candidates) == 6:
            break
        try:
            url = source["image_url"]
            if not public_image_url(url):
                continue
            data = thumbnail_jpeg(url)
        except (OSError, ValueError, requests.RequestException):
            continue
        if not data:
            continue
        digest = hashlib.sha256(data).hexdigest()
        if any(candidate["sha256"] == digest for candidate in candidates):
            continue
        filename = f"{sku}-{len(candidates) + 1}.jpg"
        (REVIEW_DIR / filename).write_bytes(data)
        candidates.append({"file": filename, "title": source["title"], "source": source["source"], "sha256": digest})
    if candidates:
        record.write_text(json.dumps(candidates, ensure_ascii=False, indent=2), encoding="utf-8")
    return sku, len(candidates)


def download(rows, workers, sources=None):
    REVIEW_DIR.mkdir(parents=True, exist_ok=True)
    with ThreadPoolExecutor(max_workers=workers) as executor:
        if sources is None:
            futures = [executor.submit(find_product_images, row) for row in rows]
        else:
            futures = [executor.submit(download_sourced_candidates, row, sources.get(row["sku"], ())) for row in rows]
        found = 0
        for future in as_completed(futures):
            sku, count = future.result()
            found += bool(count)
            print(f"{sku}: {count} candidates", flush=True)
    print(f"Products with candidates: {found}/{len(rows)}", flush=True)


def image_fingerprint(data):
    with Image.open(io.BytesIO(data)) as image:
        pixels = image.convert("L").resize((9, 8), Image.Resampling.LANCZOS).tobytes()
        colors = image.convert("RGB").resize((16, 16), Image.Resampling.LANCZOS).tobytes()
    fingerprint = 0
    for row in range(8):
        for column in range(8):
            index = row * 9 + column
            fingerprint = (fingerprint << 1) | (pixels[index] > pixels[index + 1])
    return fingerprint, colors


def same_photo(left, right):
    left_hash, left_colors = left
    right_hash, right_colors = right
    if (left_hash ^ right_hash).bit_count() > 3:
        return False
    return sum(abs(a - b) for a, b in zip(left_colors, right_colors)) / len(left_colors) < 4


def attach_approved(rows, approval_file):
    from apps.products.models import Product, ProductImage

    approved = json.loads(approval_file.read_text(encoding="utf-8"))
    by_sku = {row["sku"]: row for row in rows}
    digests = set()
    fingerprints = {}
    selected = {}
    for sku, filename in approved.items():
        if sku not in by_sku or not re.fullmatch(rf"{re.escape(sku)}-[1-6]\.jpg", filename):
            raise ValueError(f"Invalid approved selection for {sku}")
        candidates = json.loads((REVIEW_DIR / f"{sku}.json").read_text(encoding="utf-8"))
        evidence = next(candidate for candidate in candidates if candidate["file"] == filename)
        data = (REVIEW_DIR / filename).read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        if digest in digests or digest != evidence["sha256"]:
            raise ValueError(f"Duplicate or changed image for {sku}")
        fingerprint = image_fingerprint(data)
        similar = next((other for other, value in fingerprints.items()
                        if same_photo(value, fingerprint)), None)
        if similar is not None:
            raise ValueError(f"The approved photos for {sku} and {similar} look too alike.")
        digests.add(digest)
        fingerprints[sku] = fingerprint
        selected[sku] = data

    for sku, data in selected.items():
        stored = None
        try:
            with transaction.atomic():
                product = Product.objects.select_for_update().get(
                    sku=sku, company__user__email__iexact=by_sku[sku]["company_email"]
                )
                if product.images.exists():
                    continue
                image = ProductImage(product=product, alt_text=product.name, is_main=True)
                image.image.save(f"{sku}.jpg", ContentFile(data), save=False)
                stored = image.image.name
                image.save()
        except Exception:
            if stored:
                image.image.storage.delete(stored)
            raise
        print(f"{sku}: attached {stored}", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workers", type=int, default=6)
    parser.add_argument("--sku", action="append", help="Download candidates for selected SKUs.")
    parser.add_argument("--sources", type=Path, help="Download additional candidates from an image search manifest.")
    parser.add_argument("--approve", type=Path, help="Attach files selected in an SKU-to-filename JSON manifest.")
    args = parser.parse_args()
    rows = catalog_rows()
    if args.approve:
        os.environ.setdefault("DJANGO_SETTINGS_MODULE", "vendora.settings")
        django.setup()
        attach_approved(rows, args.approve)
    else:
        sources = json.loads(args.sources.read_text(encoding="utf-8")) if args.sources else None
        download([row for row in rows if not args.sku or row["sku"] in args.sku], args.workers, sources)
