"""No product writes: image autofill is available to normal product-form owners."""
import logging
import json
import time
import uuid

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.core.cache import cache
from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.http import require_POST

from apps.ai_assistant.services.draft_images import validate_product_image
from apps.ai_assistant.services.extraction_schema import VisionError
from apps.ai_assistant.services.inference_cache import EvidenceBusy
from apps.ai_assistant.services.local_runtime import inference_budget
from apps.ai_assistant.services.product_form_extraction import extract_product_form
from apps.ai_assistant.services.llm_router import LLMRouter
from apps.ai_assistant.services.product_seo import validate_generated_seo
from apps.ai_assistant.services.seller_draft_data import plain
from apps.ai_assistant.services.product_description_writer import reviewed_listing_copy
from apps.ai_assistant.services.ollama_client import OllamaClientError

logger = logging.getLogger(__name__)


def _active_product_owner(user):
    try:
        if user.role == 'company':
            return user.company_profile.is_active
        if user.role == 'seller':
            return user.seller_profile.is_active and user.seller_profile.company.is_active
    except ObjectDoesNotExist:
        pass
    return False


def _rate_limited(user):
    key = f'product_autofill:{user.pk}:{int(timezone.now().timestamp()) // 60}'
    if not cache.add(key, 1, timeout=65):
        try:
            return cache.incr(key) > settings.AI_PRODUCT_RATE_LIMIT
        except ValueError:
            pass
    return False


@login_required
@require_POST
def autofill_product(request):
    if not _active_product_owner(request.user):
        return JsonResponse({'error': 'Only active company and seller accounts can analyze product images.'}, status=403)
    if _rate_limited(request.user):
        return JsonResponse({'error': 'Too many requests. Wait a minute and retry.'}, status=429)
    try:
        started = time.monotonic()
        trace = uuid.uuid4().hex[:12]
        with inference_budget(settings.AI_IMAGE_BUDGET + settings.SELLER_DESCRIPTION_TIMEOUT, trace):
            upload = request.FILES.get('image')
            parsed = time.monotonic()
            image = validate_product_image(upload)
            decoded = time.monotonic()
            result = extract_product_form(image, request.user.pk, verify_labels=request.POST.get('verify_labels') == '1',
                                          labels_only=request.POST.get('labels_only') == '1')
        logger.info('Product form proposals ready id=%s parse=%.3f decode=%.3f elapsed=%.3f',
                    trace, parsed - started, decoded - parsed, time.monotonic() - started)
        return JsonResponse(result)
    except ValidationError as exc:
        return JsonResponse({'error': ' '.join(exc.messages)}, status=400)
    except EvidenceBusy as exc:
        return JsonResponse({'error': str(exc)}, status=409)
    except VisionError as exc:
        return JsonResponse({'error': str(exc)}, status=503)
    except Exception as exc:
        logger.warning('Product form image analysis failed kind=%s', type(exc).__name__)
        return JsonResponse({'error': 'Image analysis is unavailable. Retry or fill the fields manually.'}, status=503)


@login_required
@require_POST
def generate_seo(request):
    if not _active_product_owner(request.user):
        return JsonResponse({'error': 'Only active company and seller accounts can generate product SEO.'}, status=403)
    if _rate_limited(request.user):
        return JsonResponse({'error': 'Too many requests. Wait a minute and retry.'}, status=429)
    try:
        if len(request.body) > 45000:
            raise ValidationError('Product text is too large.')
        payload = json.loads(request.body)
        if not isinstance(payload, dict):
            raise ValidationError('Provide a product name and description.')
        facts = {key: plain(payload.get(key, ''), limit) for key, limit in
                 [('name', 200), ('description', 10000), ('short_description', 500)]}
        if not facts['name'] or not (facts['description'] or facts['short_description']):
            raise ValidationError('Enter a product name and description, or analyze an image first.')
        result = LLMRouter().generate_product_seo(facts)
        if not result:
            return JsonResponse({'error': 'The local text model is unavailable. Start Ollama and retry, or enter SEO manually.'}, status=503)
        return JsonResponse({'fields': validate_generated_seo(result)})
    except (ValueError, UnicodeDecodeError):
        return JsonResponse({'error': 'Invalid JSON payload.'}, status=400)
    except ValidationError as exc:
        return JsonResponse({'error': ' '.join(exc.messages)}, status=400)
    except Exception as exc:
        logger.warning('SEO generation failure kind=%s', type(exc).__name__)
        return JsonResponse({'error': 'SEO generation is unavailable. Retry or enter it manually.'}, status=503)


@login_required
@require_POST
def generate_description(request):
    if not _active_product_owner(request.user):
        return JsonResponse({'error': 'Only active company and seller accounts can generate listing copy.'}, status=403)
    if _rate_limited(request.user):
        return JsonResponse({'error': 'Too many requests. Wait a minute and retry.'}, status=429)
    try:
        if len(request.body) > 65536:
            raise ValidationError('Product details are too large.')
        payload = json.loads(request.body)
        if not isinstance(payload, dict) or not isinstance(payload.get('facts'), dict):
            raise ValidationError('Provide reviewed product details.')
        facts = dict(payload['facts'])
        facts.setdefault('description', payload.get('description', ''))
        return JsonResponse({'description': reviewed_listing_copy(facts, payload.get('notes', ''))})
    except (ValueError, ValidationError) as exc:
        return JsonResponse({'error': ' '.join(exc.messages) if isinstance(exc, ValidationError) else 'Invalid JSON payload.'}, status=400)
    except OllamaClientError:
        return JsonResponse({'error': 'Local copy generation is unavailable. Retry or enter your description manually.'}, status=503)
