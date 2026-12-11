"""One validated creation path. Input money is in company/draft currency."""
import logging
import uuid
from decimal import Decimal, ROUND_HALF_UP

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.utils.text import slugify

from apps.core.currency import CURRENCY_RATES
from apps.products.forms import ProductForm
from apps.products.models import Category, Product, ProductImage

logger = logging.getLogger(__name__)
DEFAULTS = {'cost_per_item': '0', 'low_stock_threshold': 5, 'sku': '', 'barcode': '',
            'short_description': '', 'dimensions': '', 'is_active': True,
            'is_featured': False, 'is_digital': False}
AI_ATTRIBUTES = ('brand', 'model', 'color', 'material', 'product_type')


def storefront_products():
    return Product.objects.filter(is_active=True)


def product_fields(data):
    return {key: value for key, value in data.items() if key not in AI_ATTRIBUTES}


def validate_product_data(data, *, instance=None):
    payload = {**DEFAULTS, **data}
    if isinstance(payload.get('category'), Category):
        payload['category'] = payload['category'].pk
    allowed = set(ProductForm._meta.fields)
    if set(payload) - allowed:
        raise ValidationError('Unknown product fields supplied.')
    form = ProductForm(payload, instance=instance)
    form.fields['category'].queryset = form.fields['category'].queryset.filter(is_active=True)
    if not form.is_valid():
        raise ValidationError({key: [str(e) for e in errors] for key, errors in form.errors.items()})
    clean = form.cleaned_data
    for field in ('price', 'compare_price', 'cost_per_item', 'weight'):
        if clean.get(field) is not None and (not clean[field].is_finite() or clean[field] < 0):
            raise ValidationError({field: 'Use a finite, non-negative amount.'})
    threshold = clean.get('low_stock_threshold')
    if threshold is None:
        clean['low_stock_threshold'] = 5
    elif threshold < 0:
        raise ValidationError({'low_stock_threshold': 'Use a non-negative quantity.'})
    return clean


def create_product(*, company, product_data, seller=None, images=(), currency=None, attributes=None):
    if seller and (seller.company_id != company.pk or not seller.is_active or not seller.user.is_active):
        raise ValidationError('The seller does not belong to an active company account.')
    if not company.is_active:
        raise ValidationError('Company is inactive.')
    currency = currency or company.currency
    if currency not in CURRENCY_RATES:
        raise ValidationError('Unsupported company currency.')
    clean = validate_product_data(product_data)
    if attributes is not None:
        if (not isinstance(attributes, dict) or set(attributes) - set(AI_ATTRIBUTES)
                or any(not isinstance(value, str) or len(value) > 200 for value in attributes.values())):
            raise ValidationError('Invalid visual product attributes.')
        clean['attributes'] = attributes
    rate = Decimal(str(CURRENCY_RATES[currency]))
    for field in ('price', 'compare_price', 'cost_per_item'):
        if clean.get(field) is not None:
            clean[field] = (clean[field] / rate).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    if clean.get('compare_price') is not None and clean['compare_price'] <= clean['price']:
        raise ValidationError({'compare_price': 'Compare price must exceed selling price after conversion.'})
    base_slug = slugify(clean['name'])[:185] or 'product'
    saved_files = []
    try:
        with transaction.atomic():
            for attempt in range(4):
                slug = base_slug if attempt == 0 else f'{base_slug}-{uuid.uuid4().hex[:10]}'
                try:
                    with transaction.atomic():
                        product = Product(company=company, seller=seller, slug=slug, **clean)
                        # Full model validation includes max lengths and decimal constraints after conversion.
                        product.full_clean(validate_unique=False)
                        product.save()
                    break
                except IntegrityError:
                    if not Product.objects.filter(slug=slug).exists() or attempt == 3:
                        raise
            for index, image in enumerate(images):
                row = ProductImage(product=product, is_main=(index == 0), order=index)
                row.image.save(image.name, image, save=False)
                saved_files.append((row.image.storage, row.image.name))
                row.full_clean()
                row.save()
            return product
    except Exception:
        for storage, name in saved_files:
            try:
                storage.delete(name)
            except OSError:
                logger.warning('Unable to clean product image after rollback')
        raise


def create_product_for_seller(*, seller, product_data, image=None, currency=None):
    return create_product(company=seller.company, seller=seller, product_data=product_data,
                          images=[image] if image else [], currency=currency)


def create_product_from_ai_draft(*, seller, validated_data, images=(), publish=False, currency=None):
    # Activation is controlled by the explicit action, never by model/chat flags.
    if not isinstance(publish, bool):
        raise ValidationError('An explicit save or publish action is required.')
    data = {**product_fields(validated_data), 'is_active': publish}
    attributes = {key: validated_data[key] for key in AI_ATTRIBUTES if validated_data.get(key)}
    return create_product(company=seller.company, seller=seller, product_data=data,
                          images=images, currency=currency, attributes=attributes)


def publish_product_for_seller(*, seller, product):
    if (product.seller_id != seller.pk or product.company_id != seller.company_id
            or not seller.is_active or not seller.user.is_active or not seller.company.is_active):
        raise ValidationError('Product ownership or seller status changed.')
    data = {field: getattr(product, field) for field in ProductForm._meta.fields}
    data['is_active'] = True
    validate_product_data(data, instance=product)
    product.is_active = True
    product.full_clean()
    product.save(update_fields=['is_active', 'updated_at'])
    return product
