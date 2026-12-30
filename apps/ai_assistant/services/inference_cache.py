"""Owner-scoped evidence caching and token-fenced leases."""
import hashlib
import json
import logging
import threading
import uuid

from django.conf import settings
from django.core.cache import cache, caches
from django.core.cache.backends.redis import RedisCache

from .extraction_schema import VisionError, validate_extraction

_lock = threading.Lock()
logger = logging.getLogger(__name__)


class EvidenceBusy(VisionError):
    pass


def acquire(key, seconds):
    token = uuid.uuid4().hex
    with _lock:
        return token if cache.add(key, token, timeout=seconds) else None


def release(key, token):
    configured_cache = caches['default']
    if isinstance(configured_cache, RedisCache):
        redis_key = configured_cache.make_key(key)
        backend = configured_cache._cache
        backend.get_client(redis_key, write=True).eval(
            "if redis.call('GET', KEYS[1]) == ARGV[1] then return redis.call('DEL', KEYS[1]) end",
            1, redis_key, backend._serializer.dumps(token),
        )
    else:
        with _lock:
            if cache.get(key) == token:
                cache.delete(key)


def publish_if_owner(lease, token, key, value, seconds):
    configured_cache = caches['default']
    if isinstance(configured_cache, RedisCache):
        backend = configured_cache._cache
        lease_key, state_key = configured_cache.make_key(lease), configured_cache.make_key(key)
        backend.get_client(lease_key, write=True).eval(
            "if redis.call('GET', KEYS[1]) == ARGV[1] then redis.call('SET', KEYS[2], ARGV[2], 'EX', ARGV[3]); return 1 end",
            2, lease_key, state_key, backend._serializer.dumps(token), backend._serializer.dumps(value), seconds,
        )
    else:
        with _lock:
            if cache.get(lease) == token:
                cache.set(key, value, timeout=seconds)


def cached_evidence(owner, image, categories, analyze, *, verify_labels=False):
    image.seek(0)
    digest = hashlib.sha256(image.read()).hexdigest()
    image.seek(0)
    configuration = [getattr(settings, name) for name in (
        'VLM_PROVIDER', 'VLM_MODEL', 'VLM_MAX_SIDE', 'VLM_MAX_TOKENS', 'VLM_CONTEXT',
        'OCR_ENABLED', 'OCR_MODEL', 'OCR_DEVICE', 'OCR_MAX_SIDE', 'OCR_DETECTION_MODEL_DIR',
        'OCR_RECOGNITION_MODEL_DIR', 'AI_HIGH_CONFIDENCE_THRESHOLD', 'AI_LOW_CONFIDENCE_THRESHOLD',
        'SELLER_DESCRIPTION_MODEL',
    )]
    fingerprint = hashlib.sha256(json.dumps(['evidence-v4', settings.AI_VLM_MODEL_REVISION,
                                             configuration, verify_labels, categories]).encode()).hexdigest()
    key = f'product-evidence:{owner}:{fingerprint}:{digest}'
    cached = cache.get(key)
    if cached is not None:
        logger.info('seller_evidence cache=hit')
        return cached
    busy = key + ':busy'
    token = acquire(busy, settings.AI_IMAGE_BUDGET + settings.SELLER_DESCRIPTION_TIMEOUT + 15)
    if not token:
        raise EvidenceBusy('This image is already being analyzed. Retry shortly or enter the details manually.')
    try:
        cached = cache.get(key)
        if cached is not None:
            logger.info('seller_evidence cache=hit')
            return cached
        logger.info('seller_evidence cache=miss')
        result = validate_extraction(analyze(image, categories, verify_labels=True) if verify_labels else analyze(image, categories))
        if (settings.AI_IMAGE_CACHE_TTL > 0 and result['identification'] == 'single_product'
                and not (result.get('analysis_warnings') or result.get('description_guidance'))):
            publish_if_owner(busy, token, key, result, settings.AI_IMAGE_CACHE_TTL)
        return result
    finally:
        release(busy, token)
