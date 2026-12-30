"""A dedicated LangGraph turn processor; only an explicit confirmation reaches persistence."""
import logging
import io
import re
from typing import Any, TypedDict

from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.conf import settings
from django.utils.html import strip_tags
from langgraph.graph import END, StateGraph

from apps.ai_assistant.services.extraction_schema import VisionError, validate_extraction
from apps.ai_assistant.services.llm_router import LLMRouter
from apps.ai_assistant.services.inference_cache import cached_evidence
from apps.ai_assistant.services.product_analysis import read_labels
from apps.ai_assistant.services.product_fusion import fuse_product_results
from apps.ai_assistant.services.category_matcher import match_existing_category
from apps.ai_assistant.services.product_seo import seo_from_extraction
from apps.ai_assistant.services.seller_draft_data import (FIELDS, apply_updates, parse_text, plain,
    MONEY_FIELDS, assert_draft_currency)
from apps.products.models import Category
from apps.products.services.product_service import (create_product_from_ai_draft, validate_product_data,
    product_fields, AI_ATTRIBUTES, publish_product_for_seller)

logger = logging.getLogger(__name__)


class SellerProductState(TypedDict, total=False):
    draft: Any
    seller_id: int
    company_id: int
    draft_id: int
    action: str
    message: str
    intent: str
    step: str
    image: Any
    extracted_data: dict
    ocr_results: dict
    vlm_results: dict
    fused_data: dict
    confirmed_data: dict
    missing_fields: list
    uncertain_fields: list
    reviewed_fields: list
    manual_fields: list
    image_review_required: bool
    proposed_category_id: int | None
    awaiting_field: str | None
    ready_for_confirmation: bool
    product_created: bool
    product_id: int | None
    publish: bool
    last_response: str
    error: str | None
    updates: dict
    review_values: dict
    notes: str
    generated_description: str


def validate_seller(state):
    draft = state['draft']
    seller = draft.seller
    if (seller.user_id != draft.user_id or seller.company_id != draft.company_id
            or seller.user.role != 'seller' or not seller.user.is_active
            or not seller.is_active or not seller.company.is_active):
        raise ValidationError('Seller ownership or account status changed. Start a new draft.')
    return {'seller_id': seller.pk, 'company_id': seller.company_id, 'draft_id': draft.pk}


def detect_input_type(state):
    return {'intent': 'UPLOAD_PRODUCT_IMAGE' if state['action'] == 'upload' else 'ROUTE_TEXT'}


def validate_image(state):
    # HTTP boundary has already decoded/re-encoded the image. Enforce the
    # normalized-image contract here too, before any provider sees binary data.
    image = state.get('image')
    if not image or image.size > settings.AI_PRODUCT_MAX_IMAGE_MB * 1024 * 1024 or getattr(image, 'content_type', '') not in {'image/jpeg', 'image/png', 'image/webp'}:
        raise ValidationError('A validated JPG, PNG or WEBP image is required.')
    return {'step': 'analyzing_image'}


def extract_local_evidence(state):
    try:
        categories = list(Category.objects.filter(is_active=True).order_by('id').values('id', 'name'))
        result = validate_extraction(cached_evidence(state['draft'].user_id, state['image'], categories, LLMRouter().analyze_image))
        return {'extracted_data': result, 'fused_data': result,
                'ocr_results': result.get('ocr_result', {}), 'vlm_results': result.get('vlm_result', {}),
                'step': 'analyzing_image'}
    except VisionError as exc:
        logger.warning('VLM failure draft=%s', state['draft_id'])
        return {'error': str(exc), 'step': 'error', 'last_response': str(exc)}


def image_proposals(result):
    if not result:
        return {}
    data = {}
    if result['identification'] != 'single_product':
        return {field: result[field]['value'] for field in ('brand', 'model')
                if result['identification'] == 'unclear' and result[field]['source'] == 'ocr' and result[field]['value']}
    for field in ('product_name', *AI_ATTRIBUTES):
        item = result.get(field, {})
        if item.get('value') and item.get('confidence', 0) >= settings.AI_LOW_CONFIDENCE_THRESHOLD:
            data['name' if field == 'product_name' else field] = plain(item['value'], 200)
    data.update({field: plain(result.get(field, ''), limit)
                 for field, limit in (('description', 10000), ('short_description', 500)) if result.get(field)})
    data.update(seo_from_extraction(result))
    return data


