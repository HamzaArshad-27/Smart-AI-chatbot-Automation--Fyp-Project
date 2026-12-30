"""Read-only buyer graph: understand -> retrieve -> grounded answer."""
import logging
import re
import time
from decimal import Decimal
from typing import TypedDict

from django.conf import settings
from langgraph.graph import END, StateGraph

from .buyer_prompts import BUYER_SYSTEM_PROMPT, GENERAL_REPLY_PROMPT, UNDERSTANDING_PROMPT
from .services.buyer_guidance import (
    GUIDED_REQUEST, NEW_TOPIC, REQUIRED_FEATURE, SKIP_BUDGET, SKIP_PURPOSE,
    clarify_shopper, guided_product, question_reply, stated_purpose,
)
from .services.buyer_schema import BuyerPlan
from .services.buyer_requests import APPRECIATION, CATALOG_LIST, FRUSTRATION, MODEL_NUMBER, MODEL_QUESTION, color_request, stock_request
from .services.ollama_client import OllamaClient, OllamaClientError
from .services.product_retrieval import approved_feedback, matching_products, retrieve_products, serialize_products
from .services.local_runtime import inference_budget
from apps.core.currency import CURRENCY_RATES, CURRENCY_SYMBOLS
from apps.products.models import Category

logger = logging.getLogger(__name__)


class AssistantState(TypedDict, total=False):
    user: object
    message: str
    history: list
    constraints: dict
    previous_ids: list
    browse_ids: list
    focused_ids: list
    resolved_ids: list
    currency: str
    plan: object
    candidates: list
    facts: list
    categories: list
    category_tree: list
    topic: str
    last_intent: str | None
    offered_unranked: bool
    feedback: dict
    alternatives: list
    response: str
    suggestions: list
    previous_question: str
    missing_references: bool
    retrieval_message: str
    guidance: dict
    waiting_for: str
    pending_question: str
    quick_replies: list
    shopper_question: str
    literal_action: str
    lookup_text: str
    acknowledge: bool


MONEY_UNIT = r'(?:USD|PKR|SAR|AED|EUR|GBP|Rs\.?|[$\u20ac\u00a3])'
MONEY_NUMBER = r'\d[\d,]{0,11}(?:\.\d{1,2})?'
BUDGET = re.compile(
    r'\b(under|below|up to|at most|less than|over|above|at least|more than)\s*'
    rf'({MONEY_UNIT})?\s*({MONEY_NUMBER})\s*({MONEY_UNIT})?(?!\w|[.,]\d)', re.I,
)
RANGE_BUDGET = re.compile(
    rf'\bbetween\s*({MONEY_UNIT})?\s*({MONEY_NUMBER})\s*({MONEY_UNIT})?\s+and\s*'
    rf'({MONEY_UNIT})?\s*({MONEY_NUMBER})\s*({MONEY_UNIT})?(?!\w|[.,]\d)', re.I,
)
ORDINAL = re.compile(r'\b(first|second|third|fourth)\b', re.I)
FEEDBACK = re.compile(r'\b(feedback|what (?:do|did) (?:buyers|people|customers|reviewers) (?:say|think)|reviews? (?:for|of|on|say)|(?:show|read|see|any)(?:\s+\w+){0,3}\s+reviews?)\b', re.I)
CONTINUATION = re.compile(r'\b(same (?:category|budget|brand)|more like|alternatives?|cheaper ones|that brand)\b|^(?:only|also|what about)\b', re.I)
LOOKUP = re.compile(r'^(?:(?:can|could|would) you )?(?:show me|find me|find|looking for|i need|i want|do you have)\s+', re.I)
NAMED_COMPARISON = re.compile(r'^compare\s+(.{1,100}?)\s+(?:and|with|vs\.?|versus)\s+(.{1,100})$', re.I)
POPULAR = re.compile(r'\b(?:trending|popular)\b', re.I)
AFFIRMATIVE = re.compile(r'(?:yes|sure|okay|ok|go ahead)(?:\s*,?\s*(?:please|show me|show them|go ahead))*[.!]?', re.I)
IDENTITY = re.compile(
    r"(?:who are you|what(?:'s| is) your name|what can you do|how can you help(?: me)?|"
    r"(?:please )?introduce yourself|who is jinni?|are you (?:an ai|jinni?))", re.I,
)
INFORMATIONAL = re.compile(
    r"^(?:(?:please|can you|could you|would you)\s+)?"
    r"(?:explain |define |tell me (?:about|how|why|what|who|when|where|a joke|a story)\b|"
    r"what\b|how\b|why\b|who\b|when\b|where\b|give me an example\b)", re.I,
)
CATALOG_QUESTION = re.compile(
    r"\b(?:vendora|your (?:store|shop|products|catalog|return|shipping)|"
    r"my (?:order|account)|(?:store|return|refund|shipping|warranty) polic(?:y|ies)|"
    r"checkout|available|availability|(?:in|out of)[ -]stock|product (?:listings?|categories)|"
    r"categories(?!\s+of\b)|"
    r"do you (?:sell|have|carry)|what (?:options|products) (?:do|can) you|"
    r"(?:this|that|the) (?:listing|product|model|item)|(?:these|those) (?:two|ones|products)|"
    r"how much (?:is|are|does|do)|how many .*left|best[ -]?sell(?:er|ers|ing)|top[ -]rated)\b", re.I,
)
CATALOG_REFERENCE = re.compile(r'\b(?:this one|that one|which one|(?:first|second|third|fourth) (?:one|product|listing|item))\b', re.I)


