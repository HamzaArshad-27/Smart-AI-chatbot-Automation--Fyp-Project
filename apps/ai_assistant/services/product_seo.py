"""Plain-text listing metadata, generated only from supplied product evidence."""
from django.core.exceptions import ValidationError
from django.utils.html import strip_tags


def seo_from_extraction(extracted):
    # Older provider responses/drafts can omit SEO; reuse their generated copy.
    title = extracted.get('seo_title') or extracted['product_name'].get('value') or ''
    description = extracted.get('seo_description') or extracted.get('short_description') or extracted.get('description') or ''
    return {'seo_title': ' '.join(strip_tags(title).split())[:70],
            'seo_description': ' '.join(strip_tags(description).split())[:160]}


def validate_generated_seo(result):
    if not isinstance(result, dict) or set(result) != {'seo_title', 'seo_description'}:
        raise ValidationError('The model did not return valid SEO metadata. Retry or enter it manually.')
    clean = {}
    for field, limit in [('seo_title', 70), ('seo_description', 160)]:
        value = result.get(field)
        if not isinstance(value, str):
            raise ValidationError('SEO metadata must be text.')
        value = ' '.join(strip_tags(value).split())
        if not value or len(value) > limit:
            raise ValidationError(f'{field.replace("_", " ")} must contain 1 to {limit} characters.')
        clean[field] = value
    return clean
