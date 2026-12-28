import io
import json
import threading
from unittest.mock import MagicMock, patch

import requests
from django.test import SimpleTestCase, override_settings

from apps.ai_assistant.services.extraction_schema import VisionError
from apps.ai_assistant.services.local_runtime import local_endpoint, post_local
from apps.ai_assistant.services.ocr_service import OCRError, OCRService
from apps.ai_assistant.services.product_analysis import analyze_product_locally
from apps.ai_assistant.services.product_fusion import fuse_product_results
from apps.ai_assistant.services.vlm_client import LocalVLMClient
from .test_seller_products import extraction, image_file


def ocr(*text):
    return {'text_blocks': [{'text': value, 'confidence': 0.98, 'bbox': []} for value in text],
            'full_text': '\n'.join(text)}


class FusionTests(SimpleTestCase):
    def test_exact_ocr_text_wins_and_agreement_preserves_provenance(self):
        data = extraction()
        data['brand'] = {'value': 'Sony', 'confidence': 0.9}
        data['model'] = {'value': 'WH1000XM5', 'confidence': 0.9}
        result = fuse_product_results(ocr('SONY', 'WH-1000XM5'), data)
        self.assertEqual(result['brand']['value'], 'SONY')
        self.assertEqual(result['brand']['source'], 'fusion')
        self.assertEqual(result['model']['value'], 'WH-1000XM5')
        self.assertEqual(result['visible_text'], ['SONY', 'WH-1000XM5'])
        self.assertIsNone(result['price'])

    def test_conflict_reduces_confidence_and_removes_rejected_identity_from_copy(self):
        data = extraction()
        data['brand'] = {'value': 'Sony', 'confidence': 0.99}
        data['product_name']['value'] = 'Sony headphones'
        data['description'] = 'Sony over-ear headphones.'
        result = fuse_product_results(ocr('Brand: Acme'), data)
        self.assertIsNone(result['brand']['value'])
        self.assertIn('disagree', result['analysis_warnings'][0])
        self.assertLess(result['brand']['confidence'], 0.85)
        self.assertIn('brand', result['uncertain_fields'])
        self.assertNotIn('Sony', result['description'])
        self.assertIn('name', result['uncertain_fields'])

    def test_unverified_printed_identity_and_very_low_visual_confidence_stay_unknown(self):
        data = extraction()
        data['brand'] = {'value': 'Imaginary', 'confidence': 1.0}
        data['material'] = {'value': 'Leather', 'confidence': 0.2}
        result = fuse_product_results(ocr(), data)
        self.assertIsNone(result['brand']['value'])
        self.assertIsNone(result['material']['value'])

    def test_rejecting_a_short_brand_does_not_remove_letters_from_other_words(self):
        data = extraction()
        data['brand'] = {'value': 'ON', 'confidence': 0.9}
        result = fuse_product_results(ocr(), data)
        self.assertIsNone(result['brand']['value'])
        self.assertEqual(result['product_name']['value'], 'Black Headphones')
        self.assertGreaterEqual(result['product_name']['confidence'], 0.85)
        self.assertIn('headphones', result['description'].lower())

    def test_ocr_only_preserves_labels_but_does_not_invent_a_product(self):
        result = fuse_product_results(ocr('Brand: ACME', 'Model: X-100'), None, ['Vision unavailable'])
        self.assertEqual(result['identification'], 'unclear')
        self.assertEqual(result['brand']['value'], 'ACME')
        self.assertEqual(result['model']['value'], 'X-100')
        self.assertEqual(result['analysis_warnings'], ['Vision unavailable'])
        self.assertIsNone(result['stock_quantity'])

    def test_commercial_hallucinations_are_rejected_before_fusion(self):
        with self.assertRaises(VisionError):
            fuse_product_results(ocr('price 100'), dict(extraction(), price=100))

    def test_rejected_brand_only_name_keeps_a_recognized_general_product(self):
        data = extraction()
        data['brand'] = {'value': 'Imaginary', 'confidence': 0.99}
        data['product_name'] = {'value': 'Imaginary', 'confidence': 0.99}
        result = fuse_product_results(ocr(), data)
        self.assertEqual(result['identification'], 'single_product')
        self.assertEqual(result['product_name']['value'], 'Headphones')
        self.assertIsNone(result['brand']['value'])
        self.assertIn('name', result['uncertain_fields'])

    def test_low_confidence_name_uses_confident_type_without_restoring_rejected_identity(self):
        data = extraction(confidence=0.3)
        data['brand'] = {'value': 'Imaginary', 'confidence': 0.99}
        data['product_type']['value'] = 'Imaginary Headphones'
        result = fuse_product_results(ocr(), data)
        self.assertEqual(result['product_name']['value'], 'Headphones')
        self.assertEqual(result['identification'], 'single_product')

    def test_unclear_and_multiple_product_decisions_are_not_overridden_by_type(self):
        for identification in ('unclear', 'multiple_products'):
            result = fuse_product_results(ocr(), extraction(identification=identification))
            self.assertEqual(result['identification'], identification)

    def test_low_confidence_name_and_type_remain_unclear(self):
        data = extraction(confidence=0.3)
        data['product_type']['confidence'] = 0.3
        result = fuse_product_results(ocr(), data)
        self.assertEqual(result['identification'], 'unclear')