def without_budget(message):
    return BUDGET.sub('', RANGE_BUDGET.sub('', message))


def explicit_budget(message, currency):
    aliases = {'$': 'USD', '€': 'EUR', '£': 'GBP', 'RS': 'PKR'}

    def unit(value):
        code = value.upper().rstrip('.')
        return aliases.get(code, code)

    match = RANGE_BUDGET.search(message)
    if match:
        before, low, after, next_before, high, next_after = match.groups()
        codes = {unit(value) for value in (before, after, next_before, next_after) if value}
        if len(codes) > 1:
            return None
        return {'min_price': low.replace(',', ''), 'max_price': high.replace(',', ''),
                'currency': next(iter(codes), currency)}
    match = BUDGET.search(message)
    if not match:
        return {}
    direction, prefix, amount, suffix = match.groups()
    if prefix and suffix and unit(prefix) != unit(suffix):
        return None
    field = 'min_price' if direction.casefold() in {'over', 'above', 'at least', 'more than'} else 'max_price'
    strict = direction.casefold() in {'under', 'below', 'less than', 'over', 'above', 'more than'}
    return {field: amount.replace(',', ''), 'currency': unit(prefix or suffix or currency),
            f'{field}_exclusive': strict}


def fallback_plan(message, categories, previous):
    lower = message.lower().strip(' .!?')
    if lower in {'hi', 'hello', 'hey', 'salam', 'assalamualaikum'}:
        return BuyerPlan(intent='greeting')
    if lower in {'thanks', 'thank you', 'thanks a lot', 'thank you so much'}:
        return BuyerPlan(intent='thanks')
    if lower in {'bye', 'goodbye', 'see you'}:
        return BuyerPlan(intent='farewell')
    if re.search(r'\b(my order|my account|order status|cancel my)\b', lower):
        return BuyerPlan(intent='order')
    category = next((name for name in sorted(categories, key=len, reverse=True)
                     if re.search(r'(?<!\w)' + re.escape(name.lower()) + r'(?!\w)', lower)), None)
    if FEEDBACK.search(lower):
        query = re.search(r'\breviews? (?:for|of|on)\s+(.+)', lower)
        return BuyerPlan(intent='feedback', query=query[1][:100] if query else None)
    pair = NAMED_COMPARISON.fullmatch(lower)
    if pair and not ORDINAL.search(lower):
        return BuyerPlan(intent='compare', comparison_queries=list(pair.groups()))
    if previous and re.search(r'\b(compare|better rated|higher rated|which one|which of (?:these|those|them)|than the|those two)\b', lower):
        return BuyerPlan(intent='compare')
    if previous and CONTINUATION.search(lower):
        return BuyerPlan(intent='refine')
    if previous and (ORDINAL.search(lower) or re.search(r'\b(it|this one|that one)\b', lower)):
        return BuyerPlan(intent='detail')
    if previous and not LOOKUP.match(lower) and re.search(r'\b(cheaper|in.stock)\b', lower):
        return BuyerPlan(intent='refine')
    if re.search(r'\bcategories\b', lower):
        return BuyerPlan(intent='categories')
    if re.search(r'\b(highest[ -]rated|highest ratings?|top[ -]rated|best rated)\b', lower):
        return BuyerPlan(intent='top_rated', category=category)
    if re.search(r'\b(best[ -]?sell(?:ers|ing)|most sold)\b', lower):
        return BuyerPlan(intent='bestsellers', category=category)
    if popular := POPULAR.search(lower):
        query = without_budget(lower[popular.end():]).strip(' .!?')
        generic = {'', 'products', 'items', 'listings', 'products please', 'items please'}
        return BuyerPlan(intent='trending', category=category,
                         query=None if category or query in generic or len(query) > 100 else query)
    if category:
        return BuyerPlan(intent='search', category=category)
    query = LOOKUP.sub('', without_budget(lower)).strip()
    if re.fullmatch(r'(?:browse |show all )?(?:all )?(?:products|items|the catalog)', query):
        return BuyerPlan(intent='search')
    if query and len(query) <= 100 and len(query.split()) <= 6:
        return BuyerPlan(intent='search', query=query)
    return BuyerPlan(intent='clarify')


def guided_followup(state, catalog, fallback):
    field = state.get('waiting_for')
    message = state['message'].strip()
    if field not in ('use_case', 'budget') or NEW_TOPIC.search(message) or replacement_lookup(message):
        return None
    if fallback.intent in ('greeting', 'thanks', 'farewell', 'order', 'feedback', 'compare',
                           'categories', 'trending', 'bestsellers', 'top_rated', 'featured'):
        return None
    guidance = dict(state.get('guidance') or {})
    guidance['answered'] = sorted(set(guidance.get('answered', ())) | {field})
    plan = BuyerPlan(intent='refine')
    if field == 'budget':
        if not SKIP_BUDGET.fullmatch(message):
            budget = explicit_budget(message, state['currency'])
            amount_only = re.fullmatch(
                rf'(?:(?:my budget is|i (?:can|could|want to) spend|about|around)\s+)?'
                rf'({MONEY_UNIT}?\s*{MONEY_NUMBER}\s*{MONEY_UNIT}?)'
                rf'(?:\s+(?:max(?:imum)?|tops))?\s*[.!?]?', message, re.I,
            )
            if budget == {} and amount_only:
                budget = explicit_budget('up to ' + amount_only[1].strip(), state['currency'])
            if not budget:
                return None
            plan = plan.model_copy(update={key: value for key, value in budget.items() if not key.endswith('_exclusive')})
    elif not SKIP_PURPOSE.fullmatch(message):
        if AFFIRMATIVE.fullmatch(message) or len(message.split()) > 12 or message.endswith('?'):
            return None
        budget = explicit_budget(message, state['currency'])
        purpose = without_budget(message).strip(' ,.!?')
        if purpose:
            guidance['use_case'] = stated_purpose(purpose) or purpose[:120]
        if budget:
            plan = plan.model_copy(update={key: value for key, value in budget.items() if not key.endswith('_exclusive')})
    return {**catalog, 'plan': plan, 'guidance': guidance}


