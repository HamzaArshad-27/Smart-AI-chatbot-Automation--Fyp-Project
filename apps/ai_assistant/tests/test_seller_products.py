import io
import json
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock, patch

from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import Client, SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from apps.accounts.models import User
from apps.ai_assistant.models import SellerProductDraft
from apps.ai_assistant.services.draft_images import validate_product_image
from apps.ai_assistant.services.extraction_schema import VisionError, validate_extraction
from apps.ai_assistant.services.llm_router import LLMRouter
from apps.companies.models import Seller
from apps.products.models import Category, Product, ProductImage
from apps.products.services.product_service import create_product_for_seller


def image_file(name='headphones.png', fmt='PNG', mime='image/png'):
    out = io.BytesIO()
    Image.new('RGB', (32, 32), 'black').save(out, format=fmt)
    return SimpleUploadedFile(name, out.getvalue(), content_type=mime)


def extraction(category_id=None, confidence=0.95, identification='single_product'):
    item = {'value': None, 'confidence': 0.0}
    return {'identification': identification, 'product_name': {'value': 'Black Headphones', 'confidence': confidence},
            'product_type': {'value': 'Headphones', 'confidence': 0.95}, 'brand': dict(item), 'model': dict(item),
            'color': {'value': 'Black', 'confidence': 0.95},
            'category': {'suggested_name': 'Electronics', 'existing_category_id': category_id, 'confidence': confidence},
            'visible_features': ['Padded earcups'], 'visible_text': [],
            'short_description': 'Black headphones with padded earcups.',
            'description': 'Black over-ear headphones with padded earcups and an adjustable headband.',
            'seo_title': 'Black Over-Ear Headphones',
            'seo_description': 'Explore black over-ear headphones with padded earcups and an adjustable headband.',
            'price': None, 'compare_price': None, 'cost_per_item': None, 'stock_quantity': None,
            'sku': None, 'barcode': None, 'weight': None, 'dimensions': None,
            'uncertain_fields': ['price', 'stock_quantity', 'brand', 'model']}


class ExtractionTests(SimpleTestCase):
    def test_schema_accepts_visual_extraction(self):
        self.assertEqual(validate_extraction(extraction())['product_name']['value'], 'Black Headphones')

    def test_schema_rejects_hallucinated_commercial_data(self):
        for field in ('price', 'stock_quantity', 'weight', 'sku'):
            result = extraction(); result[field] = 99
            with self.subTest(field=field), self.assertRaises(VisionError):
                validate_extraction(result)

    def test_schema_rejects_unknown_keys_types_confidence_and_empty_content(self):
        for result in [dict(extraction(), evil=True), dict(extraction(), visible_features='not list'),
                       dict(extraction(), description='')]:
            with self.assertRaises(VisionError): validate_extraction(result)
        result = extraction(); result['color']['confidence'] = 2.0
        with self.assertRaises(VisionError): validate_extraction(result)

    def test_safe_image_reencodes_supported_formats(self):
        for name, fmt, mime in [('a.jpg', 'JPEG', 'image/jpeg'), ('a.png', 'PNG', 'image/png'), ('a.webp', 'WEBP', 'image/webp')]:
            with self.subTest(fmt=fmt):
                result = validate_product_image(image_file(name, fmt, mime))
                self.assertEqual(result.content_type, mime)
                self.assertNotEqual(result.name, name)

    def test_draft_storage_cannot_be_configured_under_public_media(self):
        from apps.ai_assistant.services.draft_images import draft_storage
        from django.core.exceptions import ImproperlyConfigured
        with override_settings(AI_PRODUCT_DRAFT_ROOT=settings.MEDIA_ROOT / 'drafts'):
            with self.assertRaises(ImproperlyConfigured): draft_storage()

    def test_invalid_image_and_mime_rejected(self):
        cases = [SimpleUploadedFile('a.png', b'not image', content_type='image/png'),
                 image_file('a.gif'), image_file(mime='text/html'), image_file('a.jpg')]
        for file in cases:
            with self.assertRaises(ValidationError): validate_product_image(file)

    def test_jpeg_filename_and_mime_variants_are_canonicalized(self):
        for name, mime in [('photo.JPG', 'image/jpeg'), ('photo.jfif', 'image/jpeg'),
                           ('photo.jpe', 'image/pjpeg'), ('photo.jpg', 'image/jpg'),
                           ('photo.jpg', 'application/octet-stream'), ('blob', 'image/jpeg')]:
            with self.subTest(name=name, mime=mime):
                result = validate_product_image(image_file(name, 'JPEG', mime))
                self.assertTrue(result.name.endswith('.jpg'))
                self.assertEqual(result.content_type, 'image/jpeg')

    def test_extensionless_fake_image_is_still_rejected(self):
        file = SimpleUploadedFile('blob', b'not a JPEG', content_type='image/jpeg')
        with self.assertRaises(ValidationError): validate_product_image(file)

    @override_settings(AI_PRODUCT_MAX_IMAGE_MB=0)
    def test_oversized_image_rejected(self):
        with self.assertRaises(ValidationError): validate_product_image(image_file())

    @override_settings(AI_PRODUCT_MAX_IMAGE_PIXELS=100)
    def test_large_dimensions_rejected(self):
        with self.assertRaises(ValidationError): validate_product_image(image_file())

    @override_settings(SELLER_TEXT_MODEL='qwen3:4b', OLLAMA_FALLBACK_MODEL='qwen2.5:3b')
    @patch('apps.ai_assistant.services.llm_router.post_local')
    def test_ollama_lightweight_fallback(self, post):
        import requests
        missing = requests.Response(); missing.status_code = 404
        ok = MagicMock(status_code=200); ok.json.return_value = {'response': '{"text":"Short text"}'}
        post.side_effect = [requests.HTTPError(response=missing), ok]
        self.assertEqual(LLMRouter().rewrite_description('Long text', 'shorter'), 'Short text')
        self.assertEqual(post.call_args.args[2]['model'], settings.OLLAMA_FALLBACK_MODEL)


class SellerWorkflowTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user('company@example.test', 'pass', role='company', email_verified=True)
        cls.company = cls.owner.company_profile
        cls.user = User.objects.create_user('seller@example.test', 'pass', role='seller', email_verified=True)
        cls.seller = Seller.objects.create(user=cls.user, company=cls.company, employee_id='S1', department='Sales',
                                           position='Seller', hire_date=date.today())
        cls.other_user = User.objects.create_user('other@example.test', 'pass', role='seller', email_verified=True)
        Seller.objects.create(user=cls.other_user, company=cls.company, employee_id='S2', department='Sales',
                              position='Seller', hire_date=date.today())
        cls.category = Category.objects.create(name='Electronics')
        cls.accessories = Category.objects.create(name='Accessories')

    def setUp(self):
        cache.clear()
        self.client.force_login(self.user)
        self.router = patch('apps.ai_assistant.seller_product_graph.LLMRouter')
        self.mock_router = self.router.start().return_value
        self.addCleanup(self.router.stop)
        self.mock_router.analyze_image.return_value = extraction(self.category.pk)
        self.mock_router.classify_text_intent.return_value = {}
        self.mock_router.generate_chat_response.return_value = None
        self.mock_router.rewrite_description.return_value = None
        self.draft = self.client.post(reverse('ai_assistant:seller_start')).json()['draft']

    def turn(self, message=None, action='chat', **extra):
        body = {'draft_id': self.draft['id'], 'revision': self.draft['revision'], **extra}
        if message is not None: body['message'] = message
        response = self.client.post(reverse(f'ai_assistant:seller_{action}'), json.dumps(body), content_type='application/json')
        if response.status_code == 200: self.draft = response.json()['draft']
        return response

    def upload(self, file=None):
        response = self.client.post(reverse('ai_assistant:seller_upload'),
                                   {'draft_id': self.draft['id'], 'revision': self.draft['revision'], 'image': file or image_file()})
        if response.status_code == 200: self.draft = response.json()['draft']
        return response

    def ready(self):
        self.assertEqual(self.upload().status_code, 200)
        self.assertEqual(self.turn('use these details').status_code, 200)
        self.assertEqual(self.turn('79.99').status_code, 200)
        self.assertEqual(self.turn('25').status_code, 200)
        self.assertTrue(self.draft['ready_for_confirmation'])

    def test_seller_can_open_page_and_navigation(self):
        response = self.client.get(reverse('ai_assistant:seller_assistant'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Add Product with AI')
        self.assertContains(response, 'sellerComposer')

    def test_non_seller_roles_rejected_on_every_endpoint(self):
        for role in ('customer', 'retailer', 'company', 'admin'):
            user = User.objects.create_user(f'{role}-blocked@example.test', 'pass', role=role)
            self.client.force_login(user)
            for action in ('start', 'upload', 'chat', 'confirm', 'cancel'):
                self.assertEqual(self.client.post(reverse(f'ai_assistant:seller_{action}')).status_code, 403)
            self.assertEqual(self.client.get(reverse('ai_assistant:seller_assistant')).status_code, 403)
            self.assertEqual(self.client.get(reverse('ai_assistant:seller_draft')).status_code, 403)

    def test_unauthenticated_requests_require_login(self):
        self.client.logout()
        self.assertEqual(self.client.get(reverse('ai_assistant:seller_assistant')).status_code, 302)

    def test_no_profile_or_inactive_seller_rejected(self):
        self.seller.is_active = False; self.seller.save()
        self.assertEqual(self.client.post(reverse('ai_assistant:seller_start')).status_code, 403)

    def test_only_post_mutates_and_csrf_is_required(self):
        self.assertEqual(self.client.get(reverse('ai_assistant:seller_start')).status_code, 405)
        secure = Client(enforce_csrf_checks=True); secure.force_login(self.user)
        self.assertEqual(secure.post(reverse('ai_assistant:seller_start')).status_code, 403)

    def test_upload_is_private_and_does_not_create_product(self):
        self.assertEqual(self.upload().status_code, 200)
        self.assertEqual(Product.objects.count(), 0)
        row = SellerProductDraft.objects.get(pk=self.draft['id'])
        self.assertTrue(Path(row.uploaded_image.path).resolve().is_relative_to(Path(settings.AI_PRODUCT_DRAFT_ROOT).resolve()))
        self.assertNotIn('price', self.draft['data'])
        self.assertEqual(self.draft['missing_fields'], ['name', 'category', 'description', 'price', 'stock_quantity'])
        self.assertNotIn('name', row.confirmed_data)
        self.assertEqual(self.draft['proposals']['name'], 'Black Headphones')

    def test_stock_prompt_after_price_and_persistent_resume(self):
        self.upload(); self.turn('use these details'); self.turn('79.99')
        self.assertIn('units', self.draft['response'])
        response = self.client.get(reverse('ai_assistant:seller_draft'))
        self.assertEqual(response.json()['draft']['data']['price'], '79.99')
        self.assertEqual(response.json()['draft']['id'], self.draft['id'])

    def test_confirmation_creates_once_with_ownership_image_sku_and_slug(self):
        self.ready()
        self.assertEqual(Product.objects.count(), 0)
        response = self.turn(action='confirm')
        self.assertEqual(response.status_code, 200, response.content)
        product = Product.objects.get()
        self.assertEqual(product.seller, self.seller); self.assertEqual(product.company, self.company)
        self.assertEqual(product.price, Decimal('79.99')); self.assertEqual(product.stock_quantity, 25)
        self.assertTrue(product.sku.startswith('SKU-')); self.assertTrue(product.slug)
        self.assertEqual(product.seo_title, 'Black Over-Ear Headphones')
        self.assertTrue(product.images.get().is_main)
        self.assertEqual(self.draft['status'], 'created')
        self.assertEqual(self.turn(action='confirm').status_code, 200)
        self.assertEqual(Product.objects.count(), 1)
        with self.captureOnCommitCallbacks(execute=True): pass

    def test_natural_language_explicit_confirmation(self):
        self.ready(); self.assertEqual(self.turn('Yes, create it').status_code, 200)
        self.assertEqual(Product.objects.count(), 1)

    def test_incomplete_draft_cannot_confirm(self):
        self.upload()
        self.assertEqual(self.turn(action='confirm').status_code, 400)
        self.assertFalse(Product.objects.exists())

    def test_nonexplicit_text_cannot_create_product(self):
        self.ready(); self.turn('looks good')
        self.assertFalse(Product.objects.exists())

    def test_seller_can_edit_title_category_price_and_stock(self):
        self.ready()
        for message in ['Change the name to Sony Wireless Headphones', 'change category to Accessories',
                        'make the price 89', 'stock is 20', 'set it as active']:
            self.assertEqual(self.turn(message).status_code, 200)
        self.assertEqual(self.draft['data']['name'], 'Sony Wireless Headphones')
        self.assertEqual(self.draft['data']['category'], self.accessories.pk)
        self.assertEqual(self.draft['data']['price'], '89'); self.assertEqual(self.draft['data']['stock_quantity'], 20)

    def test_negative_and_nonfinite_amounts_do_not_update_draft(self):
        self.ready()
        for message in ['price: -1', 'price: NaN', 'stock: -2', 'stock: 2.5', 'compare price: 0']:
            self.turn(message)
            self.assertEqual(self.draft['data']['price'], '79.99')
            self.assertEqual(self.draft['data']['stock_quantity'], 25)

    def test_low_confidence_category_requires_confirmation(self):
        result = extraction(self.category.pk); result['category']['confidence'] = 0.5
        self.mock_router.analyze_image.return_value = result
        self.upload()
        self.turn('name: Black Headphones')
        self.assertEqual(self.draft['step'], 'awaiting_category_confirmation')
        self.assertNotIn('category', self.draft['data'])
        self.turn('yes'); self.assertEqual(self.draft['data']['category'], self.category.pk)

    def test_unknown_category_lists_choices_without_creating_category(self):
        result = extraction(); result['category']['suggested_name'] = 'Imaginary'; result['category']['existing_category_id'] = 99999
        self.mock_router.analyze_image.return_value = result
        self.upload()
        self.turn('name: Black Headphones')
        self.assertEqual(self.draft['step'], 'awaiting_category_confirmation')
        self.assertEqual(len(self.draft['categories']), 2)
        self.assertEqual(Category.objects.count(), 2)

    def test_unclear_or_multiple_image_requests_clarification(self):
        for identification in ('unclear', 'multiple_products'):
            self.mock_router.analyze_image.return_value = extraction(identification=identification)
            self.upload()
            self.assertNotIn('name', self.draft['data']); self.assertFalse(Product.objects.exists())
            self.assertIn('product name', self.draft['response'])

    def test_low_confidence_title_requires_seller_name(self):
        self.mock_router.analyze_image.return_value = extraction(self.category.pk, confidence=0.4)
        self.upload(); self.assertNotIn('name', self.draft['data'])
        self.turn('My headphones'); self.assertEqual(self.draft['data']['name'], 'My headphones')

    def test_cancel_closes_draft_without_product(self):
        self.upload(); self.turn(action='cancel')
        self.assertEqual(self.draft['status'], 'cancelled'); self.assertFalse(Product.objects.exists())
        self.assertEqual(self.turn(action='confirm').status_code, 409)

    def test_other_seller_cannot_read_upload_edit_confirm_cancel_or_view_image(self):
        self.upload(); self.client.force_login(self.other_user)
        self.assertEqual(self.client.get(reverse('ai_assistant:seller_draft'), {'draft_id': self.draft['id']}).status_code, 404)
        self.assertEqual(self.client.get(reverse('ai_assistant:seller_image', args=[self.draft['id']])).status_code, 404)
        for action in ('chat', 'confirm', 'cancel'):
            self.assertEqual(self.turn('price: 2', action=action).status_code, 404)
        self.assertEqual(self.upload().status_code, 404)

    def test_provider_failure_preserves_private_image_and_manual_recovery(self):
        self.mock_router.analyze_image.side_effect = VisionError('Unable to analyze')
        self.upload(); self.assertEqual(self.draft['status'], 'failed')
        self.assertFalse(Product.objects.exists())
        for message in ['name: Manual headphones', 'category: Electronics', 'description: Seller description', 'price: 20', 'stock: 2']:
            self.turn(message)
        self.assertTrue(self.draft['ready_for_confirmation'])
        self.assertEqual(self.turn(action='confirm').status_code, 200)

    def test_malformed_provider_output_never_creates_product(self):
        self.mock_router.analyze_image.return_value = {'price': 123}
        self.upload(); self.assertEqual(self.draft['status'], 'failed'); self.assertFalse(Product.objects.exists())

    @patch('apps.products.services.product_service.ProductImage.save', side_effect=OSError('disk problem'))
    def test_creation_failure_rolls_back_product_and_keeps_recoverable_draft(self, fail):
        self.ready(); response = self.turn(action='confirm')
        self.assertEqual(response.status_code, 503); self.assertFalse(Product.objects.exists())
        row = SellerProductDraft.objects.get(pk=self.draft['id'])
        self.assertEqual(row.status, 'ready_for_confirmation'); self.assertTrue(row.uploaded_image.storage.exists(row.uploaded_image.name))

    def test_duplicate_slug_and_explicit_sku(self):
        first = create_product_for_seller(seller=self.seller, product_data={'name': 'Black Headphones', 'category': self.category.pk,
            'description': 'Description', 'price': '10', 'stock_quantity': 1})
        self.ready(); self.turn('sku: USER-SKU'); self.turn(action='confirm')
        second = Product.objects.exclude(pk=first.pk).get()
        self.assertNotEqual(first.slug, second.slug); self.assertEqual(second.sku, 'USER-SKU')

    def test_company_currency_converted_once(self):
        self.company.currency = 'PKR'; self.company.save()
        self.draft = self.client.post(reverse('ai_assistant:seller_start')).json()['draft']
        self.upload(); self.turn('use these details'); self.turn('278'); self.turn('5'); self.turn(action='confirm')
        self.assertEqual(Product.objects.get().price, Decimal('1.00'))

    def test_chat_does_not_silently_reinterpret_foreign_currency(self):
        self.company.currency = 'PKR'; self.company.save()
        self.draft = self.client.post(reverse('ai_assistant:seller_start')).json()['draft']
        self.upload(); self.turn('use these details'); self.turn('USD 89.99')
        self.assertNotIn('price', self.draft['data'])
        self.assertIn('Enter prices in PKR', self.draft['response'])
        self.turn('PKR 278'); self.turn('2'); self.turn(action='save')
        self.assertEqual(Product.objects.get().price, Decimal('1.00'))

    def test_stale_revision_and_busy_draft_rejected(self):
        self.upload()
        self.assertEqual(self.turn('price: 5', revision=0).status_code, 409)
        row = SellerProductDraft.objects.get(pk=self.draft['id']); row.operation_token = 'busy'
        row.operation_expires_at = timezone.now() + timedelta(minutes=1); row.save()
        self.assertEqual(self.turn('price: 5').status_code, 409)

    def test_expired_draft_rejected(self):
        SellerProductDraft.objects.filter(pk=self.draft['id']).update(expires_at=timezone.now() - timedelta(seconds=1))
        self.assertEqual(self.turn('price: 5').status_code, 409)

    def test_reanalysis_preserves_manual_data_and_requires_replacement_review(self):
        self.ready(); self.upload()
        # Updated policy: manual edits survive reanalysis, but do not authorize publish.
        self.assertEqual(self.draft['data']['price'], '79.99')
        self.assertFalse(self.draft['ready_for_confirmation'])
        self.assertEqual(self.turn('use these details').status_code,200)

    @patch('apps.ai_assistant.services.llm_router.LLMRouter.select_listing_sentences')
    def test_explicit_description_preview_does_not_change_the_draft(self, model):
        from apps.ai_assistant.services.product_description_writer import ListingSentenceOrder
        self.ready()
        self.turn('description: Seller reviewed design with padded earcups.')
        before = dict(self.draft['data'])
        model.return_value = ListingSentenceOrder(sentence_ids=list(range(1, 8)))
        notes = '\n'.join(('A padded cushion runs around the opening of each earcup on the inside of the headphones', 'An adjustable slider sits on each side of the headband above the hinge that holds the earcup',
                           'The cable can be detached from the left earcup where it plugs into a round port', 'The earcups fold inward toward the underside of the headband when the headphones are ready for storage',
                           'Two round buttons sit beside the cable port along the bottom edge of the left earcup', 'A soft lining covers the underside of the wide headband where it rests against the head'))
        response = self.turn(operation='compose', notes=notes)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['description'].count('.'), 7)
        self.assertEqual(self.draft['data'], before)
        self.mock_router.analyze_image.assert_called_once()
        self.assertFalse(Product.objects.exists())

    def test_new_image_does_not_overwrite_explicit_description_edit(self):
        self.ready();self.turn('description: Manually reviewed copy.')
        self.upload()
        self.assertEqual(self.draft['data']['description'],'Manually reviewed copy.')
        self.assertFalse(self.draft['ready_for_confirmation'])

    def test_payload_types_and_message_limit(self):
        for body in ['[]', '{broken', json.dumps({'message': 9}), json.dumps({'message': 'a' * 2001})]:
            self.assertEqual(self.client.post(reverse('ai_assistant:seller_chat'), body, content_type='application/json').status_code, 400)

    def test_normal_product_form_uses_same_service_currency_and_images(self):
        self.company.currency = 'PKR'; self.company.save()
        response = self.client.post(reverse('products:create'), {'name': 'Normal product', 'category': self.category.pk,
            'description': 'Description', 'price': '278', 'stock_quantity': '3', 'cost_per_item': '0',
            'low_stock_threshold': '5', 'is_active': 'on', 'images': image_file()})
        self.assertEqual(response.status_code, 302, response.content[:300])
        product = Product.objects.get(); self.assertEqual(product.price, Decimal('1.00'))
        self.assertEqual(product.seller, self.seller); self.assertTrue(product.images.get().is_main)

    def test_model_proposed_commercial_values_without_seller_evidence_ignored(self):
        self.upload()
        self.mock_router.classify_text_intent.return_value = {'intent': 'UPDATE_FIELD', 'updates': {'price': '999', 'stock_quantity': 25}}
        self.turn('help me understand price and stock')
        self.assertNotIn('price', self.draft['data']); self.assertNotIn('stock_quantity', self.draft['data'])

    def test_llm_cannot_authorize_creation(self):
        self.ready()
        self.mock_router.classify_text_intent.return_value = {'intent': 'CREATE_PRODUCT', 'updates': {}}
        self.turn('please do something helpful')
        self.assertFalse(Product.objects.exists())

    def test_llm_cannot_turn_a_question_into_a_field_change(self):
        self.ready()
        self.mock_router.classify_text_intent.return_value = {'intent': 'UPDATE_FIELD', 'updates': {'name': 'Invented name'}}
        self.turn('what is a good name?')
        self.assertEqual(self.draft['data']['name'], 'Black Headphones')

    def test_text_cancel_deletes_private_image_after_commit(self):
        self.upload()
        row = SellerProductDraft.objects.get(pk=self.draft['id']); name, storage = row.uploaded_image.name, row.uploaded_image.storage
        with self.captureOnCommitCallbacks(execute=True):
            self.turn('cancel draft')
        self.assertEqual(self.draft['status'], 'cancelled'); self.assertFalse(storage.exists(name))

    def test_start_over_closes_old_draft_and_starts_new(self):
        previous = self.draft['id']; self.upload(); self.turn('start over')
        self.assertNotEqual(previous, self.draft['id'])
        self.assertEqual(self.draft['step'], 'awaiting_image')
        self.assertEqual(SellerProductDraft.objects.get(pk=previous).status, 'cancelled')

    def test_confirm_moves_image_and_removes_private_copy_after_commit(self):
        self.ready()
        row = SellerProductDraft.objects.get(pk=self.draft['id']); storage, name = row.uploaded_image.storage, row.uploaded_image.name
        with self.captureOnCommitCallbacks(execute=True):
            self.turn(action='confirm')
        self.assertFalse(storage.exists(name))
        image = ProductImage.objects.get(); self.assertTrue(image.image.storage.exists(image.image.name))

    def test_draft_save_failure_also_removes_copied_public_file(self):
        self.ready()
        before = set(settings.MEDIA_ROOT.rglob('*')) if settings.MEDIA_ROOT.exists() else set()
        with patch('apps.ai_assistant.services.seller_drafts._save_state', side_effect=OSError('draft write failed')):
            self.assertEqual(self.turn(action='confirm').status_code, 503)
        self.assertFalse(Product.objects.exists())
        after = {p for p in settings.MEDIA_ROOT.rglob('*') if p.is_file()}
        self.assertFalse(after - before)

    def test_invalid_image_rejected_before_provider_call(self):
        response = self.upload(SimpleUploadedFile('bad.png', b'not image', content_type='image/png'))
        self.assertEqual(response.status_code, 400); self.mock_router.analyze_image.assert_not_called()

    @override_settings(AI_PRODUCT_MAX_IMAGE_MB=0)
    def test_oversized_upload_rejected_by_api(self):
        self.assertEqual(self.upload().status_code, 400); self.mock_router.analyze_image.assert_not_called()

    @override_settings(AI_PRODUCT_RATE_LIMIT=1)
    def test_rate_limited_before_provider_call(self):
        self.assertEqual(self.upload().status_code, 429); self.mock_router.analyze_image.assert_not_called()

    def test_existing_category_id_matched_and_inactive_rejected(self):
        self.upload(); self.assertEqual(self.draft['proposals']['category'], self.category.pk)
        self.turn('use these details')
        self.category.is_active = False; self.category.save()
        self.turn('category: Electronics')
        self.assertFalse(self.draft['ready_for_confirmation'])

    def test_duplicate_sku_and_length_constraints_block_confirmation(self):
        create_product_for_seller(seller=self.seller, product_data={'name': 'Existing', 'category': self.category.pk,
            'description': 'Description', 'price': '1', 'stock_quantity': 1, 'sku': 'EXISTING'})
        self.ready(); self.turn('sku: EXISTING')
        self.assertFalse(self.draft['ready_for_confirmation']); self.assertEqual(self.turn(action='confirm').status_code, 400)
        self.turn('sku: NEW'); self.turn('name: ' + 'a' * 201)
        self.assertEqual(self.draft['data']['name'], 'Black Headphones')

    def test_cleanup_defaults_to_dry_run_and_retains_created_product(self):
        self.ready(); self.turn(action='confirm')
        SellerProductDraft.objects.filter(pk=self.draft['id']).update(expires_at=timezone.now() - timedelta(seconds=1))
        call_command('cleanup_seller_product_drafts', stdout=io.StringIO())
        self.assertTrue(SellerProductDraft.objects.filter(pk=self.draft['id']).exists())
        call_command('cleanup_seller_product_drafts', execute=True, stdout=io.StringIO())
        self.assertFalse(SellerProductDraft.objects.filter(pk=self.draft['id']).exists())
        self.assertEqual(Product.objects.count(), 1)


    def test_save_draft_is_inactive_visible_to_owner_and_hidden_from_buyers(self):
        self.ready()
        self.assertEqual(self.turn(action='save').status_code, 200)
        product = Product.objects.get()
        self.assertFalse(product.is_active)
        self.assertEqual(self.draft['status'], 'saved_as_product_draft')
        self.assertTrue(self.draft['can_publish_saved'])
        self.assertIsNone(self.draft['product_url'])
        self.assertTrue(product.images.get().is_main)
        resumed = self.client.get(reverse('ai_assistant:seller_draft')).json()['draft']
        self.assertEqual(resumed['id'], self.draft['id'])
        self.assertTrue(resumed['can_publish_saved'])
        self.assertEqual(self.client.get(reverse('products:manage')).status_code, 200)
        self.assertEqual(self.client.get(reverse('products:edit', args=[product.pk])).status_code, 200)
        self.client.logout()
        self.assertEqual(self.client.get(reverse('products:detail', args=[product.slug])).status_code, 404)
        self.assertNotContains(self.client.get(reverse('products:list')), product.name)

    def test_saved_draft_publishes_same_product_without_double_currency_conversion(self):
        self.company.currency = 'PKR'; self.company.save()
        self.draft = self.client.post(reverse('ai_assistant:seller_start')).json()['draft']
        self.upload(); self.turn('use these details'); self.turn('278'); self.turn('3')
        self.turn(action='save')
        product = Product.objects.get(); original_id = product.pk
        self.assertEqual(product.price, Decimal('1.00'))
        self.assertEqual(self.turn(action='publish').status_code, 200)
        product.refresh_from_db()
        self.assertEqual(product.pk, original_id)
        self.assertTrue(product.is_active)
        self.assertEqual(product.price, Decimal('1.00'))
        self.assertEqual(ProductImage.objects.count(), 1)
        self.assertEqual(self.turn(action='publish').status_code, 200)
        self.assertEqual(Product.objects.count(), 1)

    def test_explicit_save_text_never_publishes_and_repeated_save_is_idempotent(self):
        self.ready(); self.turn('save it')
        self.assertFalse(Product.objects.get().is_active)
        self.assertEqual(self.turn(action='save').status_code, 200)
        self.assertEqual(Product.objects.count(), 1)

    def test_publish_action_overrides_draft_activation_flag(self):
        self.ready(); self.turn('active: no'); self.turn(action='publish')
        self.assertTrue(Product.objects.get().is_active)

    def test_incomplete_save_and_new_endpoints_enforce_ownership_method_and_role(self):
        self.upload()
        self.assertEqual(self.turn(action='save').status_code, 400)
        for action in ('save', 'publish'):
            self.assertEqual(self.client.get(reverse(f'ai_assistant:seller_{action}')).status_code, 405)
        self.client.force_login(self.other_user)
        for action in ('save', 'publish'):
            self.assertEqual(self.turn(action=action).status_code, 404)
        self.client.force_login(self.owner)
        for action in ('save', 'publish'):
            self.assertEqual(self.turn(action=action).status_code, 403)
        self.assertFalse(Product.objects.exists())

    def test_final_actions_require_csrf(self):
        self.ready()
        secure = Client(enforce_csrf_checks=True); secure.force_login(self.user)
        for action in ('save', 'publish'):
            self.assertEqual(secure.post(reverse(f'ai_assistant:seller_{action}'),
                json.dumps({'draft_id': self.draft['id'], 'revision': self.draft['revision']}),
                content_type='application/json').status_code, 403)
        self.assertFalse(Product.objects.exists())

    def test_failed_upload_record_rolls_back_private_file_and_lease(self):
        before = {p for p in settings.AI_PRODUCT_DRAFT_ROOT.rglob('*') if p.is_file()} if settings.AI_PRODUCT_DRAFT_ROOT.exists() else set()
        with patch('apps.ai_assistant.services.seller_drafts.SellerProductDraftImage.objects.create', side_effect=OSError('write failed')):
            self.assertEqual(self.upload().status_code, 503)
        after = {p for p in settings.AI_PRODUCT_DRAFT_ROOT.rglob('*') if p.is_file()}
        self.assertFalse(after - before)
        row = SellerProductDraft.objects.get(pk=self.draft['id'])
        self.assertFalse(row.uploaded_image)
        self.assertFalse(row.operation_token)

    def test_cached_image_evidence_and_visual_attributes_survive_chat_and_save(self):
        data = extraction(self.category.pk)
        data['brand'] = {'value': 'ACME', 'confidence': 0.99, 'source': 'ocr'}
        data['ocr_result'] = {'full_text': 'ACME', 'text_blocks': []}
        data['vlm_result'] = {'identification': 'single_product'}
        self.mock_router.analyze_image.return_value = data
        self.ready(); self.turn('brand: Seller brand'); self.turn('material: Plastic')
        self.assertEqual(self.mock_router.analyze_image.call_count, 1)
        row = SellerProductDraft.objects.get(pk=self.draft['id']).images.get()
        self.assertEqual(row.ocr_result['full_text'], 'ACME')
        self.assertEqual(row.fused_data['brand']['source'], 'ocr')
        self.turn(action='save')
        self.assertEqual(Product.objects.get().attributes['brand'], 'Seller brand')
        self.assertEqual(Product.objects.get().attributes['material'], 'Plastic')

    def test_remove_field_requires_missing_required_information_again(self):
        self.ready(); self.turn('remove price')
        self.assertNotIn('price', self.draft['data'])
        self.assertFalse(self.draft['ready_for_confirmation'])
        self.assertEqual(self.turn(action='publish').status_code, 400)
        self.assertFalse(Product.objects.exists())

    def test_medium_confidence_name_is_proposed_but_requires_seller_input(self):
        self.mock_router.analyze_image.return_value = extraction(self.category.pk, confidence=0.7)
        self.upload()
        self.assertNotIn('name', self.draft['data'])
        self.assertIn('name', self.draft['extracted_data']['uncertain_fields'] + self.draft['missing_fields'])

    def test_medium_confidence_attribute_can_be_cleared_in_structured_review(self):
        data = extraction(self.category.pk)
        data['material'] = {'value': 'Plastic', 'confidence': 0.7}
        self.mock_router.analyze_image.return_value = data
        self.upload()
        self.assertEqual(self.draft['proposals']['material'], 'Plastic')
        self.assertNotIn('material', self.draft['data'])
        values = {**self.draft['proposals'], 'price': '79.99', 'stock_quantity': '25', 'material': None}
        self.turn(operation='review', values=values)
        self.assertTrue(self.draft['ready_for_confirmation'])
        self.assertNotIn('material', self.draft['data'])
        self.assertNotIn('material', self.draft['proposals'])

    def test_transferred_seller_cannot_access_previous_company_drafts(self):
        self.upload()
        other_owner = User.objects.create_user('other-company@example.test', 'pass', role='company')
        self.seller.company = other_owner.company_profile; self.seller.save()
        self.assertEqual(self.client.get(reverse('ai_assistant:seller_draft'), {'draft_id': self.draft['id']}).status_code, 404)
        self.assertEqual(self.client.get(reverse('ai_assistant:seller_image', args=[self.draft['id']])).status_code, 404)
        self.assertEqual(self.turn(action='publish').status_code, 404)

    def test_saved_attributes_can_be_edited_in_existing_product_management_form(self):
        self.ready(); self.turn('brand: ACME'); self.turn(action='save')
        product = Product.objects.get()
        page = self.client.get(reverse('products:edit', args=[product.pk]))
        self.assertContains(page, 'value="ACME"')
        response = self.client.post(reverse('products:edit', args=[product.pk]),
            {'name': product.name, 'category': self.category.pk, 'description': product.description,
             'price': '79.99', 'stock_quantity': '25', 'brand': 'Updated brand', 'color': 'Black'})
        self.assertEqual(response.status_code, 302)
        product.refresh_from_db()
        self.assertEqual(product.attributes, {'brand': 'Updated brand', 'color': 'Black'})
        self.assertFalse(product.is_active)
        refreshed = self.client.get(reverse('ai_assistant:seller_draft'), {'draft_id': self.draft['id']}).json()['draft']
        self.assertEqual(refreshed['data']['brand'], 'Updated brand')
        self.assertEqual(refreshed['data']['color'], 'Black')

    def test_buyers_cannot_edit_saved_products_directly(self):
        self.ready(); self.turn(action='save')
        product = Product.objects.get()
        buyer = User.objects.create_user('draft-attack@example.test', 'pass', role='customer')
        self.client.force_login(buyer)
        response = self.client.post(reverse('products:edit', args=[product.pk]),
                                   {'name': 'Attacker', 'is_active': 'on'})
        self.assertEqual(response.status_code, 302)
        product.refresh_from_db()
        self.assertNotEqual(product.name, 'Attacker')
        self.assertFalse(product.is_active)

    def test_saved_product_and_images_remain_owner_scoped_in_existing_management(self):
        self.ready(); self.turn(action='save')
        product = Product.objects.get(); image = product.images.get()
        self.assertEqual(self.client.get(reverse('products:images', args=[product.pk])).status_code, 200)
        buyer = User.objects.create_user('image-attack@example.test', 'pass', role='customer')
        for user in (self.other_user, buyer):
            self.client.force_login(user)
            self.assertEqual(self.client.get(reverse('products:images', args=[product.pk])).status_code, 302)
            self.assertEqual(self.client.post(reverse('products:image_delete', args=[image.pk])).status_code, 302)
            self.assertEqual(self.client.post(reverse('products:delete', args=[product.pk])).status_code, 302)
            self.assertTrue(Product.objects.filter(pk=product.pk).exists())
            self.assertTrue(ProductImage.objects.filter(pk=image.pk).exists())


class BuyerCompatibilityTests(TestCase):
    def setUp(self):
        cache.clear()

    def test_seller_still_cannot_use_buyer_chat(self):
        seller = User.objects.create_user('buyer-reject@example.test', 'pass', role='seller')
        self.client.force_login(seller)
        self.assertEqual(self.client.post(reverse('ai_assistant:chat'), json.dumps({'message': 'hello'}),
                                          content_type='application/json').status_code, 403)

    @patch('apps.ai_assistant.services.ollama_client.OllamaClient.chat_json')
    def test_customer_and_retailer_buyer_chat_contract_preserved(self, model):
        from apps.ai_assistant.services.buyer_schema import BuyerPlan
        for role in ('customer', 'retailer'):
            # Buyer replies are now model-powered; deterministic tests mock inference.
            model.side_effect=[BuyerPlan(intent='greeting')]
            user = User.objects.create_user(f'buyer-{role}@example.test', 'pass', role=role)
            self.client.force_login(user)
            response = self.client.post(reverse('ai_assistant:chat'), json.dumps({'message': 'hello'}), content_type='application/json')
            self.assertEqual(response.status_code, 200)
            self.assertIn('response', response.json()); self.assertIn('suggestions', response.json())
            self.assertEqual(user.ai_chat_history.count(), 1)
