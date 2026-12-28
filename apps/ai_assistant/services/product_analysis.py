"""Shared VLM-first extraction. Workers return evidence and never write drafts."""
import io
import logging
import time
import uuid

from django.conf import settings

from .extraction_schema import VisionError
from .local_runtime import inference_budget, inference_id, run_bounded
from .ocr_service import OCRService, OCRError
from .product_fusion import fuse_product_results
from .vlm_client import LocalVLMClient

logger = logging.getLogger(__name__)


def read_labels(image):
    if not settings.OCR_ENABLED:
        raise VisionError('Label verification is disabled. Enter the printed details manually.')
    try:
        return run_bounded('ocr', 1, settings.OCR_TIMEOUT,
                           lambda deadline, trace: OCRService().extract_text(image))
    except OCRError as exc:
        raise VisionError(str(exc)) from exc


def analyze_product_locally(image, categories, *, verify_labels=False):
    started = time.monotonic()
    trace = inference_id()
    if trace == '-':
        trace = uuid.uuid4().hex[:12]
    image.seek(0)
    raw = image.read(settings.AI_PRODUCT_MAX_IMAGE_MB * 1024 * 1024 + 1)
    with inference_budget(settings.AI_IMAGE_BUDGET, trace):
        warnings = []
        try:
            vlm = LocalVLMClient().analyze_product(io.BytesIO(raw), available_categories=categories)
        except VisionError as exc:
            if not (settings.OCR_ENABLED and verify_labels):
                raise
            vlm = None
            warnings.append(str(exc))
        ocr = None
        if settings.OCR_ENABLED and (verify_labels or (vlm or {}).get('verify_label')):
            try:
                ocr = read_labels(io.BytesIO(raw))
            except VisionError as exc:
                warnings.append(str(exc))
        if vlm is None and ocr is None:
            raise VisionError('Image analysis is unavailable. Retry or enter product details manually.')
        result = fuse_product_results(ocr, vlm, warnings)
        logger.info('seller_analysis id=%s elapsed=%.3f identification=%s ocr=%s warnings=%s',
                    trace, time.monotonic() - started, result['identification'], ocr is not None, len(warnings))
        return result