def replacement_lookup(message):
    return LOOKUP.match(message) and not re.match(r'(?:it\b|one\b|to spend\b)', LOOKUP.sub('', message), re.I)


def literal_catalog_request(state, catalog):
    message = state['message'].strip(' .!?')
    previous = state.get('constraints', {})
    if CATALOG_LIST.fullmatch(message):
        return {**catalog, 'plan': BuyerPlan(intent='categories'), 'guidance': {}}
    if FRUSTRATION.search(message):
        last_question = next((row['content'] for row in reversed(state.get('history', [])) if row['role'] == 'user'), '')
        if name := stock_request(last_question):
            return {**catalog, 'plan': BuyerPlan(intent='detail'), 'literal_action': 'stock',
                    'lookup_text': name, 'acknowledge': True, 'guidance': {}}
        return {**catalog, 'plan': BuyerPlan(intent='clarify'), 'guidance': {},
                'retrieval_message': 'I may have misunderstood. Tell me the product name or model and I’ll check the listing.'}
    if match := MODEL_QUESTION.fullmatch(message):
        return {**catalog, 'plan': BuyerPlan(intent='detail'), 'literal_action': 'model',
                'lookup_text': (match[1] or '').strip(), 'guidance': {}}
    if name := stock_request(message):
        if MODEL_NUMBER.search(name) or matching_products({'exact_name': name}, available=False).exists():
            return {**catalog, 'plan': BuyerPlan(intent='detail'), 'literal_action': 'stock',
                    'lookup_text': name, 'guidance': {}}
    if request := color_request(without_budget(message), LOOKUP):
        item, color = request
        if item.casefold() in ('', 'any', 'one', 'ones', 'it', 'these', 'those'):
            item = ''
            if not (previous.get('query') or previous.get('category')):
                return {**catalog, 'plan': BuyerPlan(intent='clarify'),
                        'retrieval_message': f'What type of product would you like in {color}?'}
        topic = previous.get('query') or previous.get('category', '')
        same_topic = not item or item.casefold().rstrip('s') == topic.casefold().rstrip('s')
        budget = explicit_budget(message, state['currency'])
        if budget is None:
            return {**catalog, 'plan': BuyerPlan(intent='clarify'),
                    'retrieval_message': 'Which single currency should I use for your budget?'}
        plan = BuyerPlan(intent='refine' if same_topic else 'search', color=color,
                         query=None if same_topic else item[:100], reset=not same_topic)
        plan = plan.model_copy(update={key: value for key, value in budget.items() if not key.endswith('_exclusive')})
        return {**catalog, 'plan': plan, 'guidance': {}}
    return None