def normalize_result(state):
    result = state['extracted_data']
    if result['identification'] != 'single_product':
        response = ("I can see multiple products. Which one would you like to add? Upload a cropped image or tell me its name."
                    if result['identification'] == 'multiple_products' else
                    "I can't confidently identify the product. Upload a clearer image or tell me the product name.")
        response += ('\n' + ' '.join(result.get('analysis_warnings', []))) if result.get('analysis_warnings') else ''
        return {'last_response': response, 'uncertain_fields': ['name', 'description'],
                'step': 'collecting_required_fields'}
    return {'uncertain_fields': result['uncertain_fields'],
            'last_response': 'Check the image proposals in Review product details. Edit or clear any field before applying.'
                + ('\n' + result['description_guidance'] if result.get('description_guidance') else '')
                + ('\n' + ' '.join(result.get('analysis_warnings', [])) if result.get('analysis_warnings') else '')}


def resolve_category(state):
    proposal = state['extracted_data']['category']
    match = match_existing_category(proposal)
    logger.info('Category resolution draft=%s matched=%s', state['draft_id'], match.pk if match else None)
    return {'proposed_category_id': match.pk if match and state['extracted_data']['identification'] == 'single_product' else None}


def route_text(state):
    message = state.get('message', '')
    if state['action'] == 'review':
        return {'intent': 'REVIEW_DETAILS', 'updates': state['review_values']}
    if state['action'] == 'verify_labels':
        field = state['draft'].uploaded_image
        if not field:
            return {'intent': 'SHOW_DRAFT', 'last_response': 'Upload a product photo before verifying labels.'}
        try:
            with field.open('rb') as source:
                image = io.BytesIO(source.read(settings.AI_PRODUCT_MAX_IMAGE_MB * 1024 * 1024 + 1))
            ocr = read_labels(image)
            existing = state.get('extracted_data') or {}
            result = fuse_product_results(ocr, existing.get('vlm_result') or None)
            if (result['identification'] == existing.get('identification') == 'single_product'
                    and all(result[key]['value'] == existing.get(key, {}).get('value')
                            for key in ('product_name', 'brand', 'model'))):
                result['description'] = existing.get('description') or result['description']
                result['description_guidance'] = existing.get('description_guidance', '')
        except (OSError, VisionError) as exc:
            return {'intent': 'SHOW_DRAFT', 'last_response': str(exc) if isinstance(exc, VisionError)
                    else 'The draft photo could not be read. Upload it again or enter the label manually.'}
        return {'intent': 'SHOW_DRAFT', 'extracted_data': result,
                'last_response': 'Check the printed label proposals against the product.'}
    if state['action'] == 'compose':
        from .services.ollama_client import OllamaClientError
        from .services.product_description_writer import reviewed_listing_copy

        try:
            copy = reviewed_listing_copy(state['confirmed_data'], state['notes'])
        except ValidationError as exc:
            return {'intent': 'COPY_UNAVAILABLE', 'last_response': ' '.join(exc.messages)}
        except OllamaClientError:
            return {'intent': 'COPY_UNAVAILABLE', 'last_response': 'Local copy generation is unavailable. Retry or enter the description manually.'}
        return {'intent': 'COPY_READY', 'generated_description': copy, 'last_response': 'Description preview is ready to review.'}
    if state['action'] in {'confirm', 'publish', 'save'}:
        return {'intent': 'CREATE_PRODUCT' if state['action'] != 'save' else 'SAVE_DRAFT',
                'publish': state['action'] != 'save'}
    if state['action'] == 'cancel':
        return {'intent': 'CANCEL_DRAFT'}
    if message.lower().strip() in {'use these details','reviewed new image','confirm image details'}:
        reviewed = set(state.get('reviewed_fields') or []) | set(state['confirmed_data'])
        proposals = image_proposals(state.get('extracted_data'))
        if state.get('proposed_category_id'):
            proposals['category'] = state['proposed_category_id']
        uncertain = set(state.get('extracted_data', {}).get('uncertain_fields', []))
        return {'intent': 'REVIEW_DETAILS', 'image_review_required': False,
                'updates': {key: value for key, value in proposals.items() if key not in reviewed
                            and (key not in AI_ATTRIBUTES or key not in uncertain)}}
    if not re.match(r'^[\w\s]+:',message) and re.search(r'\b(longer|shorter|more detailed|rewrite professionally|focus on (?:the )?design|expand (?:the )?description)\b', message, re.I):
        return {'intent': 'COPY_UNAVAILABLE', 'last_response': 'Use Generate description in Review product details to preview new copy.'}
    intent, updates = parse_text(message, state.get('awaiting_field'))
    if intent in {'CONFIRM_VALUE', 'REJECT_VALUE', 'SKIP_REVIEWS'}:
        field = state.get('awaiting_field')
        reviewed = set(state.get('reviewed_fields') or [])
        reviewed.update(AI_ATTRIBUTES if intent == 'SKIP_REVIEWS' else [field])
        if intent == 'CONFIRM_VALUE':
            value = state.get('extracted_data', {}).get(field, {}).get('value')
            updates = {field: value} if field in AI_ATTRIBUTES and value else {}
        return {'intent': intent, 'updates': updates, 'reviewed_fields': sorted(reviewed)}
    if intent == 'CONFIRM_CATEGORY' and state.get('proposed_category_id'):
        updates = {'category': state['proposed_category_id']}
    if intent == 'REJECT_CATEGORY':
        return {'intent': intent, 'proposed_category_id': None}
    if intent == 'UNKNOWN':
        # Common copy edits are deterministic and never alter commercial fields.
        field = 'short_description' if 'short description' in message.lower() else 'description'
        if re.search(r'\b(shorter|remove)\b', message, re.I):
            original = state.get('confirmed_data', {}).get(field, '')
            remove = re.search(r'remove (?:the word )?[\"\']?([\w-]+)', message, re.I)
            if remove:
                rewritten = re.sub(r'\b' + re.escape(remove.group(1)) + r'\b\s*', '', original, flags=re.I).strip()
            else:
                rewritten = LLMRouter().rewrite_description(original, message)
                rewritten = rewritten or original.split('.')[0].strip() + '.'
            return {'intent': 'UPDATE_FIELD', 'updates': {field: rewritten}, 'step': 'editing_draft'}
        parsed = LLMRouter().classify_text_intent(message, FIELDS, state.get('awaiting_field'))
        updates = parsed.get('updates', {})
        edit_requested = bool(re.search(r'\b(set|change|update|make|rename|replace|add|remove|clear|want|use)\b', message, re.I))
        if message.rstrip().endswith('?') or re.match(r'^\s*(what|why|how|explain|help)\b', message, re.I):
            edit_requested = False
        if isinstance(updates, dict):
            # Local models are untrusted too: commercial values must occur literally
            # in the seller's text, and each field must be explicitly named.
            from apps.ai_assistant.services.seller_draft_data import ALIASES, COMMERCIAL
            updates = {field: value for field, value in updates.items()
                       if field in FIELDS and any(alias in message.lower() for alias, target in ALIASES.items() if target == field)
                       and (field not in COMMERCIAL or str(value).lower() in message.lower())}
        # Model suggestions require an explicit edit action and can never confirm/create.
        intent = 'UPDATE_FIELD' if edit_requested and parsed.get('intent') == 'UPDATE_FIELD' and isinstance(updates, dict) and updates else 'ASK_PRODUCT_QUESTION'
        if intent != 'UPDATE_FIELD':
            updates = {}
    return {'intent': intent, 'updates': updates, 'step': 'editing_draft' if updates else state.get('step', 'initial')}


