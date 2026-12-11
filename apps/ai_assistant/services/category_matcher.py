"""Resolve only existing active categories; semantic uncertainty needs seller review."""
from apps.products.models import Category


def match_existing_category(proposal):
    categories = Category.objects.filter(is_active=True)
    match = categories.filter(pk=proposal.get('existing_category_id')).first() if proposal.get('existing_category_id') else None
    if not match and proposal.get('suggested_name'):
        match = categories.filter(name__iexact=proposal['suggested_name'].strip()).first()
    return match