def understand(state):
    message = state['message']
    if APPRECIATION.fullmatch(message.strip()):
        return {'plan': BuyerPlan(intent='appreciation')}
    tree = list(Category.objects.filter(is_active=True).order_by('name', 'pk').values_list('pk', 'name', 'parent_id'))
    categories = [name for _, name, _ in tree]
    previous = state.get('previous_ids', [])[:4]
    catalog = {'categories': categories, 'category_tree': tree}
    wording = re.sub(r'^(?:hi|hey|hello)[,.!\s]+|[,\s]+jinni?[.!?]*$', '', message, flags=re.I)
    if IDENTITY.fullmatch(wording.strip(' .!?')):
        return {**catalog, 'plan': BuyerPlan(intent='identity')}
    if literal := literal_catalog_request(state, catalog):
        return literal
    fallback = fallback_plan(message, categories, previous)
    prior_catalog_reference = previous and (
        CATALOG_REFERENCE.search(wording)
        or state.get('last_intent') != 'general' and
        (CONTINUATION.search(wording) or re.search(r'\bit\b', wording, re.I))
    )
    if (INFORMATIONAL.match(wording) and not (CATALOG_QUESTION.search(wording) or MODEL_NUMBER.search(wording)
                                              or FEEDBACK.search(wording) or GUIDED_REQUEST.search(wording))
            and not prior_catalog_reference):
        return {**catalog, 'plan': BuyerPlan(intent='general')}
    if followup := guided_followup(state, catalog, fallback):
        return followup
    if AFFIRMATIVE.fullmatch(message.strip()):
        topic = state.get('topic')
        if state.get('offered_unranked'):
            return {**catalog, 'plan': BuyerPlan(intent='refine')}
        if topic in ('trending', 'top_rated', 'bestsellers', 'featured'):
            return {**catalog, 'plan': BuyerPlan(intent=topic)}
        return {**catalog, 'plan': BuyerPlan(intent='refine' if previous else 'clarify')}
    starting_guidance = bool(GUIDED_REQUEST.search(message)) and fallback.intent in ('search', 'refine', 'clarify')
    guided_item = guided_product(message) if starting_guidance else None
    guidance = dict(state.get('guidance') or {})
    waiting = state.get('waiting_for')
    continuing_guidance = (bool(waiting) and fallback.intent in ('search', 'refine', 'clarify')
                           and not NEW_TOPIC.search(message) and (waiting == 'product' or not replacement_lookup(message)))
    continuation = bool(CONTINUATION.search(message))
    direct_lookup = fallback.intent == 'search' and LOOKUP.match(message) and not continuation
    literal_topic = bool(
        fallback.intent == 'search' and fallback.query and len(fallback.query.split()) == 1
        and (direct_lookup or message.strip(' .!?').casefold() == fallback.query.casefold())
    )
    catalog_match = literal_topic and matching_products({'query': fallback.query}).exists()
    literal_category = (fallback.intent == 'search' and fallback.category
                        and message.strip(' .!?').casefold() == fallback.category.casefold())
    simple_guidance = starting_guidance and len(message.split()) <= 8 and (
        bool(fallback.category) or (guided_item and matching_products({'query': guided_item}).exists())
    )
    plan = fallback
    if (fallback.intent not in ('greeting', 'thanks', 'farewell', 'order', 'trending')
            and not (catalog_match or literal_category or simple_guidance) and message.strip('? ').strip()):
        try:
            with inference_budget(min(settings.BUYER_CHAT_TIMEOUT, 40)):
                plan = OllamaClient().chat_json(BUYER_SYSTEM_PROMPT + '\n\n' + UNDERSTANDING_PROMPT, {
                    'message': message, 'recent_history': [row for row in state.get('history', [])[-6:] if row['role'] == 'user'],
                    'shopping_context': state.get('constraints', {}), 'currency': state['currency'],
                    'topic': state.get('topic'),
                    'shopping_guidance': guidance,
                    'waiting_for': waiting,
                    'previous_product_positions': list(range(1, len(previous) + 1)),
                    'focused_positions': [previous.index(pk) + 1 for pk in state.get('focused_ids', []) if pk in previous],
                    'active_categories': list(dict.fromkeys(([fallback.category] if fallback.category else []) + categories[:39])),
                }, BuyerPlan, max_tokens=300)
        except OllamaClientError:
            logger.info('buyer_plan provider fallback')
    if plan.intent in ('general', 'identity', 'appreciation'):
        if not (direct_lookup or CATALOG_QUESTION.search(message) or fallback.intent in (
                'feedback', 'compare', 'detail', 'categories', 'top_rated', 'bestsellers', 'featured')):
            return {**catalog, 'plan': BuyerPlan(intent=plan.intent)}
        plan = fallback
    updates = {}
    if fallback.intent in ('feedback', 'categories', 'top_rated', 'bestsellers', 'trending') and not continuation:
        updates['intent'] = fallback.intent
    if fallback.intent == 'search' and LOOKUP.match(message):
        ranked = plan.intent in ('top_rated', 'bestsellers', 'trending', 'featured')
        if ranked:
            # A direct item lookup takes precedence over the previous ranked topic.
            plan = fallback
    if (plan.intent == 'search' and not (plan.query or plan.category)
            and fallback.intent == 'search' and (fallback.query or fallback.category) and not continuation):
        updates.update(query=fallback.query, category=fallback.category)
    if fallback.comparison_queries:
        updates.update(intent='compare', comparison_queries=fallback.comparison_queries)
    intent = updates.get('intent', plan.intent)
    if continuation and previous and intent == 'search' and not fallback.category:
        updates.update(intent='refine', query=None, category=None)
        intent = 'refine'
    if re.search(r'\b(same category|in-stock alternatives?|cheaper ones)\b', message, re.I) and previous:
        updates.update(intent='refine', query=None, category=None)
    if intent == 'search' and not re.search(r'\b(sort|order by|highest|lowest|cheapest|price|rated|sales|popular|most sold)\b', message, re.I):
        updates['sort'] = 'relevance'
    updates['reset'] = ((intent in ('search', 'top_rated', 'bestsellers', 'trending', 'featured') and not continuation)
                        or bool(re.search(r'\b(new search|start over|instead show|forget)\b', message, re.I)))
    if fallback.category:
        updates['category'] = fallback.category
        if plan.query and plan.query.casefold() == fallback.category.casefold():
            updates['query'] = None
    elif plan.category and plan.category.casefold() not in {name.casefold() for name in categories}:
        updates.update(category=None, query=plan.query or plan.category)
    budget = explicit_budget(message, state['currency'])
    if budget is None:
        return {'plan': BuyerPlan(intent='clarify'), 'categories': categories, 'category_tree': tree,
                'retrieval_message': 'Which single currency should I use for your budget?'}
    updates.update({key: value for key, value in budget.items() if not key.endswith('_exclusive')})
    if budget and not without_budget(message).strip(' .!?') and state.get('constraints'):
        updates.update(intent='refine', reset=False, query=None, category=None)
    if re.search(r'\bout[ -]of[ -]stock (?:products|items|listings)\b', message, re.I):
        updates['stock'] = 'out_of_stock'
    elif (re.search(r'\bin[ -]stock\b|\bavailable only\b', message, re.I)
          and not re.match(r'^\s*(?:is|are)\b', message, re.I)):
        updates['stock'] = 'in_stock'
    if previous:
        positions = ['first', 'second', 'third', 'fourth']
        refs = [positions.index(word.lower()) + 1 for word in ORDINAL.findall(message)]
        if re.search(r'\bfirst two\b', message, re.I):
            refs = [1, 2]
        if refs or fallback.intent in ('compare', 'detail') or intent == 'feedback':
            resolved = ('feedback' if intent == 'feedback' else
                        'compare' if len(refs) > 1 or fallback.intent == 'compare' else 'detail')
            updates.update(intent=resolved,
                           reference_indices=list(dict.fromkeys(refs)) or plan.reference_indices,
                           cheaper=False, exclude_previous=False, reset=False)
            if not refs and re.search(r'\b(those|these) two\b', message, re.I):
                focused = [previous.index(pk) + 1 for pk in state.get('focused_ids', [])[:2] if pk in previous]
                updates['reference_indices'] = focused if len(focused) == 2 else [1, 2]
            if re.search(r'better rated|higher rated|which .*reviews', message, re.I):
                updates['sort'] = 'rating'
            elif re.search(r'cheap|price|cost', message, re.I):
                updates['sort'] = 'price_asc'
        if re.search(r'\balternatives?\b', message, re.I):
            updates.update(intent='refine', exclude_previous=True, reset=False, reference_indices=[])
        if re.search(r'\bthat brand\b', message, re.I):
            updates.update(intent='refine', reset=False)
        if fallback.intent == 'refine' and re.search(r'\bcheaper\b', message, re.I) and updates.get('intent', plan.intent) not in ('compare', 'detail'):
            updates.update(intent='refine', cheaper=True, exclude_previous=True, sort='price_asc')
    model_guidance = plan.clarify_for and not direct_lookup and updates.get('intent', plan.intent) in ('search', 'refine', 'clarify')
    if starting_guidance or continuing_guidance or model_guidance:
        if not continuing_guidance:
            guidance = {}
        guidance['active'] = True
        purpose = stated_purpose(message)
        if not purpose and plan.use_case and plan.use_case.casefold() in message.casefold():
            purpose = plan.use_case
        if purpose:
            guidance['use_case'] = purpose
        if starting_guidance:
            if guided_item and not fallback.category:
                updates['query'] = guided_item
            elif not fallback.category and (
                not plan.query or plan.query.casefold() not in message.casefold()
                or re.search(r'\b(gifts?|something|products)\b', plan.query, re.I)
                or purpose and plan.query.casefold() == purpose.casefold()
            ):
                updates.update(query=None, category=None)
            updates['reset'] = not continuing_guidance
        elif continuing_guidance:
            updates['reset'] = False
            if waiting == 'product' and not (fallback.category or plan.category):
                reply = re.sub(r'^(?:maybe |an? |some )+|\s+please$', '', without_budget(message).strip(' .!?'), flags=re.I)
                if reply and len(reply.split()) <= 5:
                    updates['query'] = reply[:100]
            elif waiting != 'product' and (state.get('constraints', {}).get('query') or state.get('constraints', {}).get('category')):
                updates.update(query=None, category=None)
        updates['intent'] = 'refine' if continuing_guidance else 'search'
    elif updates['reset'] or updates.get('intent', plan.intent) not in ('search', 'refine', 'clarify'):
        guidance = {}
    plan = plan.model_copy(update=updates)
    logger.info('buyer_plan intent=%s cheaper=%s references=%s', plan.intent, plan.cheaper, len(plan.reference_indices))
    return {**catalog, 'plan': plan, 'guidance': guidance}