def update_draft(state):
    if state['intent'] == 'REJECT_CATEGORY':
        data = dict(state.get('confirmed_data', {})); data.pop('category', None)
        return {'confirmed_data': data}
    if state.get('updates'):
        try:
            if any(field in MONEY_FIELDS and value is not None for field, value in state['updates'].items()):
                assert_draft_currency(state.get('message', ''), state['draft'].currency)
            return {'confirmed_data': apply_updates(state.get('confirmed_data', {}), state['updates'], state['draft'].currency),
                    'image_review_required': False if state['intent'] == 'REVIEW_DETAILS' else state.get('image_review_required', False),
                    'reviewed_fields': sorted(set(state.get('reviewed_fields') or []) | set(state['updates'])),
                    'manual_fields': sorted(set(state.get('manual_fields') or []) | (set(state['updates']) if state['intent'] not in {'CONFIRM_VALUE','CONFIRM_CATEGORY'} else set())),
                    'last_response': 'Updated the draft. Review the details before creating the product.'}
        except ValidationError as exc:
            return {'last_response': ' '.join(exc.messages), 'error': 'validation'}
    if state['intent'] == 'ASK_PRODUCT_QUESTION':
        reply = LLMRouter().generate_chat_response(state.get('message', ''), state.get('confirmed_data', {}))
        return {'last_response': plain(reply, 2000) if isinstance(reply, str) else
                'The local text model is unavailable or returned an unusable response. Start Ollama and check SELLER_TEXT_MODEL. '
                'You can still use commands such as name: Headphones, price: 89.99, or stock: 25, and ask to show the draft.'}
    return {}


