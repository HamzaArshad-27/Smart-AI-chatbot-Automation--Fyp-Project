import json
import logging
import hashlib
import time
import re
from django.conf import settings
from apps.core.currency import get_active_currency

from django.contrib.auth.decorators import login_required
from django.http import JsonResponse
from django.views.decorators.http import require_POST,require_GET
from apps.ai_assistant.chatbot import process_chat_message
from apps.ai_assistant.models import UserProductInterest
from apps.ai_assistant.services.inference_cache import acquire, publish_if_owner, release
from apps.ai_assistant.services.local_runtime import inference_budget
from django.contrib.admin.views.decorators import staff_member_required
from apps.ai_assistant.data_loader import WebsiteDataLoader, refresh_ai_data
from django.core.cache import cache
from apps.ai_assistant.data_loader import CACHE_KEY_STATS, CACHE_KEY_CATEGORIES, CACHE_KEY_TRENDING

logger = logging.getLogger(__name__)


def _is_buyer(user):
    return getattr(user, "role", "") in {"customer", "retailer"}


@login_required
@require_POST
def chat_api(request):
    if not _is_buyer(request.user):
        return JsonResponse({"error": "Only buyers can use AI chat."}, status=403)

    if len(request.body) > 16000:
        return JsonResponse({'error':'Request is too large.'},status=400)

    try:
        payload = json.loads(request.body.decode("utf-8"))
    except (TypeError, ValueError):
        return JsonResponse({"error": "Invalid JSON payload."}, status=400)

    if not isinstance(payload, dict):
        return JsonResponse({'error': 'Invalid JSON payload.'}, status=400)
    conversation = payload.get('conversation_id', 'default')
    if not isinstance(conversation, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', conversation):
        return JsonResponse({'error': 'Invalid conversation ID.'}, status=400)
    scope = hashlib.sha256(f'{request.user.pk}:{request.session.session_key}:{conversation}'.encode()).hexdigest()
    state_key, lock_key = 'buyer_chat_state:' + scope, 'buyer_chat_busy:' + scope
    if payload.get('reset') is True:
        token = acquire(lock_key, settings.BUYER_CHAT_TIMEOUT + 15)
        if not token:
            return JsonResponse({'response':'Wait for the current response before clearing the chat.','suggestions':[]},status=409)
        try:
            cache.delete(state_key)
        finally:
            release(lock_key, token)
        return JsonResponse({'response':'Chat cleared.','suggestions':[]})
    if not isinstance(payload, dict) or not isinstance(payload.get('message'), str):
        return JsonResponse({'error': 'Message must be a text value.'}, status=400)
    message = payload['message'].strip()
    if not message:
        return JsonResponse({"error": "Message is required."}, status=400)
    if len(message) > 2000:
        return JsonResponse({'error': 'Message must contain at most 2000 characters.'}, status=400)

    rate_key = f'buyer_chat_rate:{request.user.pk}:{int(time.time())//60}'
    if not cache.add(rate_key,1,timeout=65):
        try:
            if cache.incr(rate_key) > settings.BUYER_CHAT_RATE_LIMIT:
                return JsonResponse({'response':'Too many requests. Please wait a minute.','suggestions':[]},status=429)
        except ValueError:
            pass
    token = acquire(lock_key, settings.BUYER_CHAT_TIMEOUT + 15)
    if not token:
        return JsonResponse({'response':'Your previous message is still processing. Please wait.','suggestions':[]},status=409)
    try:
        with inference_budget(settings.BUYER_CHAT_TIMEOUT):
            result, updated_state = process_chat_message(
                user=request.user,
                message=message,
                graph_state=cache.get(state_key, {}),
                currency=get_active_currency(request),
            )
        publish_if_owner(lock_key, token, state_key, updated_state, 1800)
    except Exception as exc:
        logger.warning('Buyer chat processing failed kind=%s',type(exc).__name__)
        return JsonResponse(
            {
                "response": "Sorry, the assistant is temporarily unavailable. Please try again shortly.",
                "suggestions": [],
            },
            status=503,
        )
    finally:
        release(lock_key, token)
    return JsonResponse(
        {
            "response": result.get("response", ""),
            "suggestions": result.get("suggestions", []),
            "quick_replies": result.get("quick_replies", []), 
        },
        status=200,
    )


@login_required
@require_POST
def track_interest_api(request):
    if not _is_buyer(request.user):
        return JsonResponse({"error": "Only buyers can track interests."}, status=403)

    try:
        payload = json.loads(request.body.decode("utf-8"))
    except (TypeError, ValueError):
        return JsonResponse({"error": "Invalid JSON payload."}, status=400)

    if not isinstance(payload,dict) or type(payload.get('product_id')) is not int or payload['product_id'] <= 0:
        return JsonResponse({'error':'A valid product_id is required.'},status=400)
    product_id = payload.get("product_id")
    interest_type = payload.get("interest_type")
    if interest_type not in {"view", "like", "dislike"}:
        return JsonResponse({"error": "Invalid interest_type."}, status=400)

    from apps.ai_assistant.services.product_retrieval import public_products
    product = public_products().filter(id=product_id).first()
    if not product:
        return JsonResponse({"error": "Product not found."}, status=404)

    UserProductInterest.objects.create(
        user=request.user,
        product=product,
        interest_type=interest_type,
        weight=2.0 if interest_type == "like" else 1.0,
        metadata={"source": "api"},
    )
    return JsonResponse({"success": True}, status=201)


####################################################

@staff_member_required
@require_POST
def refresh_data_api(request):
    """Admin endpoint to refresh AI data"""
    try:
        refresh_ai_data()
        return JsonResponse({"success": True, "message": "Data refreshed successfully"})
    except Exception as e:
        return JsonResponse({"success": False, "error": str(e)}, status=500)


@require_GET
def get_stats_api(request):
    """Get website statistics for AI"""
    stats = cache.get(CACHE_KEY_STATS)
    if not stats:
        stats = WebsiteDataLoader.load_website_stats()
    
    categories = cache.get(CACHE_KEY_CATEGORIES)
    if not categories:
        categories = WebsiteDataLoader.load_categories()
    
    trending = cache.get(CACHE_KEY_TRENDING)
    if not trending:
        trending = WebsiteDataLoader.load_trending_products()
    
    return JsonResponse({
        "stats": stats,
        "categories": categories[:10],
        "trending": trending[:5]
    })