def explain_empty(constraints, sort, categories, exclude=(), *, ranked_only=False):
    if color := constraints.get('color'):
        without_color = {key: value for key, value in constraints.items() if key != 'color'}
        if matching_products(without_color, sort=sort, categories=categories, exclude=exclude,
                             ranked_only=ranked_only).exists():
            return f'I couldn’t find a matching listing marked {color}. Would another color work?', False
    checks = [
        (('min_usd', 'max_usd', 'min_usd_exclusive', 'max_usd_exclusive'), 'your price range', 'change the budget'),
        (('category',), 'the requested category', 'check another category'),
        (('brand', 'color', 'material', 'required_feature'), 'the requested product preferences', 'change one preference'),
        (('stock',), 'availability', 'see listings that are currently out of stock'),
    ]
    for keys, label, adjustment in checks:
        if keys != ('stock',) and not any(key in constraints for key in keys):
            continue
        adjusted = {key: value for key, value in constraints.items() if key not in keys}
        if matching_products(adjusted, sort=sort, available=keys != ('stock',),
                             categories=categories, exclude=exclude, ranked_only=ranked_only).exists():
            logger.info('buyer_no_match reason=%s', keys[0])
            return f'No listings match {label} with your other filters. Would you like to {adjustment}?', False
    if ranked_only:
        label = 'approved reviews' if sort == 'rating' else 'recorded order units'
        if matching_products(constraints, categories=categories, exclude=exclude).exists():
            logger.info('buyer_no_match reason=%s', sort)
            return f'Matching listings have no {label}. Would you like to see them without the ranking?', True
    logger.info('buyer_no_match reason=combined_constraints')
    applied = []
    if constraints.get('category'):
        applied.append('the requested category')
    if constraints.get('min_usd') is not None or constraints.get('max_usd') is not None:
        applied.append('your price range')
    if any(constraints.get(field) for field in ('brand', 'color', 'material', 'stock', 'required_feature')):
        applied.append('your product preferences')
    if exclude:
        applied.append('excluding the listings already shown')
    suffix = ' within ' + ', '.join(applied) if applied else ''
    return f'No listings match this search{suffix}. What would you like to change?', False