def identify_missing(state):
    if state.get('image_review_required'):
        return {'ready_for_confirmation':False,'awaiting_field':None,'step':'reviewing_replacement_image',
                'last_response':'Your manually entered details were preserved. Review them against the replacement image, then say "use these details" before saving or publishing.'}
    data = state.get('confirmed_data', {})
    missing = [field for field in ('name', 'category', 'description', 'price', 'stock_quantity')
               if data.get(field) is None or data.get(field) == '']
    # Existing active categories are checked again, including after refresh/rename.
    if data.get('category') and not Category.objects.filter(pk=data['category'], is_active=True).exists():
        missing.insert(0, 'category')
    if missing:
        field = missing[0]
        if field == 'category':
            category = Category.objects.filter(pk=state.get('proposed_category_id'), is_active=True).first()
            question = (f"I think this belongs in {category.name}, but I'm not certain. Should I use it?"
                        if category else 'Please choose an existing category from the available categories.')
        else:
            questions = {'name': 'What product name would you like to use?', 'description': 'How would you describe this product?',
                         'price': f"What selling price would you like in {state['draft'].currency}?",
                         'stock_quantity': 'How many units are currently in stock?'}
            question = questions[field]
        return {'missing_fields': missing, 'awaiting_field': field, 'ready_for_confirmation': False,
                'step': 'awaiting_category_confirmation' if field == 'category' else 'collecting_required_fields',
                'last_response': (state.get('last_response', '') + '\n\n' + question).strip()}
    try:
        validate_product_data(product_fields(data))
    except ValidationError as exc:
        return {'ready_for_confirmation': False, 'awaiting_field': None, 'missing_fields': [],
                'step': 'editing_draft', 'last_response': ' '.join(exc.messages)}
    for field in AI_ATTRIBUTES:
        candidate = state.get('extracted_data', {}).get(field, {})
        if (field not in data and field not in (state.get('reviewed_fields') or []) and candidate.get('value')
                and settings.AI_LOW_CONFIDENCE_THRESHOLD <= candidate.get('confidence', 0) < settings.AI_HIGH_CONFIDENCE_THRESHOLD):
            return {'ready_for_confirmation': False, 'missing_fields': [], 'awaiting_field': field,
                    'step': 'reviewing_uncertain_fields', 'last_response':
                    f"The {field.replace('_', ' ')} may be {candidate['value']}, but this is uncertain. Should I use it? "
                    'Reply yes, no, enter a correction, or say skip uncertain fields.'}
    return {'ready_for_confirmation': True, 'missing_fields': [], 'awaiting_field': None,
            'step': 'awaiting_confirmation', 'last_response':
            (state.get('last_response', '') + '\n\nReview the complete draft below. Choose Save as Draft or Publish Product, or tell me what to change.').strip()}


def validate_final(state):
    draft = state['draft']
    if draft.created_product_id:
        if draft.status == draft.Status.SAVED and state.get('publish'):
            return {'product_id': draft.created_product_id, 'step': 'creating_product'}
        return {'product_created': True, 'product_id': draft.created_product_id, 'step': 'completed',
                'last_response': 'This draft has already been saved.'}
    if not state.get('ready_for_confirmation') or state.get('step') != 'awaiting_confirmation':
        return {'error': 'incomplete', 'last_response': 'Complete and review the draft before creating the product.'}
    validate_product_data(product_fields(state['confirmed_data']))
    return {'step': 'creating_product'}


def generate_preview(state):
    return {'step': 'reviewing_draft'}


def await_confirmation(state):
    return {'step': 'awaiting_confirmation', 'ready_for_confirmation': True}


