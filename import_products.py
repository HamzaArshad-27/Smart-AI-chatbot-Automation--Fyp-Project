
import csv
from pathlib import Path
from decimal import Decimal, ROUND_HALF_UP

from django.apps import apps
from django.utils.text import slugify
from django.db import transaction
from apps.core.currency import CURRENCY_RATES

Product = apps.get_model("products", "Product")
Category = apps.get_model("products", "Category")
Company = apps.get_model("companies", "Company")

CSV_PATH = Path(__file__).with_name("vendora_additional_150_products.csv")

category_mapping = {
    "Grocery & Fruits": "Grocery",
    "Vegetables": "Grocery",
    "Clothing": "Fashion",
    "Electronics": "Electronics",
    "Toys": "Toys",
    "Home & Kitchen": "Home & Kitchen",
    "Beauty & Personal Care": "Beauty",
    "Stationery": "Books",
    "Automotive": "Automotive",
    "Sports": "Sports",
    "Books": "Books",
    "Beauty": "Beauty",
    "Grocery": "Grocery",
    "Health": "Health",
}

def to_bool(value):
    return str(value).strip().lower() in ("true", "1", "yes")

if not CSV_PATH.exists():
    raise FileNotFoundError(CSV_PATH.resolve())

with open(CSV_PATH, "r", encoding="utf-8-sig", newline="") as file:
    rows = list(csv.DictReader(file))

if len(rows) != 150:
    raise ValueError(f"Expected 150 CSV records, found {len(rows)}")

emails = {row["company_email"].strip().lower() for row in rows}
if len(emails) != 1 or not next(iter(emails)):
    raise ValueError("The CSV must identify one company.")
company = Company.objects.get(user__email__iexact=emails.pop())
rate = Decimal(str(CURRENCY_RATES["PKR"]))

def pkr_to_usd(value):
    return (Decimal(value) / rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

category_cache = {}
seen_skus = set()

with transaction.atomic():
    Company.objects.select_for_update().get(pk=company.pk)
    used_slugs = set(
        Product.objects.values_list("slug", flat=True)
    )

    def unique_slug(name):
        base = slugify(name)
        candidate = base
        counter = 1

        while candidate in used_slugs:
            candidate = f"{base}-{counter}"
            counter += 1

        used_slugs.add(candidate)
        return candidate

    imported = 0

    for row in rows:

        name = row["name"].strip()
        sku = row["sku"].strip()

        if not name or not sku or sku in seen_skus:
            raise ValueError(f"Missing product name or missing/duplicate SKU: {sku!r}")
        seen_skus.add(sku)

        category_name = category_mapping.get(
            row["category_name"].strip()
        )

        if not category_name:
            raise ValueError(
                f"Unknown category: {row['category_name']}"
            )

        if category_name not in category_cache:
            category_cache[category_name] = Category.objects.get(
                name=category_name
            )

        category = category_cache[category_name]

        product_data = {
            "name": name,
            "category": category,
            "company": company,
            "description": row["description"].strip(),
            "short_description": row["short_description"].strip(),
            "price": pkr_to_usd(row["price_pkr"]),
            "compare_price": (
                pkr_to_usd(row["compare_price_pkr"])
                if row["compare_price_pkr"].strip()
                else None
            ),
            "cost_per_item": pkr_to_usd(row["cost_per_item_pkr"]),
            "stock_quantity": int(row["stock_quantity"]),
            "low_stock_threshold": int(row["low_stock_threshold"]),
            "barcode": row["barcode"].strip(),
            "weight": (
                Decimal(row["weight_kg"])
                if row["weight_kg"].strip()
                else None
            ),
            "dimensions": row["dimensions"].strip(),
            "is_active": to_bool(row["is_active"]),
            "is_featured": to_bool(row["is_featured"]),
            "is_digital": to_bool(row["is_digital"]),
            "average_rating": Decimal(row["average_rating"]),
            "total_reviews": int(row["total_reviews"]),
            "total_sold": int(row["total_sold"]),
        }

        existing = Product.objects.filter(sku=sku).first()
        if existing and existing.company_id != company.pk:
            raise ValueError(f"SKU belongs to another company: {sku}")
        if existing is None:
            product_data["slug"] = unique_slug(name)
        Product.objects.update_or_create(sku=sku, defaults=product_data)
        imported += 1

        if imported <= 5:
            print("IMPORTED:", name, "|", category.name, "|", sku)

    if Product.objects.filter(company=company, sku__in=seen_skus).count() != len(rows):
        raise ValueError("The imported catalog does not match the CSV.")

print("Products imported or updated:", imported)