def retrieve(state):
    started = time.monotonic()
    plan = state['plan']
    previous = state.get('previous_ids', [])[:4]
    focused = [pk for pk in state.get('focused_ids', [])[:4] if pk in previous]
    categories = state.get('category_tree')
    constraints = {} if plan.reset else dict(state.get('constraints',{}))
    currency = plan.currency or state.get('currency','USD')
    if currency not in CURRENCY_RATES:
        currency = 'USD'
    if plan.intent in ('general', 'identity', 'appreciation'):
        return {'constraints': dict(state.get('constraints', {})), 'currency': state['currency'], 'facts': []}
    if state.get('retrieval_message'):
        return {'constraints': constraints, 'currency': currency, 'facts': []}
    if action := state.get('literal_action'):
        name = state['lookup_text']
        if action == 'stock':
            products = retrieve_products({'exact_name': name}, available=False, limit=4)
        else:
            filters = {'query': name} if name else {}
            products = retrieve_products(filters, ids=previous, available=False, limit=4) if previous else []
            if not products and name:
                products = retrieve_products(filters, available=False, limit=4)
        return {'constraints': constraints, 'currency': currency, 'facts': serialize_products(products, currency)}
    names = [name.strip(' .?!"“”') for name in plan.comparison_queries if name.casefold() in state['message'].casefold()]
    named_compare = plan.intent == 'compare' and len(names) == 2 and not plan.reference_indices
    reference_turn = (plan.intent in ('compare', 'detail') and not named_compare
                      or plan.intent == 'feedback' and previous and (plan.reference_indices or not plan.query))
    named_feedback = plan.intent == 'feedback' and not reference_turn
    requested_budget = explicit_budget(state['message'], currency) or {}
    if not (reference_turn or named_compare or named_feedback):
        for field in ('query', 'category', 'brand', 'color', 'material', 'stock'):
            value = getattr(plan, field)
            if value:
                constraints[field] = value.strip()
        if feature := REQUIRED_FEATURE.search(without_budget(state['message'])):
            value = re.split(r'\b(?:for|and|under|please)\b', feature[1], maxsplit=1, flags=re.I)[0].strip()
            if value and not value.isdecimal():
                constraints['required_feature'] = value[:100]
    for field in ('min','max'):
        value = getattr(plan,f'{field}_price')
        if value is not None and not (reference_turn or named_compare or named_feedback):
            # Do not round the maximum upward and admit products over the budget.
            constraints[f'{field}_usd'] = format(Decimal(value) / Decimal(str(CURRENCY_RATES[currency])), 'f')
            constraints[f'{field}_usd_exclusive'] = requested_budget.get(f'{field}_price_exclusive', False)
    if (constraints.get('min_usd') and constraints.get('max_usd')
            and Decimal(constraints['min_usd']) > Decimal(constraints['max_usd'])):
        return {'constraints': state.get('constraints', {}), 'currency': currency, 'facts': [],
                'retrieval_message': 'Please enter a budget with the lower amount first.'}
    guidance = state.get('guidance') or {}
    if guidance.get('active') and plan.intent in ('search', 'refine', 'clarify'):
        field = clarify_shopper(constraints, guidance, plan.clarify_for)
        if field:
            return {'constraints': constraints, 'currency': currency, 'facts': [], 'shopper_question': field}
    if previous and re.search(r'\bthat brand\b', state['message'], re.I):
        rows = retrieve_products({}, ids=focused or previous, available=False, cards=False)
        brands = [row.attributes.get('brand') if isinstance(row.attributes, dict) else None for row in rows]
        if not brands or any(not isinstance(brand, str) or not brand.strip() for brand in brands) or len({brand.casefold() for brand in brands}) != 1:
            return {'constraints': constraints, 'currency': currency, 'facts': [],
                    'retrieval_message': 'Which brand should I look for?'}
        constraints['brand'] = brands[0][:200]
    if (plan.cheaper or plan.exclude_previous) and previous:
        previous_rows = retrieve_products({}, ids=focused or previous, available=False, cards=False)
        if previous_rows:
            exact_topic = constraints.get('query', '').casefold() in {p.name.casefold() for p in previous_rows}
            if exact_topic:
                constraints.pop('query')
                constraints.setdefault('category', previous_rows[0].category.name)
            if plan.cheaper:
                ceiling = min(p.price for p in previous_rows)
                retained_limit = Decimal(constraints.get('max_usd', 'Infinity'))
                if ceiling <= retained_limit:
                    constraints['max_usd'] = str(ceiling)
                    constraints['max_usd_exclusive'] = True
    sort = {'top_rated':'rating','bestsellers':'sales','trending':'sales','featured':'featured'}.get(plan.intent,plan.sort)
    ranked_only = plan.intent in ('top_rated', 'bestsellers')
    ids = None
    if reference_turn:
        singular = plan.intent in ('detail', 'feedback') and not re.search(r'\b(these|those|both)\b', state['message'], re.I)
        focused_refs = [previous.index(pk) + 1 for pk in focused] if len(focused) >= 2 or singular else []
        if singular and not plan.reference_indices and len(focused or previous) > 1:
            return {'constraints': constraints, 'currency': currency, 'facts': [], 'retrieval_message':
                    'Which listing do you mean? You can use its name or say “the second one.”'}
        refs = plan.reference_indices or focused_refs or list(range(1,len(previous)+1))
        ids = list(dict.fromkeys(previous[i-1] for i in refs if 1 <= i <= len(previous)))
    else:
        refs = []
    products = []
    alternatives = []
    failure = ''
    offered_unranked = False
    excluded = tuple(dict.fromkeys(previous + state.get('browse_ids', []))) if plan.exclude_previous else ()
    query = (plan.query or '') if named_feedback else constraints.get('query', '')
    if named_compare:
        for name in names:
            matches = retrieve_products({'exact_name': name}, available=False, limit=2)
            if len(matches) != 1:
                failure = 'I couldn’t identify both listings uniquely. What are their exact listing names?'
                products = []
                break
            products.extend(matches)
    elif plan.intent in ('search', 'refine', 'compare', 'detail', 'feedback', 'top_rated', 'bestsellers', 'trending', 'featured'):
        filters = {'query': query} if named_feedback else {} if ids is not None else constraints
        if plan.intent == 'feedback' and ids is None and not query:
            failure = 'Which product would you like to read feedback about?'
        else:
            lookup = plan.intent in ('search', 'feedback') and ids is None and sort == 'relevance'
            raw_name = LOOKUP.sub('', without_budget(state['message'])).strip(' .!?"“”')
            exact = False
            if lookup:
                base = {key: value for key, value in filters.items() if key != 'query'}
                if raw_name and matching_products({'exact_name': raw_name[:200]}, available=False).exists():
                    keep = {'min_usd', 'max_usd', 'min_usd_exclusive', 'max_usd_exclusive'} if requested_budget else set()
                    keep.add('stock')
                    filters = {key: value for key, value in base.items() if key in keep}
                    filters['exact_name'] = raw_name[:200]
                    if plan.intent == 'search':
                        constraints = {key: value for key, value in filters.items() if key != 'exact_name'}
                        constraints['query'] = raw_name[:200]
                    exact = True
                elif query:
                    named = {**base, 'exact_name': query}
                    if matching_products(named, available=False, categories=categories).exists():
                        filters = named
                        exact = True
            products = retrieve_products(filters, user=state['user'], ids=ids, exclude=excluded,
                                         sort=sort, available=not (reference_turn or exact or plan.intent == 'feedback'),
                                         categories=categories, limit=16 if filters.get('query') else 4,
                                         ranked_only=ranked_only,
                                         use_case=guidance.get('use_case') if guidance.get('active') else None)[:4]
            if not products and ids is None:
                failure, offered_unranked = explain_empty(filters, sort, categories, excluded, ranked_only=ranked_only)
        if (len(products) == 1 and products[0].stock_quantity <= 0 and plan.intent in ('search', 'detail')
                and constraints.get('stock') != 'out_of_stock'):
            product = products[0]
            alternatives_filter = {key: value for key, value in constraints.items() if key not in ('query', 'exact_name', 'stock')}
            alternatives_filter['category'] = alternatives_filter.get('category') or product.category.name
            alternatives = retrieve_products(alternatives_filter, exclude=(product.pk, *excluded),
                                             sort='price_asc', categories=categories, limit=2)
    facts = serialize_products(products,currency)
    categories = state.get('categories',[]) if plan.intent == 'categories' else []
    logger.info('buyer_retrieval completed elapsed=%.4f candidates=%s',time.monotonic()-started,len(facts))
    return {'constraints':constraints,'currency':currency,'candidates':products,'facts':facts,'categories':categories,
            'alternatives': serialize_products(alternatives, currency),
            'feedback': approved_feedback([p.pk for p in products]) if plan.intent == 'feedback' and products else {},
            'retrieval_message': failure,
            'offered_unranked': offered_unranked,
            'resolved_ids': ids or [],
            'missing_references': bool(reference_turn and len(facts) < len(refs))}


