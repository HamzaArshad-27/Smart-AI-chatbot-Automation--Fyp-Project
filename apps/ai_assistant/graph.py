"""Read-only buyer graph: understand -> retrieve -> grounded answer."""
import logging
import re
import time
from decimal import Decimal
from typing import TypedDict

from django.conf import settings
from langgraph.graph import END, StateGraph

from .buyer_prompts import BUYER_SYSTEM_PROMPT, UNDERSTANDING_PROMPT
from .services.buyer_schema import BuyerPlan
from .services.ollama_client import OllamaClient, OllamaClientError
from .services.product_retrieval import retrieve_products, serialize_products
from .services.local_runtime import inference_budget
from apps.core.currency import CURRENCY_RATES
from apps.products.models import Category

logger = logging.getLogger(__name__)


class AssistantState(TypedDict, total=False):
    user: object
    message: str
    history: list
    constraints: dict
    previous_ids: list
    focused_ids: list
    resolved_ids: list
    currency: str
    plan: object
    candidates: list
    facts: list
    categories: list
    response: str
    suggestions: list
    previous_question: str
    missing_references: bool
    retrieval_message: str


BUDGET = re.compile(
    r'\b(under|below|up to|at most|less than|over|above|at least|more than)\s*'
    r'(USD|PKR|SAR|AED|EUR|GBP|Rs\.?|[$\u20ac\u00a3])?\s*(\d[\d,]{0,11}(?:\.\d{1,2})?)'
    r'\s*(USD|PKR|SAR|AED|EUR|GBP|Rs\.?)?\b', re.I,
)
ORDINAL = re.compile(r'\b(first|second|third|fourth)\b', re.I)


def fallback_plan(message, categories, previous):
    lower = message.lower().strip(' .!?')
    if lower in {'hi', 'hello', 'hey', 'salam', 'assalamualaikum'}:
        return BuyerPlan(intent='greeting')
    if re.search(r'\b(my order|my account|order status|cancel my)\b', lower):
        return BuyerPlan(intent='order')
    if re.search(r'\bcategories\b', lower):
        return BuyerPlan(intent='categories')
    if re.search(r'\b(highest.rated|top.rated|best rated)\b', lower):
        return BuyerPlan(intent='top_rated')
    if re.search(r'\b(best.?sell(?:ers|ing)|most sold)\b', lower):
        return BuyerPlan(intent='bestsellers')
    if previous and re.search(r'\b(compare|better rated|which|than the|those two)\b', lower):
        return BuyerPlan(intent='compare')
    if previous and re.search(r'\b(alternative|cheaper|in.stock|that brand)\b', lower):
        return BuyerPlan(intent='refine')
    category = next((name for name in sorted(categories, key=len, reverse=True)
                     if re.search(r'(?<!\w)' + re.escape(name.lower()) + r'(?!\w)', lower)), None)
    if category:
        return BuyerPlan(intent='search', category=category)
    query = re.sub(r'^(?:show me|find me|find|looking for|i need|i want)\s+', '', BUDGET.sub('', lower)).strip()
    if query and len(query) <= 100 and len(query.split()) <= 6:
        return BuyerPlan(intent='search', query=query)
    return BuyerPlan(intent='clarify')


