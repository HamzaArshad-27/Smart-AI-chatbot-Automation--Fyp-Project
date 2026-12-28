"""Compatibility helpers; all product selection delegates to the live buyer retrieval service."""
import re
from apps.products.models import Category
from .services.product_retrieval import retrieve_products, serialize_products


def get_all_categories(limit=20):
    return list(Category.objects.filter(is_active=True).order_by('name').values('id','name','slug')[:min(limit,100)])


def extract_category_keyword(user_message, categories_list):
    for item in categories_list:
        name=item['name'] if isinstance(item,dict) else str(item)
        if re.search(r'\b'+re.escape(name)+r'\b',user_message or '',re.I):
            return name
    return None


def get_products_by_category(category_input, limit=5):
    try:
        category=Category.objects.filter(pk=int(category_input),is_active=True).first()
    except (TypeError,ValueError):
        category=Category.objects.filter(name__iexact=str(category_input),is_active=True).first()
    if not category:return []
    return serialize_products(retrieve_products({'category':category.name})[:min(limit,16)])


def search_products(keyword, limit=5):
    return serialize_products(retrieve_products({'query':keyword or ''})[:min(limit,16)])


def get_featured_products(limit=5):
    return serialize_products(retrieve_products({},sort='featured')[:min(limit,16)])