def persist_product(state):
    draft = state['draft']
    if draft.created_product_id:
        from apps.products.models import Product
        product = Product.objects.select_for_update().get(pk=draft.created_product_id)
        product = publish_product_for_seller(seller=draft.seller, product=product)
        return {'product_created': True, 'product_id': product.pk, 'step': 'creating_product'}
    images = []
    sources = [row.image for row in draft.images.order_by('-is_primary', 'position', 'id')]
    if not sources and draft.uploaded_image:
        sources = [draft.uploaded_image]
    for image in sources:
        with image.open('rb') as source:
            images.append(ContentFile(source.read(), name=image.name.rsplit('/', 1)[-1]))
    product = create_product_from_ai_draft(seller=draft.seller, validated_data=state['confirmed_data'],
                                         images=images, publish=state.get('publish', False), currency=draft.currency)
    draft._product_files = [(row.image.storage, row.image.name) for row in product.images.all()]
    logger.info('Product created draft=%s product=%s', draft.pk, product.pk)
    return {'product_created': True, 'product_id': product.pk, 'step': 'creating_product'}


def attach_image(state):
    # The shared service attaches the image in the same database transaction.
    # Verify its postcondition rather than performing a separate unsafe write.
    if state['draft'].uploaded_image:
        from apps.products.models import ProductImage
        if not ProductImage.objects.filter(product_id=state['product_id'], is_main=True).exists():
            raise ValidationError('The product image could not be attached.')
    return {}


def success_response(state):
    return {'step': 'completed', 'ready_for_confirmation': False,
            'last_response': 'Your product has been published successfully and is now listed in the marketplace.'
                if state.get('publish') else 'Your product has been saved as a draft. It is not visible to customers yet.'}


def cancel_draft(state):
    return {'step': 'cancelled', 'ready_for_confirmation': False, 'last_response': 'Draft cancelled. No product was created.'}


def build_seller_product_graph():
    graph = StateGraph(SellerProductState)
    for name, fn in [('validate_seller', validate_seller), ('detect_input_type', detect_input_type),
                     ('validate_image', validate_image),
                     ('extract_local_evidence', extract_local_evidence), ('normalize_result', normalize_result),
                     ('resolve_category', resolve_category), ('route_text', route_text), ('update_draft', update_draft),
                     ('identify_missing', identify_missing), ('validate_final', validate_final),
                     ('generate_preview', generate_preview), ('await_confirmation', await_confirmation),
                     ('persist_product', persist_product), ('attach_image', attach_image),
                     ('success_response', success_response), ('cancel_draft', cancel_draft)]:
        graph.add_node(name, fn)
    graph.set_entry_point('validate_seller')
    graph.add_edge('validate_seller', 'detect_input_type')
    graph.add_conditional_edges('detect_input_type', lambda s: 'image' if s['intent'] == 'UPLOAD_PRODUCT_IMAGE' else 'text',
                                {'image': 'validate_image', 'text': 'route_text'})
    graph.add_edge('validate_image', 'extract_local_evidence')
    graph.add_conditional_edges('extract_local_evidence', lambda s: 'error' if s.get('error') else 'ok',
                                {'error': END, 'ok': 'normalize_result'})
    graph.add_edge('normalize_result', 'resolve_category')
    graph.add_edge('resolve_category', 'identify_missing')
    graph.add_conditional_edges('route_text', lambda s: 'create' if s['intent'] in {'CREATE_PRODUCT', 'SAVE_DRAFT'} else
                                ('cancel' if s['intent'] in {'CANCEL_DRAFT', 'START_OVER'} else 'edit'),
                                {'create': 'validate_final', 'cancel': 'cancel_draft', 'edit': 'update_draft'})
    graph.add_edge('update_draft', 'identify_missing')
    graph.add_conditional_edges('identify_missing', lambda s: 'preview' if s.get('ready_for_confirmation') else 'end',
                                {'preview': 'generate_preview', 'end': END})
    graph.add_edge('generate_preview', 'await_confirmation')
    graph.add_edge('await_confirmation', END)
    graph.add_conditional_edges('validate_final', lambda s: 'save' if s.get('step') == 'creating_product' else 'end',
                                {'save': 'persist_product', 'end': END})
    graph.add_edge('persist_product', 'attach_image')
    graph.add_edge('attach_image', 'success_response')
    graph.add_edge('success_response', END)
    graph.add_edge('cancel_draft', END)
    return graph.compile()


seller_product_graph = build_seller_product_graph()
