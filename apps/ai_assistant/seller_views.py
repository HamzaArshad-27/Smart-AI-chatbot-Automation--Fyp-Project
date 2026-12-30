"""Seller-only HTTP adapters; buyer chat endpoints remain separate."""
import json
import logging
from functools import wraps

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.core.cache import cache
from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.db import IntegrityError
from django.http import FileResponse, Http404, JsonResponse
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from apps.ai_assistant.models import SellerProductDraft
from apps.ai_assistant.services.draft_images import validate_product_image
from apps.ai_assistant.services.seller_drafts import DraftConflict, owned_draft, process_turn, serialize_draft, start_draft

logger = logging.getLogger(__name__)


def seller_only(view):
    @login_required
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        try:
            seller = request.user.seller_profile
            allowed = (request.user.role == 'seller' and seller.is_active and seller.company.is_active)
        except ObjectDoesNotExist:
            allowed = False
        if not allowed:
            return JsonResponse({'error': 'Only active seller accounts can use the product assistant.'}, status=403)
        return view(request, *args, **kwargs)
    return wrapped


def _rate_limit(user):
    key = f'seller_ai_rate:{user.pk}:{int(timezone.now().timestamp()) // 60}'
    if cache.add(key, 1, timeout=65):
        return False
    try:
        return cache.incr(key) > settings.AI_PRODUCT_RATE_LIMIT
    except ValueError:
        return False


def _json(request):
    if len(request.body) > 12000:
        raise ValidationError('Message is too large.')
    try:
        payload = json.loads(request.body)
    except (ValueError, UnicodeDecodeError):
        raise ValidationError('Invalid JSON payload.')
    if not isinstance(payload, dict):
        raise ValidationError('JSON object required.')
    return payload


def _error(exc):
    if isinstance(exc, DraftConflict):
        return JsonResponse({'error': str(exc)}, status=409)
    if isinstance(exc, ValidationError):
        return JsonResponse({'error': ' '.join(exc.messages)}, status=400)
    logger.warning('Product creation failure kind=%s', type(exc).__name__)
    return JsonResponse({'error': 'The product could not be saved. Your draft remains available; review and retry.'}, status=503)


@seller_only
@require_GET
def assistant_page(request):
    return render(request, 'ai_assistant/seller_product_assistant.html', {
        'seller': request.user.seller_profile, 'max_image_mb': settings.AI_PRODUCT_MAX_IMAGE_MB,
        'ocr_enabled': settings.OCR_ENABLED,
        'image_timeout': settings.AI_IMAGE_BUDGET + settings.SELLER_DESCRIPTION_TIMEOUT + 10,
    })


@seller_only
@require_POST
def start_api(request):
    if _rate_limit(request.user):
        return JsonResponse({'error': 'Too many requests. Please wait a minute.'}, status=429)
    return JsonResponse({'draft': serialize_draft(start_draft(request.user))}, status=201)


@seller_only
@require_GET
def draft_api(request):
    try:
        if request.GET.get('draft_id'):
            draft = owned_draft(request.user, request.GET['draft_id'])
        else:
            draft = SellerProductDraft.objects.filter(user=request.user, seller=request.user.seller_profile,
                company=request.user.seller_profile.company, expires_at__gt=timezone.now()).exclude(
                status__in=['created', 'cancelled']).first()
        response = JsonResponse({'draft': serialize_draft(draft) if draft else None})
        response['Cache-Control'] = 'no-store'
        return response
    except DraftConflict as exc:
        return _error(exc)


@seller_only
@require_GET
def image_api(request, draft_id):
    try:
        draft = owned_draft(request.user, draft_id)
    except DraftConflict as exc:
        return _error(exc)
    if draft.uploaded_image:
        source = draft.uploaded_image
    elif draft.created_product and draft.created_product.images.exists():
        source = draft.created_product.images.first().image
    else:
        raise Http404('Image not found')
    try:
        response = FileResponse(source.open('rb'))
    except FileNotFoundError:
        raise Http404('Image not found')
    response['Cache-Control'] = 'private, no-store'
    response['X-Content-Type-Options'] = 'nosniff'
    return response


def _turn(request, action):
    if _rate_limit(request.user):
        return JsonResponse({'error': 'Too many requests. Please wait a minute.'}, status=429)
    try:
        review_values = None
        notes = ''
        if action == 'upload':
            payload = request.POST
            # Ownership is checked before image decoding or local analysis.
            owned_draft(request.user, payload.get('draft_id'))
            image = validate_product_image(request.FILES.get('image'))
            try:
                revision = int(payload.get('revision', ''))
            except (ValueError, TypeError):
                raise ValidationError('Draft revision required.')
            message = ''
        else:
            payload = _json(request)
            revision = payload.get('revision')
            message = payload.get('message', '')
            image = None
            if action == 'chat' and payload.get('operation') == 'review':
                from .services.seller_draft_data import FIELDS
                review_values = payload.get('values')
                if not isinstance(review_values, dict) or not review_values or set(review_values) - set(FIELDS):
                    raise ValidationError('Provide valid product details to review.')
                action = 'review'
            elif action == 'chat' and payload.get('operation') == 'compose':
                notes = payload.get('notes', '')
                if not isinstance(notes, str) or len(notes) > 2000:
                    raise ValidationError('Use at most 2000 characters of reviewed notes.')
                action = 'compose'
            elif action == 'chat' and payload.get('operation') == 'verify_labels':
                action = 'verify_labels'
            if not isinstance(message, str) or len(message) > 2000 or (action == 'chat' and not message.strip()):
                raise ValidationError('Enter a message of 1 to 2000 characters.')
        draft = process_turn(request.user, payload.get('draft_id'), action=action, revision=revision,
                             message=message.strip(), image=image, review_values=review_values, notes=notes)
        result = {'draft': serialize_draft(draft)}
        if action == 'compose':
            result['description'] = getattr(draft, 'generated_description', None)
        if action == 'review':
            result['review_error'] = getattr(draft, 'review_error', False)
        return JsonResponse(result)
    except (ValidationError, DraftConflict, IntegrityError) as exc:
        return _error(exc)
    except Http404:
        raise
    except Exception as exc:
        return _error(exc)


@seller_only
@require_POST
def upload_api(request):
    return _turn(request, 'upload')


@seller_only
@require_POST
def chat_api(request):
    return _turn(request, 'chat')


@seller_only
@require_POST
def confirm_api(request):
    return _turn(request, 'publish')


@seller_only
@require_POST
def save_api(request):
    return _turn(request, 'save')


@seller_only
@require_POST
def publish_api(request):
    return _turn(request, 'publish')


@seller_only
@require_POST
def cancel_api(request):
    return _turn(request, 'cancel')
