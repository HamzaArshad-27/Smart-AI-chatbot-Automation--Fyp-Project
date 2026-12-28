
import io
import tempfile
import time
from pathlib import Path

from PIL import Image
from icrawler.builtin import BingImageCrawler

from django.apps import apps
from django.conf import settings

Product = apps.get_model("products", "Product")
ProductImage = apps.get_model("products", "ProductImage")
Company = apps.get_model("companies", "Company")
User = apps.get_model("accounts", "User")

# Company selection
user = User.objects.get(email="moazjamil046@gmail.com")
company = Company.objects.get(user=user)

products = Product.objects.filter(
    company=company
).order_by("id")

success = 0
skipped = 0
failed = 0

print("Total products:", products.count())
print("Checking existing image files...\n")

for index, product in enumerate(products, 1):

    print(f"\n[{index}/{products.count()}] {product.name}")

    # Reuse existing main image record
    existing = ProductImage.objects.filter(
        product=product,
        is_main=True
    ).first()

    # If main image is missing, check other existing records
    if not existing:
        existing = ProductImage.objects.filter(
            product=product
        ).first()

    # Check actual physical file, not just database record
    if existing and existing.image and existing.image.name:
        image_path = Path(settings.MEDIA_ROOT) / existing.image.name

        if image_path.is_file():
            print("SKIPPED: Image file already exists")
            skipped += 1
            continue
    else:
        image_path = None

    try:
        with tempfile.TemporaryDirectory() as temp_dir:

            crawler = BingImageCrawler(
                feeder_threads=1,
                parser_threads=1,
                downloader_threads=2,
                storage={"root_dir": temp_dir}
            )

            crawler.crawl(
                keyword=f"{product.name} product photography",
                filters={
                    "type": "photo",
                    "size": "large"
                },
                max_num=5,
                min_size=(300, 300)
            )

            files = [
                p for p in Path(temp_dir).iterdir()
                if p.is_file()
            ]

            if not files:
                raise Exception("No image found")

            image_data = None

            for file_path in files:
                try:
                    with Image.open(file_path) as img:
                        img.load()

                        if img.width < 300 or img.height < 300:
                            continue

                        output = io.BytesIO()

                        img.convert("RGB").save(
                            output,
                            format="JPEG",
                            quality=88
                        )

                        image_data = output.getvalue()
                        break

                except Exception:
                    continue

            if not image_data:
                raise Exception("No valid image found")

            # Reuse the exact existing database image path
            if existing and existing.image.name:

                image_path = Path(settings.MEDIA_ROOT) / existing.image.name
                image_path.parent.mkdir(parents=True, exist_ok=True)

                with open(image_path, "wb") as image_file:
                    image_file.write(image_data)

                existing.alt_text = product.name
                existing.is_main = True
                existing.save(update_fields=["alt_text", "is_main"])

            else:
                # Create a new record only if no image record exists
                filename = f"{product.sku}.jpg"

                new_image = ProductImage(
                    product=product,
                    alt_text=product.name,
                    is_main=True,
                    order=0
                )

                # Save through Django storage
                from django.core.files.base import ContentFile

                new_image.image.save(
                    filename,
                    ContentFile(image_data),
                    save=True
                )

        success += 1
        print("SUCCESS: Image repaired/downloaded")

    except Exception as error:
        failed += 1
        print("FAILED:", error)

    time.sleep(2)

print("\n========== IMAGE REPAIR COMPLETE ==========")
print("Images repaired/downloaded:", success)
print("Already existing images:", skipped)
print("Failed:", failed)
print("Total products:", products.count())
