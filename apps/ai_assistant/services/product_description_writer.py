"""Render factual listing copy from seller-reviewed details."""
import re

from django.core.exceptions import ValidationError
from pydantic import BaseModel, ConfigDict, Field


class ListingSentenceOrder(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    sentence_ids: list[int] = Field(min_length=7, max_length=8)


def _word_count(text):
    return len(text.split())


def reviewed_listing_copy(values, notes=''):
    """Render only reviewed sentences. The model may select and order, never add claims."""
    from .llm_router import LLMRouter
    from .seller_draft_data import normalize_field, plain
    from apps.products.forms import ProductAttributesForm

    name = normalize_field('name', values.get('name', ''))
    normalize_field('category', values.get('category'))
    if not name:
        raise ValidationError('Enter a product name before generating a description.')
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
    for note in plain(notes, 2000).splitlines()[:12]:
        note = note.strip().rstrip('.!?').strip()
        if note and len(note) <= 300 and len(note.split()) >= 4 and not _instruction(note):
            sentences.append(note[0].upper() + note[1:] + '.')
    sentences = list(dict.fromkeys(sentences))
    sentences = [sentence for sentence in sentences if not re.search(r'[.!?](?:\s|$)', sentence[:-1])]
    if len(sentences) < 7 or sum(sorted(map(_word_count, sentences), reverse=True)[:8]) < 90:
        raise ValidationError('Add more reviewed details about the product’s appearance, components or intended use. Enter one detailed factual sentence per line.')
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
