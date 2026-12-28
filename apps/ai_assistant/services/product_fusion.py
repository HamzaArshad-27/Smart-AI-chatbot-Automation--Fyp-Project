"""Deterministic OCR-first printed evidence and VLM-first visual observations."""
import copy
import logging
import re
import time

from django.conf import settings

from .extraction_schema import ProductExtraction, validate_extraction

logger = logging.getLogger(__name__)
COMMERCIAL = ('price', 'compare_price', 'cost_per_item', 'stock_quantity', 'sku', 'barcode', 'weight', 'dimensions')


def _key(value):
    return re.sub(r'[^\w]', '', value.casefold())


def empty_extraction():
    item = {'value': None, 'confidence': 0.0}
    return {**{field: dict(item) for field in ('product_name', 'product_type', 'brand', 'model', 'color', 'material')},
            **{field: None for field in COMMERCIAL}, 'identification': 'unclear',
            'category': {'suggested_name': None, 'existing_category_id': None, 'confidence': 0.0},
            'visible_features': [], 'visible_text': [], 'short_description': '', 'description': '',
            'uncertain_fields': []}


def fuse_product_results(ocr, vlm, warnings=()):
    started=time.monotonic()
    # Strict schema bounds all VLM content before it can become a suggestion.
    result = validate_extraction(vlm or empty_extraction())
    original = copy.deepcopy(result)
    uncertain = set(result['uncertain_fields'])
    blocks = (ocr or {}).get('text_blocks', [])[:100]
    blocks = [b for b in blocks if isinstance(b, dict) and isinstance(b.get('text'), str)
              and 0 < len(b['text']) <= 500 and isinstance(b.get('confidence'), (int, float))
              and 0 <= b['confidence'] <= 1]
    printed = result['visible_text']
    result['visible_text'] = list(dict.fromkeys([b['text'] for b in blocks] + printed))[:30]
    rejected = []
    conflicts = []
    for field in ('brand', 'model'):
        candidate = result[field]['value']
        explicit = None
        matched = None
        for block in blocks:
            label = re.match(r'^\s*' + field + r'\s*[:#=]\s*(.{1,200})$', block['text'], re.I)
            if label:
                explicit = {'value': label.group(1).strip(), 'confidence': block['confidence'], 'source': 'ocr'}
            if candidate:
                # Preserve exact OCR spelling even when punctuation differs.
                if _key(block['text']) == _key(candidate):
                    matched = {'value': block['text'], 'confidence': block['confidence'], 'source': 'ocr'}
                else:
                    match = re.search(r'(?<!\w)' + re.escape(candidate) + r'(?!\w)', block['text'], re.I)
                    if match:
                        matched = {'value': match.group(0), 'confidence': block['confidence'], 'source': 'ocr'}
        observation = explicit or matched
        label_match = next((match.group(0) for excerpt in printed
                            if candidate and (match := re.search(r'(?<!\w)' + re.escape(candidate) + r'(?!\w)', excerpt, re.I))), None)
        if observation:
            if candidate and _key(candidate) != _key(observation['value']):
                uncertain.add(field)
                rejected.extend((candidate, observation['value']))
                conflicts.append(f'Printed {field} readings disagree. Enter the correct value after checking the product.')
                observation = {'value': None, 'confidence': 0.0, 'source': 'fusion'}
            elif candidate:
                observation['source'] = 'fusion'
            result[field] = observation
        elif label_match and result['verify_label'] != field:
            result[field] = {**result[field], 'value': label_match, 'source': 'vlm_label'}
        else:
            if candidate:
                rejected.append(candidate)
                uncertain.add(field)
            result[field] = {'value': None, 'confidence': 0.0, 'source': 'ocr'}
    # Do not leave rejected printed identities embedded in generated listing copy.
    for candidate in rejected:
        pattern = r'(?<!\w)' + re.escape(candidate) + r'(?!\w)'
        for field in ('short_description', 'description', 'seo_title', 'seo_description'):
            result[field] = re.sub(pattern, '', result.get(field, ''), flags=re.I).strip()
        if candidate and result['product_name']['value']:
            original_name = result['product_name']['value']
            revised_name = re.sub(pattern, '', original_name, flags=re.I).strip() or None
            if revised_name != original_name:
                result['product_name']['value'] = revised_name
                result['product_name']['confidence'] = min(result['product_name']['confidence'], settings.AI_LOW_CONFIDENCE_THRESHOLD)
                uncertain.add('name')
    for field in ('product_name', 'product_type', 'color', 'material'):
        observation = result[field]
        observation['source'] = 'vlm'
        if observation['value'] and observation['confidence'] < settings.AI_HIGH_CONFIDENCE_THRESHOLD:
            uncertain.add('name' if field == 'product_name' else field)
        if observation['confidence'] < settings.AI_LOW_CONFIDENCE_THRESHOLD:
            observation['value'] = None
    # Rejecting an exact identity must not discard recognition of the general object.
    # Only a VLM that actually saw one product can provide this fallback; OCR alone
    # and genuinely ambiguous/multiple-object responses never invent a listing.
    if result['identification'] == 'single_product':
        name = result['product_name']
        kind = result['product_type']
        if kind['value']:
            for candidate in rejected:
                kind['value'] = re.sub(r'(?<!\w)' + re.escape(candidate) + r'(?!\w)',
                                       '', kind['value'], flags=re.I).strip() or None
                if not kind['value']:
                    break
        if (not name['value'] or name['confidence'] < settings.AI_HIGH_CONFIDENCE_THRESHOLD) and (
            kind['value'] and kind['confidence'] >= settings.AI_LOW_CONFIDENCE_THRESHOLD
            and kind['value'].casefold() not in {value.casefold() for value in rejected}
        ):
            # A generic name avoids reintroducing rejected brand/model text.
            if not name['value'] or name['confidence'] < kind['confidence']:
                result['product_name'] = {**kind, 'source': 'vlm'}
                uncertain.add('name')
    # No recognizable name or type remains: ask for a better photo or manual details.
    if result['identification'] == 'single_product' and not result['product_name']['value']:
        result['identification'] = 'unclear'
    if result['identification'] == 'multiple_products':
        for field in ('brand', 'model'):
            result[field] = {'value': None, 'confidence': 0.0, 'source': 'vlm'}
    for field in COMMERCIAL:
        result[field] = None
    result['uncertain_fields'] = sorted(uncertain)[:30]
    result['analysis_warnings'] = (list(warnings) + conflicts)[:10]
    result['ocr_result'] = {'text_blocks': blocks, 'full_text': '\n'.join(b['text'] for b in blocks)[:12000]}
    result['vlm_result'] = original if vlm else {}
    logger.info('Product evidence fusion completed uncertain=%s elapsed=%.4fs', len(uncertain),time.monotonic()-started)
    return validate_extraction(result)