def understand(state):
    categories = list(Category.objects.filter(is_active=True).order_by('name', 'pk').values_list('name', flat=True)[:40])
    message, previous = state['message'], state.get('previous_ids', [])[:4]
    fallback = fallback_plan(message, categories, previous)
    plan = fallback
    if fallback.intent not in ('greeting', 'order'):
        try:
            with inference_budget(settings.BUYER_CHAT_TIMEOUT):
                plan = OllamaClient().chat_json(BUYER_SYSTEM_PROMPT + '\n\n' + UNDERSTANDING_PROMPT, {
                    'message': message, 'recent_history': [row for row in state.get('history', [])[-6:] if row['role'] == 'user'],
                    'shopping_context': state.get('constraints', {}), 'currency': state['currency'],
                    'previous_product_positions': list(range(1, len(previous) + 1)),
                    'focused_positions': [previous.index(pk) + 1 for pk in state.get('focused_ids', []) if pk in previous],
                    'active_categories': categories,
                }, BuyerPlan, max_tokens=300)
        except OllamaClientError:
            logger.info('buyer_plan provider fallback')
    updates = {'reset': plan.reset and bool(re.search(r'\b(new search|start over|instead show|forget)\b', message, re.I))}
    if fallback.category:
        updates['category'] = fallback.category
    elif plan.category and plan.category.casefold() not in {name.casefold() for name in categories}:
        updates.update(category=None, query=plan.query or plan.category)
    budget = BUDGET.search(message)
    if budget:
        direction, prefix, amount, suffix = budget.groups()
        budgets = {'$': 'USD', '\u20ac': 'EUR', '\u00a3': 'GBP', 'RS': 'PKR'}
        code = (prefix or suffix or state['currency']).upper().rstrip('.')
        field = 'min_price' if direction.casefold() in {'over', 'above', 'at least', 'more than'} else 'max_price'
        updates.update({field: amount.replace(',', ''), 'currency': budgets.get(code, code)})
    if previous:
        positions = ['first', 'second', 'third', 'fourth']
        refs = [positions.index(word.lower()) + 1 for word in ORDINAL.findall(message)]
        if re.search(r'\bfirst two\b', message, re.I):
            refs = [1, 2]
        if refs or fallback.intent == 'compare':
            updates.update(intent='compare' if len(refs) > 1 or fallback.intent == 'compare' else 'detail',
                           reference_indices=list(dict.fromkeys(refs)) or plan.reference_indices,
                           cheaper=False, exclude_previous=False, reset=False)
            if not refs and re.search(r'\b(those|these) two\b', message, re.I):
                updates['reference_indices'] = [previous.index(pk) + 1 for pk in state.get('focused_ids', [])[:2]
                                                if pk in previous] or [1, 2]
            if re.search(r'better rated|reviews|higher rated', message, re.I):
                updates['sort'] = 'rating'
            elif re.search(r'cheap|price|cost', message, re.I):
                updates['sort'] = 'price_asc'
        if re.search(r'\balternatives?\b', message, re.I):
            updates.update(intent='refine', exclude_previous=True, reset=False, reference_indices=[])
        if re.search(r'\bthat brand\b', message, re.I):
            updates.update(intent='refine', reset=False)
        if fallback.intent == 'refine' and re.search(r'\bcheaper\b', message, re.I) and updates.get('intent', plan.intent) not in ('compare', 'detail'):
            updates.update(intent='refine', cheaper=True, exclude_previous=True, sort='price_asc')
    plan = plan.model_copy(update=updates)
    logger.info('buyer_plan intent=%s cheaper=%s references=%s', plan.intent, plan.cheaper, len(plan.reference_indices))
    return {'plan': plan, 'categories': categories}


def retrieve(state):
    started = time.monotonic()
    plan = state['plan']
    previous = state.get('previous_ids', [])[:4]
    focused = [pk for pk in state.get('focused_ids', [])[:4] if pk in previous]
    constraints = {} if plan.reset else dict(state.get('constraints',{}))
    currency = plan.currency or state.get('currency','USD')
    if currency not in CURRENCY_RATES:
        currency = 'USD'
    reference_turn = plan.intent in ('compare', 'detail')
    if not reference_turn:
        for field in ('query', 'category', 'brand', 'color', 'material'):
            value = getattr(plan, field)
            if value:
                constraints[field] = value.strip()
    for field in ('min','max'):
        value = getattr(plan,f'{field}_price')
        if value is not None and not reference_turn:
            # Do not round the maximum upward and admit products over the budget.
            constraints[f'{field}_usd'] = format(Decimal(value) / Decimal(str(CURRENCY_RATES[currency])), 'f')
    if (constraints.get('min_usd') and constraints.get('max_usd')
            and Decimal(constraints['min_usd']) > Decimal(constraints['max_usd'])):
        return {'constraints': state.get('constraints', {}), 'currency': currency, 'facts': [],
                'retrieval_message': 'Please enter a budget with the lower amount first.'}
    if previous and re.search(r'\bthat brand\b', state['message'], re.I):
        rows = retrieve_products({}, ids=focused or previous, available=False)
        brands = [row.attributes.get('brand') if isinstance(row.attributes, dict) else None for row in rows]
        if not brands or any(not isinstance(brand, str) or not brand.strip() for brand in brands) or len({brand.casefold() for brand in brands}) != 1:
            return {'constraints': constraints, 'currency': currency, 'facts': [],
                    'retrieval_message': 'Which brand should I look for?'}
        constraints['brand'] = brands[0][:200]
    if plan.cheaper and previous:
        previous_rows = retrieve_products({},ids=focused or previous,available=False)
        if previous_rows:
            ceiling = min(p.price for p in previous_rows) - Decimal('0.01')
            if constraints.get('max_usd'):
                ceiling = min(ceiling, Decimal(constraints['max_usd']))
            constraints['max_usd'] = str(ceiling)
    sort = {'top_rated':'rating','bestsellers':'sales','featured':'featured'}.get(plan.intent,plan.sort)
    ids = None
    if plan.intent in ('compare','detail'):
        focused_refs = [previous.index(pk) + 1 for pk in focused] if len(focused) >= 2 or plan.intent == 'detail' else []
        refs = plan.reference_indices or focused_refs or list(range(1,len(previous)+1))
        ids = [previous[i-1] for i in refs if i <= len(previous)]
    else:
        refs = []
    products = []
    if plan.intent in ('search','refine','compare','detail','top_rated','bestsellers','featured'):
        # References refer to specific products, not a newly narrowed query.
        products = retrieve_products({} if ids is not None else constraints, user=state['user'],
                                     ids=ids, exclude=previous if plan.exclude_previous else (),
                                     sort=sort, available=plan.intent not in ('compare','detail'))
    facts = serialize_products(products,currency)
    categories = state.get('categories',[]) if plan.intent == 'categories' else []
    logger.info('buyer_retrieval completed elapsed=%.4f candidates=%s',time.monotonic()-started,len(facts))
    return {'constraints':constraints,'currency':currency,'candidates':products,'facts':facts,'categories':categories,
            'resolved_ids': ids or [],
            'missing_references': bool(reference_turn and len(facts) < len(refs))}