def factual_fallback(facts, prefix='Here are the verified matching listings:'):
    if not facts:
        return 'The current catalog has no available products matching those constraints. Would you like to broaden the search?'
    return prefix + '\n' + '\n'.join(
        f"{p['name']} — {p['display_price']}; {p['rating_label']}; {p['availability']}."
        for p in facts[:4]
    )


REVIEW_TOPICS = {
    'fit and sizing': r'\b(fits?|fitting|siz(?:e|es|ing))\b',
    'comfort': r'\b(comfort(?:able)?|uncomfortable|padding)\b',
    'build and materials': r'\b(build|materials?|sturdy|flimsy|quality|fabric)\b',
    'battery and charging': r'\b(batter(?:y|ies)|charg(?:e|ing))\b',
    'sound': r'\b(sound|audio|bass|volume)\b',
    'delivery and packaging': r'\b(deliver(?:y|ed)|shipping|packag(?:e|ing))\b',
}


def feedback_lines(product, sample):
    if not sample:
        if product['review_count']:
            return [f"{product['name']} has {product['rating_label']}. Written feedback is unavailable."]
        return [f"{product['name']} has no approved feedback yet."]
    lines = [f"{product['name']} · {product['rating_label']}. Sample of {len(sample)} recent approved written reviews."]
    repeated, isolated = [], []
    for topic, pattern in REVIEW_TOPICS.items():
        count = sum(bool(re.search(pattern, review['excerpt'], re.I)) for review in sample)
        if count > 1:
            repeated.append(f'{topic} ({count} reviews)')
        elif count:
            isolated.append(topic)
    if repeated:
        lines.append('Repeated topics in the sample: ' + ', '.join(repeated[:4]) + '.')
    if isolated:
        lines.append('Mentioned once: ' + ', '.join(isolated[:3]) + '.')
    lines.extend(f"From an approved review: “{review['excerpt']}”" for review in sample[:2])
    return lines