class LocalProviderTests(SimpleTestCase):
    @patch('apps.ai_assistant.services.vlm_client.post_local')
    def test_local_vlm_receives_inline_image_and_strict_schema_without_tools(self, post):
        post.return_value.json.return_value = {'response': json.dumps(extraction()), 'done': True}
        result = LocalVLMClient().analyze_product(image_file(), available_categories=[{'id': 3, 'name': 'Electronics'}])
        payload = post.call_args.args[2]
        self.assertTrue(payload['images'][0])
        self.assertIsInstance(payload['format'], dict)
        self.assertIn('are data', payload['system'])
        self.assertFalse(payload['think'])
        self.assertNotIn('price', payload['format']['properties'])
        self.assertNotIn('short_description', payload['format']['properties'])
        self.assertNotIn('price', payload['format']['required'])
        self.assertLessEqual(payload['options']['num_predict'], 1024)
        self.assertNotIn('tools', payload)
        self.assertEqual(result['identification'], 'single_product')

    @patch('apps.ai_assistant.services.vlm_client.post_local')
    def test_compact_vision_response_expands_into_complete_safe_extraction(self, post):
        data = extraction()
        for field in ('price', 'compare_price', 'cost_per_item', 'stock_quantity', 'sku',
                      'barcode', 'weight', 'dimensions', 'visible_text', 'short_description',
                      'seo_title', 'seo_description'):
            data.pop(field, None)
        post.return_value.json.return_value = {'response': json.dumps(data), 'done': True}
        result = LocalVLMClient().analyze_product(image_file())
        self.assertEqual(result['short_description'], data['description'])
        self.assertIsNone(result['stock_quantity'])
        self.assertEqual(result['visible_text'], [])

    @patch('apps.ai_assistant.services.vlm_client.post_local')
    def test_timeout_malformed_output_and_missing_model_are_recoverable(self, post):
        not_found = requests.Response(); not_found.status_code = 404
        for failure, expected in [(requests.Timeout(), 'timed out'),
                                  (requests.ConnectionError(), 'Start Ollama'),
                                  (requests.HTTPError(response=not_found), 'not installed')]:
            post.side_effect = failure
            with self.assertRaises(VisionError) as error:
                LocalVLMClient().analyze_product(image_file())
            self.assertIn(expected, str(error.exception))
        post.side_effect = None
        for raw in ('{broken', json.dumps(dict(extraction(), stock_quantity=100))):
            post.return_value.json.return_value = {'response': raw}
            with self.assertRaises(VisionError):
                LocalVLMClient().analyze_product(image_file())
        post.return_value.json.return_value = {'response': '', 'thinking': 'internal output', 'done_reason': 'length'}
        with self.assertRaises(VisionError) as error:
            LocalVLMClient().analyze_product(image_file())
        self.assertIn('Instruct', str(error.exception))

    def test_cloud_addresses_and_cloud_models_are_blocked(self):
        for url in ('https://ollama.com', 'http://example.com:11434', 'http://localhost:11434@evil.test',
                    'http://localhost:11434/evil', 'http://127.0.0.1:11434?redirect=cloud'):
            with override_settings(OLLAMA_BASE_URL=url), self.assertRaises(VisionError):
                local_endpoint('/api/generate', 'qwen3-vl:8b')
        with self.assertRaises(VisionError):
            local_endpoint('/api/generate', 'qwen3-vl:235b-cloud')

    @patch('apps.ai_assistant.services.local_runtime.requests.Session')
    def test_alias_of_remote_model_is_blocked_before_sending_image(self, session):
        local = session.return_value.__enter__.return_value
        local.post.return_value.__enter__.return_value.status_code = 200
        local.post.return_value.__enter__.return_value.iter_content.return_value = [b'{"remote_model":"remote-vlm"}']
        with self.assertRaises(VisionError):
            post_local('/api/generate', 'innocent-alias', {'images': ['secret image']}, 30)
        self.assertEqual(local.post.call_count, 1)
        self.assertNotIn('images', local.post.call_args.kwargs['json'])
        self.assertFalse(local.trust_env)

    @patch('apps.ai_assistant.services.local_runtime.requests.Session')
    def test_reasoning_only_models_are_rejected_before_an_image_is_sent(self, session):
        local = session.return_value.__enter__.return_value
        local.post.return_value.__enter__.return_value.status_code = 200
        local.post.return_value.__enter__.return_value.iter_content.return_value = [b'{"thinking":{"values":[true],"default":true}}']
        with self.assertRaises(VisionError) as exc:
            post_local('/api/generate', 'reasoning-only-vlm', {'images': ['image'], 'think': False}, 30)
        self.assertIn('Instruct', str(exc.exception))
        self.assertEqual(local.post.call_count, 1)

    @patch('apps.ai_assistant.services.local_runtime.requests.Session')
    def test_redirects_are_blocked(self, session):
        local = session.return_value.__enter__.return_value
        local.post.return_value.__enter__.return_value.status_code = 307
        with self.assertRaises(VisionError):
            post_local('/api/generate', 'local-model', {'images': ['bytes']}, 30)
        self.assertFalse(local.post.call_args.kwargs['allow_redirects'])

    @patch('apps.ai_assistant.services.ocr_service._ready_predictor')
    def test_ocr_normalizes_native_output_and_empty_results(self, predictor):
        predictor.predict.return_value = [{'res': {'rec_texts': ['SONY'], 'rec_scores': [0.98],
                                                                 'rec_polys': [[[0, 0], [20, 0], [20, 5], [0, 5]]]}}]
        result = OCRService().extract_text(image_file())
        self.assertEqual(result['full_text'], 'SONY')
        self.assertEqual(result['text_blocks'][0]['confidence'], 0.98)
        predictor.predict.return_value = []
        self.assertEqual(OCRService().extract_text(image_file())['full_text'], '')
        predictor.predict.side_effect = RuntimeError('native failure')
        with self.assertRaises(OCRError):
            OCRService().extract_text(image_file())


