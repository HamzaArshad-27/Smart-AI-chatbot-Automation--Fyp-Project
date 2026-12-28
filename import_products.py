
import csv
from pathlib import Path
from decimal import Decimal

from django.apps import apps
from django.utils.text import slugify
from django.db import transaction

Product = apps.get_model("apps.products", "Product")
Category = apps.get_model("apps.products", "Category")
Company = apps.get_model("apps.companies", "Company")
User = apps.get_model("apps.accounts", "User")

CSV_PATH = Path("vendora_additional_150_products.csv")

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
}

def to_bool(value):
    return str(value).strip().lower() in ("true", "1", "yes")

if not CSV_PATH.exists():
    raise FileNotFoundError(CSV_PATH.resolve())

company_user = User.objects.get(email="moazjamil046@gmail.com")
company = Company.objects.get(user=company_user)

with open(CSV_PATH, "r", encoding="utf-8-sig", newline="") as file:
    rows = list(csv.DictReader(file))

if len(rows) != 150:
    raise ValueError(f"Expected 150 CSV records, found {len(rows)}")

category_cache = {}
seen_skus = set()
seen_names = set()

with transaction.atomic():

    # Delete only this company's old products
    old_count = Product.objects.filter(company=company).count()

    print("Old products to delete:", old_count)

    Product.objects.filter(company=company).delete()

    # Rebuild unique slug set after deletion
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

        if sku in seen_skus:
            raise ValueError(f"Duplicate SKU in CSV: {sku}")

        if name.lower() in seen_names:
            raise ValueError(f"Duplicate product name in CSV: {name}")

        seen_skus.add(sku)
        seen_names.add(name.lower())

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
            "slug": unique_slug(name),
            "category": category,
            "company": company,
            "seller": None,
            "description": row["description"].strip(),
            "short_description": row["short_description"].strip(),
            "price": Decimal(row["price_pkr"]),
            "compare_price": (
                Decimal(row["compare_price_pkr"])
                if row["compare_price_pkr"].strip()
                else None
            ),
            "cost_per_item": Decimal(row["cost_per_item_pkr"]),
            "stock_quantity": int(row["stock_quantity"]),
            "low_stock_threshold": int(row["low_stock_threshold"]),
            "sku": sku,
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

        Product.objects.create(**product_data)
        imported += 1

        if imported <= 5:
            print("IMPORTED:", name, "|", category.name, "|", sku)

    if imported != 105:
        raise ValueError(f"Expected 105 imports, got {imported}")

    final_count = Product.objects.filter(company=company).count()

    if final_count != 105:
        raise ValueError(f"Unexpected company product count: {final_count}")

    print("\n========== SUCCESS ==========")
    print("Old products deleted:", old_count)
    print("New products imported:", imported)
    print("Company product count:", final_count)
    print("Total products in database:", Product.objects.count())

print("Transaction committed successfully.")
