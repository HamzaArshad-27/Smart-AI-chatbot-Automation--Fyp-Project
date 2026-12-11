"""Deterministic parsing and validation of seller-supplied listing values."""
import re
from decimal import Decimal, InvalidOperation

from django.core.exceptions import ValidationError
from django.utils.html import strip_tags

from apps.products.forms import ProductForm
from apps.products.models import Category
from apps.products.services.product_service import AI_ATTRIBUTES

FIELDS = tuple(ProductForm._meta.fields) + AI_ATTRIBUTES
COMMERCIAL = {'price', 'compare_price', 'cost_per_item', 'stock_quantity', 'low_stock_threshold',
              'sku', 'barcode', 'weight', 'dimensions', 'is_active', 'is_featured', 'is_digital'}
ALIASES = {
    'seo title': 'seo_title', 'seo description': 'seo_description',
    'short description': 'short_description', 'compare price': 'compare_price',
    'cost per item': 'cost_per_item', 'cost': 'cost_per_item',
    'low stock threshold': 'low_stock_threshold', 'stock quantity': 'stock_quantity',
    'stock': 'stock_quantity', 'quantity': 'stock_quantity', 'selling price': 'price',
    'price': 'price', 'name': 'name', 'title': 'name', 'category': 'category',
    'description': 'description', 'sku': 'sku', 'barcode': 'barcode', 'weight': 'weight',
    'dimensions': 'dimensions', 'active': 'is_active', 'featured': 'is_featured', 'digital': 'is_digital',
    'brand': 'brand', 'model': 'model', 'color': 'color', 'material': 'material', 'product type': 'product_type',
}
CONFIRMATIONS = {'publish', 'publish product', 'publish this product', 'create product', 'confirm', 'yes, create it', 'yes create it'}
SAVE_REQUESTS = {'save', 'save it', 'save draft', 'save as draft', 'save product'}
MONEY_FIELDS = {'price', 'compare_price', 'cost_per_item'}


def assert_draft_currency(text, currency):
    if not currency or not isinstance(text, str):
        return
    tokens = re.findall(r'(?<![A-Za-z])(?:USD|PKR|SAR|AED|EUR|GBP|Rs\.?)(?=\b|\d)|[$€£]', text, re.I)
    aliases = {'$': 'USD', '€': 'EUR', '£': 'GBP', 'RS': 'PKR'}
    for token in tokens:
        code = aliases.get(token.upper().rstrip('.'), token.upper())
        if code != currency:
            raise ValidationError(f'Enter prices in {currency}, the currency for this draft. Foreign-currency amounts are not converted from chat.')


def plain(value, limit):
    if not isinstance(value, str):
        raise ValidationError('Use a text value.')
    result = strip_tags(value).strip()
    if len(result) > limit:
        raise ValidationError(f'Use at most {limit} characters.')
    return result


def normalize_field(field, value, currency=None):
    if field not in FIELDS:
        raise ValidationError('Unknown product field.')
    if field in AI_ATTRIBUTES:
        return plain(value, 200)
    if field == 'category':
        if isinstance(value, bool):
            raise ValidationError('Choose an existing active category.')
        categories = Category.objects.filter(is_active=True)
        if str(value).isdigit():
            category = categories.filter(pk=int(value)).first()
        else:
            category = categories.filter(name__iexact=str(value).strip()).first()
        if not category:
            raise ValidationError('Choose one of the available active categories.')
        return category.pk
    if field in {'is_active', 'is_featured', 'is_digital'}:
        if isinstance(value, bool):
            return value
        if str(value).lower().strip() in {'yes', 'true', 'on', '1', 'active'}:
            return True
        if str(value).lower().strip() in {'no', 'false', 'off', '0', 'inactive'}:
            return False
        raise ValidationError('Use yes or no.')
    if field in {'stock_quantity', 'low_stock_threshold'}:
        if isinstance(value, bool) or not re.fullmatch(r'\d+', str(value).strip()):
            raise ValidationError('Use a whole, non-negative quantity.')
        number = int(value)
        if number > 2147483647:
            raise ValidationError('Quantity is too large.')
        return number
    if field in {'price', 'compare_price', 'cost_per_item', 'weight'}:
        if value in (None, '') and field in {'compare_price', 'weight'}:
            return None
        if isinstance(value, bool):
            raise ValidationError('Use a numeric amount.')
        cleaned = str(value).strip()
        if field in MONEY_FIELDS:
            assert_draft_currency(cleaned, currency)
            cleaned = re.sub(r'^(?:USD|PKR|SAR|AED|EUR|GBP|Rs\.?|\$|€|£)\s*', '', cleaned, flags=re.I)
        try:
            number = Decimal(cleaned)
            if not number.is_finite() or number < 0:
                raise InvalidOperation
        except InvalidOperation as exc:
            raise ValidationError('Use a finite, non-negative amount.') from exc
        # Reuse actual ProductForm field constraints (digits/decimal places).
        number = ProductForm().fields[field].clean(number)
        return str(number)
    model_field = ProductForm().fields[field]
    return plain(value, getattr(model_field, 'max_length', None) or 10000)