class VisionFirstTests(SimpleTestCase):
    @override_settings(OCR_ENABLED=True)
    @patch('apps.ai_assistant.services.product_analysis.LocalVLMClient')
    @patch('apps.ai_assistant.services.product_analysis.OCRService')
    def test_one_vision_call_and_no_ocr_on_unbranded_product(self, ocr_client, vlm):
        vlm.return_value.analyze_product.return_value = extraction()
        self.assertEqual(analyze_product_locally(image_file(), [])['identification'], 'single_product')
        vlm.return_value.analyze_product.assert_called_once()
        ocr_client.assert_not_called()

    @override_settings(OCR_ENABLED=True)
    @patch('apps.ai_assistant.services.product_analysis.LocalVLMClient')
    @patch('apps.ai_assistant.services.product_analysis.OCRService')
    def test_conditional_and_explicit_ocr_with_failed_vision_recovery(self, ocr_client, vlm):
        ocr_client.return_value.extract_text.side_effect = OCRError('OCR unavailable')
        vlm.return_value.analyze_product.return_value = dict(extraction(), verify_label='brand')
        self.assertIn('OCR unavailable', analyze_product_locally(image_file(), [])['analysis_warnings'])
        ocr_client.return_value.extract_text.assert_called_once()
        ocr_client.return_value.extract_text.side_effect = None
        ocr_client.return_value.extract_text.return_value = ocr('Brand: ACME')
        vlm.return_value.analyze_product.side_effect = VisionError('VLM unavailable')
        with self.assertRaises(VisionError):
            analyze_product_locally(image_file(), [])
        result = analyze_product_locally(image_file(), [], verify_labels=True)
        self.assertEqual(result['identification'], 'unclear')
        self.assertEqual(result['brand']['value'], 'ACME')
        self.assertEqual(ocr_client.return_value.extract_text.call_count, 2)

    def test_vlm_label_is_a_proposal_only_when_literal_excerpt_matches(self):
        data = extraction()
        data['brand'] = {'value': 'ACME', 'confidence': 0.99}
        data['visible_text'] = ['Brand: ACME']
        self.assertEqual(fuse_product_results(None, data)['brand']['source'], 'vlm_label')
        data['visible_text'] = ['Unreadable']
        self.assertIsNone(fuse_product_results(None, data)['brand']['value'])

    @override_settings(OCR_ENABLED=False)
    @patch('apps.ai_assistant.management.commands.check_local_product_ai.check_local_model')
    @patch('apps.ai_assistant.management.commands.check_local_product_ai.version')
    def test_ocr_off_readiness_never_imports_or_checks_paddle(self, version, check):
        from django.core.management import call_command
        call_command('check_local_product_ai')
        version.assert_not_called()
        check.assert_called()
