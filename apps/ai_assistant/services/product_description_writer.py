"""Compose editable listing copy from image evidence or seller-reviewed details."""
import re
from typing import Annotated

from django.core.exceptions import ValidationError
from django.utils.html import strip_tags
from pydantic import BaseModel, ConfigDict, Field


class ListingSentenceOrder(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    sentence_ids: list[int] = Field(min_length=7, max_length=8)


class DraftListingCopy(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, str_strip_whitespace=True)
    lines: list[Annotated[str, Field(min_length=10, max_length=220)]] = Field(min_length=1, max_length=6)


class ImageListingCopy(DraftListingCopy):
    lines: list[Annotated[str, Field(min_length=10, max_length=220)]] = Field(min_length=5, max_length=6)


def describe_image_evidence(extracted, router):
    """Expand recognized objects into editable listing copy using fused evidence."""
    from django.conf import settings
    from .ollama_client import OllamaClientError

    if extracted['identification'] != 'single_product':
        return extracted
    facts = {
        label: value
        for label in ('product_name', 'product_type', 'brand', 'model', 'color', 'material')
        if (observation := extracted[label])['confidence'] >= settings.AI_HIGH_CONFIDENCE_THRESHOLD
        and (value := ' '.join(strip_tags(observation['value'] or '').split()))
        and not _instruction(value)
    }
    # Keep the general identity available when an exact name needs review.
    if 'product_name' not in facts and 'product_type' not in facts:
        return {**extracted, 'description_guidance': 'Confirm the product name before adding detailed copy.'}
    features = [
        feature for raw in extracted['visible_features'][:8]
        if (feature := ' '.join(strip_tags(raw).split())) and not _instruction(feature)
    ]
    if not features and not facts.keys() & {'brand', 'model', 'color', 'material'}:
        return {**extracted, 'description_guidance':
                'Add visible details about this product to expand the image summary.'}
    facts['visible_features'] = features
    try:
        description = _compose_description(router, facts, ImageListingCopy)
        return {**extracted, 'description': description, 'description_guidance': ''}
    except OllamaClientError:
        pass
    return {**extracted, 'description_guidance':
            'Detailed copy is unavailable. Review the image summary and add any confirmed details.'}


def _word_count(text):
    return len(text.split())


def _compose_description(router, facts, schema, *, min_words=6):
    from .ollama_client import OllamaClientError

    result = router.compose_image_description(facts, schema)
    lines = [' '.join(strip_tags(line).split()) for line in result.lines]
    if len(set(line.casefold() for line in lines)) != len(lines) or any(
            len(line.split()) < min_words or _instruction(line) for line in lines):
        raise OllamaClientError('The model returned an invalid product description.')
    return '\n'.join(lines)


def reviewed_listing_copy(values, notes=''):
    """Generate a preview from the seller's product details and optional notes."""
    from .llm_router import LLMRouter
    from .seller_draft_data import normalize_field, plain
    from apps.products.forms import ProductAttributesForm

    name = normalize_field('name', values.get('name', ''))
    if not name:
        raise ValidationError('Enter a product name before generating a description.')
    if values.get('category') not in (None, ''):
        normalize_field('category', values['category'])
    attributes = ProductAttributesForm(values)
    if not attributes.is_valid():
        raise ValidationError('Review the optional product attributes before generating a description.')
    sentences = [f'This listing is for {name.rstrip(".!?")}.']
    templates = {'brand': 'The brand is {}.', 'model': 'Its model is {}.',
                 'product_type': 'The product type is {}.', 'color': 'Its color is {}.',
                 'material': 'It is made of {}.'}
    for key, template in templates.items():
        value = attributes.cleaned_data.get(key)
        if value and value.casefold() != name.casefold() and value.casefold() not in name.casefold():
            sentences.append(template.format(value.rstrip('.!?')))
    reviewed_notes = []
    for note in plain(notes, 2000).splitlines()[:12]:
        note = note.strip().rstrip('.!?').strip()
        if note and len(note) <= 300 and not _instruction(note):
            reviewed_notes.append(note)
            if len(note.split()) >= 4:
                sentences.append(note[0].upper() + note[1:] + '.')
    sentences = list(dict.fromkeys(sentences))
    sentences = [sentence for sentence in sentences if not re.search(r'[.!?](?:\s|$)', sentence[:-1])]
    if len(sentences) < 7 or sum(sorted(map(_word_count, sentences), reverse=True)[:8]) < 90:
        facts = {key: value for key, value in attributes.cleaned_data.items() if value and not _instruction(value)}
        details = list(reviewed_notes)
        for field, limit in (('short_description', 500), ('description', 10000)):
            text = plain(values.get(field, ''), limit)
            details.extend(line.strip()[:400] for line in text.splitlines()[:6]
                           if line.strip().rstrip('.!?').casefold() != name.rstrip('.!?').casefold()
                           and line.strip() and not _instruction(line))
        if not (facts or details):
            raise ValidationError('Add more reviewed details, such as the color, a feature, or a short description.')
        return _compose_description(LLMRouter(), {
            'product_name': name, **facts, 'reviewed_details': list(dict.fromkeys(details)),
        }, DraftListingCopy, min_words=4)
    candidates = dict(enumerate(sentences, start=1))
    result = LLMRouter().select_listing_sentences(candidates, ListingSentenceOrder)
    ids = result.sentence_ids
    if ids[0] != 1 or len(set(ids)) != len(ids) or any(index not in candidates for index in ids):
        raise ValidationError('The model returned an invalid description plan. Retry or write the description manually.')
    copy = ' '.join(candidates[index] for index in ids)
    if _word_count(copy) >= 90:
        return copy
    # Keep the model's ordering preference when its selections carry enough detail.
    # A short selection can be expanded with longer reviewed facts without a retry.
    remaining = sorted(candidates, key=lambda index: (-_word_count(candidates[index]), index))
    detailed = [1] + sorted(index for index in [index for index in remaining if index != 1][:7])
    copy = ' '.join(candidates[index] for index in detailed)
    if _word_count(copy) < 90:
        raise ValidationError('Add one or two more detailed, reviewed facts or write the description manually.')
    return copy


def _instruction(text):
    return bool(re.search(r'ignore\s+(all|previous|rules)|system\s*prompt|set\s+(the\s+)?price|reveal|password|api.?key|<[^>]+>|https?://', text, re.I))
