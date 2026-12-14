"""Live, bounded, public catalog retrieval and serialization shared by buyer AI."""
from collections import defaultdict
from decimal import Decimal, ROUND_HALF_UP
import re
from django.contrib.postgres.search import SearchQuery, SearchVector
from django.db import connection
from django.db.models import Avg, Count, F, OuterRef, Prefetch, Q, Subquery, Window
from django.db.models.functions import Coalesce, RowNumber, Substr
from django.urls import reverse
from django.utils.html import strip_tags

from apps.products.models import Category, ProductImage, ProductReview
from apps.products.services.product_service import storefront_products
from apps.ai_assistant.models import UserProductInterest
from apps.core.currency import CURRENCY_RATES, CURRENCY_SYMBOLS

CANDIDATE_LIMIT = 16
QUERY_SYNONYMS = {
    'shoe': ('shoe','boot','sneaker'), 'footwear': ('shoe','boot','sneaker','footwear'),
    'laptop': ('laptop','notebook'), 'tv': ('tv','television'),
}


def public_products():
    return storefront_products()


def with_card_details(rows):
    reviews = (ProductReview.objects.filter(product_id=OuterRef('pk'), is_approved=True)
               .order_by().values('product_id').annotate(rating=Avg('rating'), count=Count('pk')))
    return rows.annotate(
        approved_rating=Subquery(reviews.values('rating')),
        approved_count=Coalesce(Subquery(reviews.values('count')), 0),
    ).select_related('category').prefetch_related(
        Prefetch('images', queryset=ProductImage.objects.order_by('-is_main','order','pk'))
    )


def category_descendants(name, *, categories=None):
    categories = categories if categories is not None else Category.objects.filter(is_active=True).values_list('id', 'name', 'parent_id')
    children = defaultdict(list)
    roots = []
    for pk, label, parent in categories:
        children[parent].append(pk)
        if label.casefold() == name.casefold():
            roots.append(pk)
    visited = set()
    while roots:
        pk = roots.pop()
        if pk not in visited:
            visited.add(pk)
            roots.extend(children[pk])
    return sorted(visited)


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


def matching_products(constraints, *, ids=None, exclude=(), sort='relevance', available=True,
                      categories=None, ranked_only=False):
    rows = public_products()
    if constraints.get('stock') == 'out_of_stock':
        rows = rows.filter(stock_quantity__lte=0)
    elif available or constraints.get('stock') == 'in_stock':
        # Checkout currently applies this rule to physical AND digital items.
        rows = rows.filter(stock_quantity__gt=0)
    if ids is not None:
        rows = rows.filter(pk__in=ids)
    if exclude:
        rows = rows.exclude(pk__in=exclude)
    for field in ('brand','material'):
        if constraints.get(field):
            rows = rows.filter(**{f'attributes__{field}__icontains':constraints[field]})
    if color := constraints.get('color'):
        color_word = rf'(^|[^A-Za-z0-9]){re.escape(color)}($|[^A-Za-z0-9])'
        rows = rows.filter(Q(attributes__color__iregex=color_word) | Q(name__iregex=color_word))
    if constraints.get('category'):
        rows = rows.filter(category_id__in=category_descendants(constraints['category'], categories=categories))
    for bound, inclusive, exclusive in (('min_usd', 'price__gte', 'price__gt'), ('max_usd', 'price__lte', 'price__lt')):
        if constraints.get(bound) is not None:
            lookup = exclusive if constraints.get(f'{bound}_exclusive') else inclusive
            rows = rows.filter(**{lookup: Decimal(constraints[bound])})
    if constraints.get('exact_name'):
        rows = rows.filter(name__iexact=constraints['exact_name'])
    if feature := constraints.get('required_feature'):
        rows = rows.filter(Q(name__icontains=feature) | Q(description__icontains=feature)
                           | Q(short_description__icontains=feature) | Q(attributes__icontains=feature))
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
    if sort == 'sales' and ranked_only:
        rows = rows.filter(total_sold__gt=0)
    if sort == 'rating' and ids is None and ranked_only:
        approved = ProductReview.objects.filter(is_approved=True).order_by().values('product_id')
        rows = rows.filter(pk__in=approved)
    return rows


def retrieve_products(constraints, *, user=None, ids=None, exclude=(), sort='relevance', available=True,
                      categories=None, limit=CANDIDATE_LIMIT, cards=True, ranked_only=False, use_case=None):
    rows = matching_products(constraints, ids=ids, exclude=exclude, sort=sort, available=available,
                             categories=categories, ranked_only=ranked_only)
    rows = with_card_details(rows) if cards else rows.select_related('category')
    orders = {'price_asc':['price','pk'], 'price_desc':['-price','pk'],
              'rating':[F('approved_rating').desc(nulls_last=True), '-approved_count','pk'],
              'sales':['-total_sold','pk']}
    order = orders.get(sort, ['-is_featured', 'pk'])
    if ids is None and sort == 'relevance' and constraints.get('query'):
        rows = rows.alias(exact_name=Q(name__iexact=constraints['query']))
        order = ['-exact_name', *order]
    if ids is None and sort == 'relevance' and use_case:
        tokens = [term for term in re.findall(r'[^\W\d_]{4,}', use_case.casefold())
                  if term not in {'mainly', 'something', 'looking', 'everyday', 'mostly'}][:4]
        if tokens:
            purpose_match = Q()
            for term in tokens:
                purpose_match |= Q(name__icontains=term) | Q(description__icontains=term) | Q(short_description__icontains=term)
            rows = rows.alias(matches_purpose=purpose_match)
            order = ['-matches_purpose', *order]
    products = list(rows.order_by(*order)[:min(limit, CANDIDATE_LIMIT)])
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


def approved_feedback(product_ids, sample_size=5):
    """Read at most five recent approved excerpts per currently visible listing."""
    visible_ids = public_products().filter(pk__in=product_ids).values('pk')
    rows = (ProductReview.objects.filter(product_id__in=visible_ids, is_approved=True)
            .exclude(comment='')
            .annotate(position=Window(RowNumber(), partition_by=[F('product_id')],
                                      order_by=[F('created_at').desc(), F('pk').desc()]),
                      excerpt=Substr('comment', 1, 280))
            .filter(position__lte=sample_size).order_by('product_id', 'position')
            .values('pk', 'product_id', 'excerpt'))
    feedback = defaultdict(list)
    for row in rows:
        excerpt = ' '.join(strip_tags(row['excerpt']).split())
        excerpt = re.sub(r'https?://\S+|\S+@\S+', '[redacted]', excerpt, flags=re.I)
        if excerpt:
            feedback[row['product_id']].append({'id': row['pk'], 'excerpt': excerpt})
    return dict(feedback)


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
