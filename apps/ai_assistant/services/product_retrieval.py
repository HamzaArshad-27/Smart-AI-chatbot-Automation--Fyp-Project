"""Live, bounded, public catalog retrieval and serialization shared by buyer AI."""
from decimal import Decimal, ROUND_HALF_UP
from django.contrib.postgres.search import SearchQuery, SearchVector
from django.db import connection
from django.db.models import Avg, Count, F, Q, Prefetch
from django.urls import reverse
from django.utils.html import strip_tags

from apps.products.models import ProductImage
from apps.products.services.product_service import storefront_products
from apps.ai_assistant.models import UserProductInterest
from apps.core.currency import CURRENCY_RATES, CURRENCY_SYMBOLS

CANDIDATE_LIMIT = 16
QUERY_SYNONYMS = {
    'shoe': ('shoe','boot','sneaker'), 'footwear': ('shoe','boot','sneaker','footwear'),
    'laptop': ('laptop','notebook'), 'tv': ('tv','television'),
}


def public_products():
    # Company-created products may legitimately have no employee seller.
    return storefront_products().filter(
        category__is_active=True, company__is_active=True,
        company__user__is_active=True,
        company__user__is_approved=True,
    ).filter(Q(seller__isnull=True) | Q(
        seller__is_active=True, seller__user__is_active=True, seller__user__is_approved=True,
        seller__company_id=F('company_id'),
    ))


def reviewed_products():
    return public_products().annotate(
        approved_rating=Avg('reviews__rating', filter=Q(reviews__is_approved=True)),
        approved_count=Count('reviews', filter=Q(reviews__is_approved=True)),
    ).select_related('category').prefetch_related(
        Prefetch('images', queryset=ProductImage.objects.order_by('-is_main','order','pk'))
    )


def money(amount, currency):
    return (Decimal(str(amount)) * Decimal(str(CURRENCY_RATES[currency]))).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)


def serialize_product(product, currency='USD'):
    currency = currency if currency in CURRENCY_RATES else 'USD'
    amount = money(product.price, currency)
    count = int(getattr(product, 'approved_count', 0))
    rating = float(getattr(product, 'approved_rating', 0) or 0) if count else None
    images = list(product.images.all())
    image = images[0].image.url if images and images[0].image else None
    attrs = product.attributes if isinstance(product.attributes, dict) else {}
    public_attributes = {key: strip_tags(attrs[key]).strip()[:200]
                         for key in ('brand', 'model', 'color', 'material', 'product_type')
                         if isinstance(attrs.get(key), str) and strip_tags(attrs[key]).strip()}
    if product.weight is not None:public_attributes['weight_kg']=str(product.weight)
    if product.dimensions:public_attributes['dimensions']=product.dimensions[:100]
    return {
        'id': product.pk, 'name': product.name, 'price': str(amount), 'currency': currency,
        'display_price': f'{CURRENCY_SYMBOLS[currency]} {amount:,.2f} {currency}',
        'conversion_note': 'Configured application rate; not live FX.' if currency != 'USD' else '',
        'url': reverse('products:detail', kwargs={'slug':product.slug}),
        'category':product.category.name, 'image':image,
        'rating':rating, 'review_count':count,
        'rating_label':f'{rating:.2f}/5 ({count} approved reviews)' if count else 'Unrated',
        'in_stock':product.stock_quantity > 0, 'stock_quantity':max(0,product.stock_quantity),
        'availability':'In stock' if product.stock_quantity > 0 else 'Out of stock',
        'attributes':public_attributes,
        'description':strip_tags(product.description)[:900],
        'recorded_order_units':max(0, product.total_sold),
        'sales_basis':'Cumulative recorded net order units; not verified paid sales.',
        'is_featured':product.is_featured,
        'compare_price':str(money(product.compare_price,currency)) if product.compare_price and product.compare_price > product.price else None,
    }


def retrieve_products(constraints, *, user=None, ids=None, exclude=(), sort='relevance', available=True):
    rows = reviewed_products()
    if available:
        # Checkout currently applies this rule to physical AND digital items.
        rows = rows.filter(stock_quantity__gt=0)
    if ids is not None:
        rows = rows.filter(pk__in=ids)
    if exclude:
        rows = rows.exclude(pk__in=exclude)
    for field in ('brand','color','material'):
        if constraints.get(field):
            rows = rows.filter(**{f'attributes__{field}__icontains':constraints[field]})
    if constraints.get('category'):
        rows = rows.filter(category__name__iexact=constraints['category'])
    if constraints.get('min_usd') is not None:
        rows = rows.filter(price__gte=Decimal(constraints['min_usd']))
    if constraints.get('max_usd') is not None:
        rows = rows.filter(price__lte=Decimal(constraints['max_usd']))
    tokens = constraints.get('query', '').split()[:8]
    postgres = connection.vendor == 'postgresql'
    if tokens and postgres:
        rows = rows.alias(search_document=SearchVector('name', 'description', 'short_description', config='english'))
    for token in tokens:
        token = token.lower().strip('.,!?')
        if not token:
            continue
        if len(token)>4 and token.endswith('ies'):token=token[:-3]+'y'
        elif len(token)>3 and token.endswith('s'):token=token[:-1]
        term = Q()
        for variant in QUERY_SYNONYMS.get(token,(token,)):
            if postgres:
                term |= Q(search_document=SearchQuery(variant, config='english', search_type='plain'))
            term |= (Q(name__icontains=variant) | Q(description__icontains=variant)
                     | Q(short_description__icontains=variant) | Q(category__name__icontains=variant))
            for field in ('brand','model','color','material','product_type'):
                term |= Q(**{f'attributes__{field}__icontains':variant})
        rows = rows.filter(term)
    if sort == 'featured':
        rows = rows.filter(is_featured=True)
    if sort == 'sales':
        rows = rows.filter(total_sold__gt=0)
    orders = {'price_asc':['price','pk'], 'price_desc':['-price','pk'],
              'rating':['-approved_rating','-approved_count','pk'], 'sales':['-total_sold','pk']}
    if sort == 'rating' and ids is None:
        rows = rows.filter(approved_count__gt=0)
    products = list(rows.order_by(*orders.get(sort,['-is_featured','-approved_count','pk']))[:CANDIDATE_LIMIT])
    if user and sort == 'relevance' and products:
        interests = UserProductInterest.objects.filter(user=user,product_id__in=[p.pk for p in products]).values('product_id','interest_type','weight')[:100]
        boosts = {}
        for interest in interests:
            boosts[interest['product_id']] = boosts.get(interest['product_id'],0) + min(3,interest['weight']) * {'like':1,'view':0.1,'dislike':-2}[interest['interest_type']]
        # Bounded boost only within already matching database candidates.
        products.sort(key=lambda p:boosts.get(p.pk,0),reverse=True)
    if ids is not None:
        products.sort(key=lambda p:list(ids).index(p.pk))
    return products


# Compatibility functions for offline/legacy consumers; the active graph uses
# retrieve_products with validated constraints, never JSONTrainer.
def search_products(query_text, limit=10):
    return retrieve_products({'query':query_text})[:limit]


def rank_products_for_user(user, query_text, limit=5):
    return retrieve_products({'query':query_text},user=user)[:limit]


def get_user_interest_products(user, limit=8):
    ids=list(UserProductInterest.objects.filter(user=user,interest_type__in=['view','like']).values_list('product_id',flat=True)[:30])
    return retrieve_products({},ids=list(dict.fromkeys(ids)))[:limit]


def serialize_products(products, currency='USD'):
    return [serialize_product(p,currency) for p in products]
