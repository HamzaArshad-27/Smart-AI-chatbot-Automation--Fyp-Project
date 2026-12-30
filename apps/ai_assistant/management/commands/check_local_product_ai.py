"""Readiness checks and optional local-only OCR/VLM smoke tests; no database writes."""
import io
import time
from importlib.metadata import PackageNotFoundError, version

import requests
from django.conf import settings
from django.core.files.base import ContentFile
from django.core.management.base import BaseCommand, CommandError
from PIL import Image, ImageDraw

from apps.ai_assistant.services.extraction_schema import VisionError
from apps.ai_assistant.services.local_runtime import check_local_model
from apps.ai_assistant.services.ocr_service import OCRService, OCRError
from apps.ai_assistant.services.llm_router import LLMRouter


def sample_image():
    image = Image.new('RGB', (640, 480), 'white')
    draw = ImageDraw.Draw(image)
    draw.rectangle((120, 100, 520, 380), fill='#d6b98c', outline='black', width=4)
    draw.text((180, 180), 'Brand: ACME', fill='black', font_size=32)
    draw.text((180, 240), 'Model: BOX-100', fill='black', font_size=28)
    out = io.BytesIO(); image.save(out, format='PNG')
    result = ContentFile(out.getvalue(), name='local-readiness.png')
    result.content_type = 'image/png'
    return result


class Command(BaseCommand):
    help = 'Check local AI setup. Optional smoke tests run with provisioned local models.'

    def add_arguments(self, parser):
        parser.add_argument('--prepare-ocr', action='store_true')
        parser.add_argument('--smoke-image', action='store_true')
        parser.add_argument('--smoke-text', action='store_true')

    def handle(self, *args, **options):
        failures = []
        for package in (('paddleocr', 'paddlepaddle') if settings.OCR_ENABLED else ()):
            try:
                self.stdout.write(f'{package}: {version(package)}')
            except PackageNotFoundError:
                failures.append(f'{package} is not installed')
        for model in dict.fromkeys([settings.VLM_MODEL, settings.SELLER_TEXT_MODEL, settings.BUYER_CHAT_MODEL,
                                    settings.BUYER_GENERAL_MODEL, settings.SELLER_DESCRIPTION_MODEL]):
            try:
                with requests.Session() as session:
                    session.trust_env = False
                    check_local_model(session, model, time.monotonic() + 10)
                self.stdout.write(f'Local model available: {model}')
            except (requests.RequestException, VisionError, ValueError):
                failures.append(f'Local model unavailable: {model}. Start Ollama and run ollama pull {model}.')
        try:
            if options['prepare_ocr']:
                if not settings.OCR_ENABLED:
                    raise OCRError('Enable OCR and provision both local model directories before running the OCR smoke test.')
                result = OCRService().extract_text(sample_image())
                self.stdout.write(f'Local OCR smoke test: {len(result["text_blocks"])} text blocks')
            if options['smoke_image']:
                result = LLMRouter().analyze_image(sample_image(), [])
                self.stdout.write(f'Local image smoke test: {result["identification"]}; schema validated')
                self.stdout.write(f'OCR text blocks: {len(result["ocr_result"].get("text_blocks", []))}')
                if result.get('analysis_warnings'):
                    failures.extend(result['analysis_warnings'])
            if options['smoke_text']:
                result = LLMRouter().generate_product_seo({'name': 'ACME box', 'description': 'A brown cardboard box.'})
                from apps.ai_assistant.services.product_seo import validate_generated_seo
                validate_generated_seo(result)
                self.stdout.write('Local text smoke test: SEO schema validated')
        except (VisionError, OCRError) as exc:
            failures.append(str(exc))
        except Exception as exc:
            failures.append(f'Local smoke test failed: {type(exc).__name__}')
        if failures:
            raise CommandError('\n'.join(failures))
        self.stdout.write(self.style.SUCCESS('Local product AI checks passed. No products were created.'))