def parse_text(message, awaiting=None):
    lowered = message.lower().strip().rstrip('.!')
    if lowered in CONFIRMATIONS:
        return 'CREATE_PRODUCT', {}
    if lowered in SAVE_REQUESTS:
        return 'SAVE_DRAFT', {}
    removal = re.fullmatch(r'(?:remove|clear) (?:the )?(.+?)(?: field)?', lowered)
    if removal and removal.group(1) in ALIASES:
        return 'REMOVE_FIELD', {ALIASES[removal.group(1)]: None}
    if lowered in {'cancel', 'cancel draft', 'discard'}:
        return 'CANCEL_DRAFT', {}
    if lowered in {'start over', 'restart', 'new product'}:
        return 'START_OVER', {}
    if lowered in {'show draft', 'preview', 'review', 'show product'}:
        return 'SHOW_DRAFT', {}
    if lowered in {'skip uncertain fields', 'skip optional fields'}:
        return 'SKIP_REVIEWS', {}
    if awaiting in AI_ATTRIBUTES:
        if lowered in {'yes', 'use it', 'confirm value'}:
            return 'CONFIRM_VALUE', {}
        if lowered in {'no', 'skip', 'leave blank', 'unknown', 'not sure', 'unsure', "i don't know"}:
            return 'REJECT_VALUE', {}
    if lowered in {'yes', 'use that category', 'confirm category'} and awaiting == 'category':
        return 'CONFIRM_CATEGORY', {}
    if lowered in {'no', 'reject category', "that's not right"} and awaiting == 'category':
        return 'REJECT_CATEGORY', {}
    if lowered in {'use that title', 'use that name', 'use that description', 'use generated description'}:
        return 'SHOW_DRAFT', {}
    if lowered in {'set it as active', 'make it active', 'set as active'}:
        return 'UPDATE_FIELD', {'is_active': True}
    if lowered in {'set it as inactive', 'make it inactive', 'set as inactive'}:
        return 'UPDATE_FIELD', {'is_active': False}
    for alias, field in ALIASES.items():
        pattern = r'^(?:(?:change|set|update|make)(?:\s+the)?\s+)?' + re.escape(alias)
        pattern += r'\s*(?:(?:should be|is|to|as|=|:)\s*|\s+)(.+)$'
        match = re.match(pattern, message.strip(), re.I)
        if match:
            return 'UPDATE_FIELD', {field: match.group(1).strip()}
    match = re.search(r"(?:put it|put this)(?: under| in)\s+(.+)$", message, re.I)
    if match:
        return 'UPDATE_FIELD', {'category': match.group(1).strip()}
    if awaiting and (awaiting in {'price', 'stock_quantity', 'name', 'description', 'category'} | set(AI_ATTRIBUTES)):
        # Bare replies answer the currently requested field, not arbitrary commands.
        if awaiting in {'price', 'stock_quantity'} and not re.fullmatch(r'[\w.$€£\s+-]+', message):
            return 'UNKNOWN', {}
        if not re.search(r'\b(change|shorter|remove|show|help|what|how)\b', lowered):
            return 'ADD_FIELD_VALUE', {awaiting: message.strip()}
    return 'UNKNOWN', {}


def apply_updates(data, updates, currency=None):
    if not isinstance(updates, dict) or not updates or len(updates) > len(FIELDS):
        raise ValidationError('Provide a field and a value to change.')
    removed = {field for field, value in updates.items() if value is None}
    if removed - set(FIELDS):
        raise ValidationError('Unknown product field.')
    clean = {field: normalize_field(field, value, currency) for field, value in updates.items() if field not in removed}
    data = {field: value for field, value in data.items() if field not in removed}
    merged = {**data, **clean}
    if merged.get('price') is not None and merged.get('compare_price') not in (None, ''):
        if Decimal(str(merged['compare_price'])) <= Decimal(str(merged['price'])):
            raise ValidationError('Compare price must be greater than selling price.')
    return merged