def answer(state):
    plan, facts = state['plan'], state['facts'][:4]
    simple = {
        'greeting': 'Hi, I’m Jinni, your assistant. I can help you find the best product for your needs or answer a general question. How can I help?',
        'identity': 'I’m Jinni, your Vendora assistant. I can help you find the best product for your needs, compare listings, or answer a general question.',
        'thanks': 'You’re welcome.',
        'appreciation': ('Glad you like it! I’m here if you’d like to see more or compare your options.'
                         if state.get('previous_ids') else 'Thanks! I’m glad to hear that. How can I help?'),
        'farewell': 'Take care!',
        'order': 'For help with an order, open My Orders or contact support.',
        'clarify': 'What type of product are you looking for?',
    }
    if state.get('retrieval_message'):
        return {'response': state['retrieval_message'], 'suggestions': []}
    if plan.intent == 'general':
        try:
            messages = [{'role': turn['role'], 'content': turn['content'][:800]}
                        for turn in state.get('history', [])[-6:]]
            messages.append({'role': 'user', 'content': state['message']})
            reply = OllamaClient(settings.BUYER_GENERAL_MODEL).chat_text(
                GENERAL_REPLY_PROMPT, messages, max_tokens=min(settings.BUYER_CHAT_MAX_TOKENS, 330),
                context=min(settings.BUYER_CHAT_CONTEXT, 4096),
            )
        except OllamaClientError:
            reply = 'I couldn’t get an answer just now. Please try asking me again in a moment.'
        return {'response': reply, 'suggestions': []}
    if action := state.get('literal_action'):
        opening = 'I misunderstood your question. ' if state.get('acknowledge') else ''
        if action == 'stock':
            if not facts:
                text = f'I couldn’t find a public listing named {state["lookup_text"]}. Could you check the listing name or model number?'
            elif len(facts) == 1:
                card = facts[0]
                text = (f'Yes, {card["name"]} is in stock at {card["display_price"]}.'
                        if card['in_stock'] else f'{card["name"]} is currently out of stock.')
            else:
                text = 'More than one listing has that name. Here’s the current stock status for each.'
        elif facts:
            details = [f'{card["name"]} (model: {card["attributes"]["model"]})'
                       if card['attributes'].get('model') else card['name'] for card in facts]
            prefix = 'The listing is ' if len(facts) == 1 else 'The listings are '
            text = prefix + ', '.join(details) + '.'
            if len(facts) > 1:
                text += ' Which one would you like to check?'
        else:
            text = 'Which product’s model would you like to check?'
        return {'response': opening + text, 'suggestions': facts}
    if field := state.get('shopper_question'):
        return question_reply(field)
    if plan.intent in simple:
        return {'response': simple[plan.intent], 'suggestions': []}
    if plan.intent == 'categories':
        names = state['categories'][:12]
        text = 'Here are the shop categories. Which one would you like to browse?\n' + '\n'.join(names) if names else 'There are no active categories to browse right now.'
        return {'response': text, 'suggestions': [], 'quick_replies': names[:3]}
    if not facts:
        if plan.intent in ('compare', 'detail'):
            text = ('The referenced listings are no longer available.' if state.get('previous_ids')
                    else 'Which product listing would you like to discuss?')
        elif plan.intent == 'feedback':
            text = 'The referenced listing is no longer available. Which product would you like to check?'
        elif plan.intent == 'top_rated':
            text = 'No available matching products have approved reviews.'
        elif plan.intent == 'bestsellers':
            text = 'No available matching products have recorded net order units.'
        else:
            text = factual_fallback([])
        return {'response': text, 'suggestions': []}
    prefix = 'Here are the matching listings.'
    if state.get('guidance', {}).get('active') and plan.intent in ('search', 'refine'):
        prefix = ('Here are some in-stock options within your budget.'
                  if state['constraints'].get('max_usd') else 'Here are a few options to start with.')
    if plan.intent == 'feedback':
        lines = [line for product in facts for line in feedback_lines(product, state.get('feedback', {}).get(product['id'], []))]
        return {'response': '\n'.join(lines), 'suggestions': facts}
    if plan.intent in ('compare', 'detail'):
        prefix = 'Here are the current listing details.'
        if state.get('missing_references'):
            prefix = 'One or more referenced listings are no longer available. Here are the listings I can still show.'
        if len(facts) > 1 and plan.sort == 'price_asc':
            lowest = min(Decimal(p['price']) for p in facts)
            cheapest = [p for p in facts if Decimal(p['price']) == lowest]
            if len(cheapest) == 1:
                prefix += ' ' + cheapest[0]['name'] + ' has the lowest price.'
                if len(facts) == 2:
                    difference = max(Decimal(p['price']) for p in facts) - lowest
                    prefix += f" It costs {CURRENCY_SYMBOLS[state['currency']]} {difference:,.2f} {state['currency']} less."
            else:
                prefix += ' The lowest price is shared by multiple listings.'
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
    if plan.intent == 'trending':
        prefix = ('Popular in-stock listings, ordered by recorded sales.'
                  if any(product['recorded_order_units'] for product in facts)
                  else 'Here are some in-stock picks. These listings have no recorded sales yet.')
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
        elif plan.intent == 'compare':
            attributes = list(dict.fromkeys(key for card in facts for key in card['attributes']))[:6]
            if attributes:
                detail += ' ' + ', '.join(f"{key.replace('_', ' ')}: {product['attributes'].get(key, 'unavailable')}" for key in attributes) + '.'
        lines.append(detail)
    alternatives = state.get('alternatives', [])
    if alternatives:
        lines.append('In-stock alternatives in the same category:')
        lines.extend(f"{p['name']} · {p['display_price']}." for p in alternatives)
    elif state.get('guidance', {}).get('active') and plan.intent in ('search', 'refine') and len(facts) > 1:
        lines.append('Want me to compare any two?')
    return {'response': '\n'.join(lines), 'suggestions': facts + alternatives}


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
