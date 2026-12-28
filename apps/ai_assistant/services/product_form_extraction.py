"""Read-only image proposals for the existing company/seller product form."""
from django.conf import settings
from apps.ai_assistant.services.extraction_schema import validate_extraction
from apps.ai_assistant.services.llm_router import LLMRouter
from apps.ai_assistant.services.seller_draft_data import plain
from apps.products.models import Category
from .product_seo import seo_from_extraction
from .category_matcher import match_existing_category
from .inference_cache import cached_evidence
from .product_analysis import read_labels
from .product_fusion import fuse_product_results
from apps.products.services.product_service import AI_ATTRIBUTES


def extract_product_form(image, owner=None, *, verify_labels=False, labels_only=False):
    categories = list(Category.objects.filter(is_active=True).order_by('id').values('id', 'name'))
    analyze = LLMRouter().analyze_image
    if labels_only:
        extracted = fuse_product_results(read_labels(image), None)
    else:
        extracted = validate_extraction(cached_evidence(owner, image, categories, analyze, verify_labels=verify_labels)
                                        if owner is not None else analyze(image, categories, verify_labels=verify_labels))
    fields = {}
    category = None
    review_fields = []
    # Printed labels remain useful when vision fails; never invent an identity.
    for field in ('brand', 'model'):
        observation = extracted[field]
        if observation['value'] and observation['confidence'] >= settings.AI_HIGH_CONFIDENCE_THRESHOLD:
            fields[field] = plain(observation['value'], 200)
    if extracted['identification'] == 'single_product':
        if extracted['product_name']['confidence'] >= settings.AI_LOW_CONFIDENCE_THRESHOLD:
            fields['name'] = plain(extracted['product_name']['value'], 200)
            if (extracted['product_name']['confidence'] < settings.AI_HIGH_CONFIDENCE_THRESHOLD
                    or 'name' in extracted['uncertain_fields']):
                review_fields.append('name')
        fields['description'] = plain(extracted['description'], 10000)
        fields['short_description'] = plain(extracted['short_description'], 500)
        fields.update(seo_from_extraction(extracted))
        for field in AI_ATTRIBUTES:
            observation = extracted.get(field, {})
            if observation.get('value') and observation.get('confidence', 0) >= settings.AI_HIGH_CONFIDENCE_THRESHOLD:
                fields[field] = plain(observation['value'], 200)
        category = match_existing_category(extracted['category'])
        if category and extracted['category']['confidence'] >= settings.AI_HIGH_CONFIDENCE_THRESHOLD:
            fields['category'] = category.pk
    return {
        'fields': fields, 'identification': extracted['identification'],
        'suggested_category': {'id': category.pk, 'name': category.name} if category else None,
        'brand': plain(extracted['brand']['value'], 200) if extracted['brand']['value'] and extracted['brand']['confidence'] >= settings.AI_HIGH_CONFIDENCE_THRESHOLD else None,
        'product_type': plain(extracted['product_type']['value'], 200) if extracted['identification'] == 'single_product'
            and extracted['product_type']['value'] and extracted['product_type']['confidence'] >= settings.AI_HIGH_CONFIDENCE_THRESHOLD else None,
        'visible_features': extracted['visible_features'], 'visible_text': extracted['visible_text'],
        'uncertain_fields': extracted['uncertain_fields'], 'categories': categories,
        'analysis_warnings': extracted['analysis_warnings'],
        'analysis_status': 'partial' if extracted['analysis_warnings'] else 'complete',
        'review_fields': review_fields,
        'sources': {field: extracted[field]['source'] for field in AI_ATTRIBUTES if field in fields},
        'description_guidance': extracted.get('description_guidance',''),
        'identification_reason': (
            'Multiple distinct products were detected. Use a photo of the one item to list.'
            if extracted['identification'] == 'multiple_products' else
            'Vision could not identify the general product type confidently. Unknown brand or model is allowed.'
            if extracted['identification'] == 'unclear' and extracted.get('vlm_result') else
            'Check the printed label proposals and enter the other product details.'
            if extracted['identification'] == 'unclear' else ''
        ),
        'requires_input': ['price', 'stock_quantity'] + (['category'] if not fields.get('category') else []),
    }