def factual_fallback(facts, prefix='Here are the verified matching listings:'):
    if not facts:
        return 'The current catalog has no available products matching those constraints. Would you like to broaden the search?'
    return prefix + '\n' + '\n'.join(
        f"{p['name']} — {p['display_price']}; {p['rating_label']}; {p['availability']}."
        for p in facts[:4]
    )


def answer(state):
    plan, facts = state['plan'], state['facts'][:4]
    simple = {
        'greeting': 'Hi! What are you shopping for?',
        'thanks': 'You’re welcome.',
        'farewell': 'Take care!',
        'order': 'For help with an order, open My Orders or contact support.',
        'clarify': 'What type of product are you looking for?',
    }
    if plan.intent in simple:
        return {'response': simple[plan.intent], 'suggestions': []}
    if plan.intent == 'categories':
        return {'response': '\n'.join(state['categories'][:12]) or 'No active categories are available.', 'suggestions': []}
    if state.get('retrieval_message'):
        return {'response': state['retrieval_message'], 'suggestions': []}
    if not facts:
        if plan.intent in ('compare', 'detail'):
            text = ('The referenced listings are no longer available.' if state.get('previous_ids')
                    else 'Which product listing would you like to discuss?')
        elif plan.intent == 'top_rated':
            text = 'No available matching products have approved reviews.'
        elif plan.intent == 'bestsellers':
            text = 'No available matching products have recorded net order units.'
        else:
            text = factual_fallback([])
        return {'response': text, 'suggestions': []}
    prefix = 'Here are the matching listings.'
    if plan.intent in ('compare', 'detail'):
        prefix = 'Here are the current listing details.'
        if state.get('missing_references'):
            prefix = 'One or more referenced listings are no longer available. Here are the listings I can still show.'
        if len(facts) > 1 and plan.sort == 'price_asc':
            lowest = min(Decimal(p['price']) for p in facts)
            cheapest = [p for p in facts if Decimal(p['price']) == lowest]
            prefix += (' ' + cheapest[0]['name'] + ' has the lowest price.' if len(cheapest) == 1
                       else ' The lowest price is shared by multiple listings.')
        if len(facts) > 1 and plan.sort == 'rating':
            rated = [p for p in facts if p['review_count']]
            if rated:
                highest = max(p['rating'] for p in rated)
                best = [p for p in rated if p['rating'] == highest]
                prefix += (' ' + best[0]['name'] + ' has the highest approved average.' if len(best) == 1
                           else ' Multiple listings share the highest approved average.')
            else:
                prefix += ' None of these listings have approved reviews.'
    if plan.intent == 'top_rated':
        prefix = 'Highest approved customer ratings.'
    if plan.intent == 'bestsellers':
        prefix = 'Ranked by cumulative net units recorded on orders.'
    lines = [prefix]
    feature = (plan.feature_question or '').strip().casefold()
    if (feature not in state['message'].casefold() or not re.fullmatch(r'[\w -]{1,40}', feature)
            or feature in {'price', 'stock', 'rating', 'reviews', 'availability'}):
        feature = ''
    feature = feature.replace(' ', '_')
    for product in facts:
        detail = f"{product['name']} · {product['display_price']} · {product['rating_label']} · {product['availability']}."
        if plan.intent == 'bestsellers':
            detail += f" Recorded net order units: {product['recorded_order_units']}."
        if feature:
            value = product['attributes'].get(feature)
            detail += f" {feature.replace('_', ' ').capitalize()}: {value or 'unavailable'}."
        elif plan.intent == 'compare' and product['attributes']:
            detail += ' ' + ', '.join(f"{key.replace('_', ' ')}: {value}" for key, value in product['attributes'].items()) + '.'
        lines.append(detail)
    return {'response': '\n'.join(lines), 'suggestions': facts}


def build_assistant_graph():
    builder = StateGraph(AssistantState)
    builder.add_node('understand',understand)
    builder.add_node('retrieve',retrieve)
    builder.add_node('answer',answer)
    builder.set_entry_point('understand')
    builder.add_edge('understand','retrieve')
    builder.add_edge('retrieve','answer')
    builder.add_edge('answer',END)
    return builder.compile()
