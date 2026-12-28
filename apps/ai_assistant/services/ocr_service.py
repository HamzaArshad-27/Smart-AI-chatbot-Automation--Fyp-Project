"""Provisioned PP-OCRv6 predictor. Images are decoded and inferred locally."""
import io
import logging
import os
import threading
import time
from functools import lru_cache
from pathlib import Path

from django.conf import settings
from PIL import Image

logger = logging.getLogger(__name__)
_inference_lock = threading.Lock()
_ready_predictor = None


class OCRError(Exception):
    pass


@lru_cache(maxsize=2)
def _predictor(model, device, detection_dir, recognition_dir, enable_mkldnn=False):
    for directory in (detection_dir, recognition_dir):
        if not directory or not any(Path(directory, name).is_file() for name in ('inference.json', 'inference.pdmodel')) or not Path(directory, 'inference.pdiparams').is_file():
            raise OCRError('Provision both local OCR model directories before enabling OCR.')
    from paddleocr import PaddleOCR
    family = model.replace('-', '_') if model.startswith('PP_OCR') else model
    # Public setting uses PP-OCRv6-medium; Paddle's exact IDs use an underscore.
    family = family.replace('v6-', 'v6_')
    kwargs = {'text_detection_model_name': family + '_det',
              'text_recognition_model_name': family + '_rec', 'device': device,
              'enable_mkldnn': enable_mkldnn, 'cpu_threads': 4,
              'use_doc_orientation_classify': False, 'use_doc_unwarping': False,
              'use_textline_orientation': False}
    if detection_dir:
        kwargs['text_detection_model_dir'] = detection_dir
    if recognition_dir:
        kwargs['text_recognition_model_dir'] = recognition_dir
    return PaddleOCR(**kwargs)


def prepare_ocr():
    global _ready_predictor
    os.environ['PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK'] = 'True'
    started = time.monotonic()
    _ready_predictor = _predictor(settings.OCR_MODEL, settings.OCR_DEVICE,
                                  settings.OCR_DETECTION_MODEL_DIR, settings.OCR_RECOGNITION_MODEL_DIR,
                                  settings.OCR_ENABLE_MKLDNN)
    logger.info('Local OCR initialized elapsed=%.3f', time.monotonic() - started)


class OCRService:
    def extract_text(self, image):
        started = time.monotonic()
        logger.info('Local OCR started')
        try:
            import numpy as np
            image.seek(0)
            with Image.open(io.BytesIO(image.read())) as decoded:
                # PaddleOCR expects BGR numpy input, not RGB.
                decoded = decoded.convert('RGB')
                decoded.thumbnail((settings.OCR_MAX_SIDE, settings.OCR_MAX_SIDE))
                pixels = np.asarray(decoded)[:, :, ::-1].copy()
            with _inference_lock:
                if _ready_predictor is None:
                    raise OCRError('OCR was not initialized at worker startup.')
                results = list(_ready_predictor.predict(pixels))
            blocks = []
            for result in results:
                data = result.json if hasattr(result, 'json') else result
                if callable(data):
                    data = data()
                data = data.get('res', data)
                boxes = data.get('rec_polys', data.get('dt_polys', []))
                for index, (text, score) in enumerate(zip(data.get('rec_texts', []), data.get('rec_scores', []))):
                    if not isinstance(text, str) or not text.strip() or len(text) > 500:
                        continue
                    confidence = float(score)
                    if not 0 <= confidence <= 1:
                        continue
                    box = boxes[index] if index < len(boxes) else []
                    if hasattr(box, 'tolist'):
                        box = box.tolist()
                    blocks.append({'text': text.strip(), 'confidence': confidence, 'bbox': box})
                    if len(blocks) >= 100:
                        break
            logger.info('Local OCR completed blocks=%s elapsed=%.3fs', len(blocks),time.monotonic()-started)
            return {'text_blocks': blocks, 'full_text': '\n'.join(b['text'] for b in blocks)[:12000]}
        except Exception as exc:
            logger.warning('Local OCR failed kind=%s', type(exc).__name__)
            raise OCRError('Local OCR is unavailable. Check the provisioned OCR models, or enter the label manually.') from exc
