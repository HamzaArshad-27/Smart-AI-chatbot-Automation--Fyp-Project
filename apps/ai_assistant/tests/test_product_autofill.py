import json
import shutil
import subprocess
from datetime import date
from unittest.mock import patch

from django.conf import settings
from django.core.cache import cache
from django.template.loader import render_to_string
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from apps.accounts.models import User
from apps.ai_assistant.services.extraction_schema import VisionError
from apps.ai_assistant.tests.test_seller_products import extraction, image_file
from apps.companies.models import Seller
from apps.products.forms import ProductForm
from apps.products.models import Category, Product, ProductImage


class ProductAutofillTests(TestCase):
    def setUp(self):
        cache.clear()
        self.owner = User.objects.create_user('autofill-owner@example.test', 'pass', role='company')
        self.seller = User.objects.create_user('autofill-seller@example.test', 'pass', role='seller')
        Seller.objects.create(user=self.seller, company=self.owner.company_profile, employee_id='AUTOFILL',
                              department='Sales', position='Seller', hire_date=date.today())
        self.category = Category.objects.create(name='Electronics')
        self.client.force_login(self.owner)
        self.patch = patch('apps.ai_assistant.services.product_form_extraction.LLMRouter')
        self.router = self.patch.start().return_value
        self.addCleanup(self.patch.stop)
        self.router.analyze_image.return_value = extraction(self.category.pk)

    def upload(self):
        return self.client.post(reverse('products:ai_autofill'), {'image': image_file()})

    def test_company_and_seller_image_fills_fields_without_creating_product(self):
        for user in (self.owner, self.seller):
            self.client.force_login(user)
            response = self.upload()
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()['fields']['name'], 'Black Headphones')
            self.assertEqual(response.json()['fields']['category'], self.category.pk)
            self.assertIn('description', response.json()['fields'])
            self.assertNotIn('price', response.json()['fields'])
            self.assertNotIn('stock_quantity', response.json()['fields'])
            self.assertFalse(Product.objects.exists())

    def test_buyers_and_admin_cannot_analyze_images(self):
        for role in ('customer', 'retailer', 'admin'):
            user = User.objects.create_user(f'autofill-{role}@example.test', 'pass', role=role)
            self.client.force_login(user)
            self.assertEqual(self.upload().status_code, 403)
        self.router.analyze_image.assert_not_called()

    def test_provider_failure_and_invalid_image_return_error_without_product(self):
        self.router.analyze_image.side_effect = VisionError('Analysis unavailable')
        self.assertEqual(self.upload().status_code, 503)
        self.assertEqual(self.client.post(reverse('products:ai_autofill')).status_code, 400)
        self.assertFalse(Product.objects.exists())

    def test_jpg_and_browser_blob_upload_reach_image_model(self):
        for name in ('television.jpg', 'blob'):
            response = self.client.post(reverse('products:ai_autofill'),
                                        {'image': image_file(name, 'JPEG', 'image/jpeg')})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()['fields']['name'], 'Black Headphones')
        # Identical bytes reuse this owner's completed analysis after validation.
        self.assertEqual(self.router.analyze_image.call_count, 1)

    def test_completed_analysis_cache_is_scoped_to_owner(self):
        self.upload()
        self.upload()
        self.assertEqual(self.router.analyze_image.call_count, 1)
        self.client.force_login(self.seller)
        self.upload()
        self.assertEqual(self.router.analyze_image.call_count, 2)

    def test_same_image_cannot_queue_duplicate_inference(self):
        def duplicate(*args):
            duplicate_response = self.upload()
            self.assertEqual(duplicate_response.status_code, 409)
            return extraction(self.category.pk)
        self.router.analyze_image.side_effect = duplicate
        self.assertEqual(self.upload().status_code, 200)
        self.assertEqual(self.router.analyze_image.call_count, 1)

    def test_partial_analysis_exposes_warning_and_printed_labels_without_caching_failure(self):
        from apps.ai_assistant.services.product_fusion import fuse_product_results
        self.router.analyze_image.return_value = fuse_product_results(
            {'text_blocks': [{'text': 'Brand: ACME', 'confidence': 0.99}]}, None,
            ['Local image analysis timed out.'],
        )
        result = self.upload().json()
        self.assertEqual(result['analysis_status'], 'partial')
        self.assertEqual(result['fields'], {'brand': 'ACME'})
        self.assertIn('timed out', result['analysis_warnings'][0])
        self.upload()
        self.assertEqual(self.router.analyze_image.call_count, 2)

    def test_unsupported_extension_error_identifies_received_filename(self):
        response = self.client.post(reverse('products:ai_autofill'), {'image': image_file('television.jpg.avif')})
        self.assertEqual(response.status_code, 400)
        self.assertIn('television.jpg.avif', response.json()['error'])
        self.router.analyze_image.assert_not_called()

    def test_uncertain_category_is_not_automatically_chosen(self):
        data = extraction(self.category.pk); data['category']['confidence'] = 0.4
        self.router.analyze_image.return_value = data
        result = self.upload().json()
        self.assertNotIn('category', result['fields'])
        self.assertEqual(result['suggested_category']['id'], self.category.pk)

    def test_general_name_suggestion_fills_at_review_confidence_without_guessing_brand(self):
        data = extraction(self.category.pk, confidence=0.7)
        self.router.analyze_image.return_value = data
        result = self.upload().json()
        self.assertEqual(result['fields']['name'], 'Black Headphones')
        self.assertEqual(result['review_fields'], ['name'])
        self.assertNotIn('brand', result['fields'])
        self.assertIn('description', result['fields'])
        self.assertIn('seo_title', result['fields'])
        self.assertNotIn('category', result['fields'])

    @patch('apps.ai_assistant.services.llm_router.LLMRouter.select_listing_sentences')
    def test_reviewed_copy_is_explicit_and_saves_through_normal_form(self, model):
        from apps.ai_assistant.services.product_description_writer import ListingSentenceOrder

        fields = self.upload().json()['fields']
        model.assert_not_called()
        notes = '\n'.join(('A padded cushion runs around the opening of each earcup on the inside of the headphones', 'An adjustable slider sits on each side of the headband above the hinge that holds the earcup',
                           'The cable can be detached from the left earcup where it plugs into a round port', 'The earcups fold inward toward the underside of the headband when the headphones are ready for storage',
                           'Two round buttons sit beside the cable port along the bottom edge of the left earcup', 'A soft lining covers the underside of the wide headband where it rests against the head',
                           'A rounded outer shell covers each earcup with a shallow seam around the edge of the plastic'))
        payload = json.dumps({'facts': fields, 'notes': notes})
        url = reverse('products:ai_description')
        model.return_value = ListingSentenceOrder(sentence_ids=[1, 2, 3, 4, 5, 6, 7, 99])
        self.assertEqual(self.client.post(url, payload, content_type='application/json').status_code, 400)
        model.return_value = ListingSentenceOrder(sentence_ids=list(range(1, 9)))
        generated = self.client.post(url, payload, content_type='application/json')
        self.assertEqual(generated.status_code, 200, generated.content)
        copy = generated.json()['description']
        self.assertEqual(copy.count('.'), 8)
        self.assertFalse(Product.objects.exists())
        response = self.client.post(reverse('products:create'), {**fields, 'description': copy,
            'price': '80', 'stock_quantity': '2', 'is_active': 'on', 'images': image_file()})
        self.assertEqual(response.status_code, 302)
        saved = Product.objects.get()
        self.assertEqual(saved.description, copy)
        self.assertEqual(saved.short_description, fields['short_description'])
        self.assertEqual(saved.seo_description, fields['seo_description'])

    def test_ambiguous_image_does_not_fill_listing_fields(self):
        self.router.analyze_image.return_value = extraction(identification='multiple_products')
        result = self.upload().json()
        self.assertEqual(result['fields'], {})
        self.assertEqual(result['identification'], 'multiple_products')

    @patch('apps.ai_assistant.services.llm_router.LLMRouter.compose_image_description')
    def test_generate_description_uses_existing_copy_without_notes_or_category(self, model):
        from apps.ai_assistant.services.product_description_writer import DraftListingCopy

        line = 'These black headphones feature padded earcups and a wide headband.'
        model.return_value = DraftListingCopy(lines=[line])
        response = self.client.post(reverse('products:ai_description'), {
            'facts': {'name': 'Black Headphones', 'category': '', 'price': '199.00'},
            'description': 'Padded earcups and a wide headband.',
            'notes': '',
        }, content_type='application/json')
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json(), {'description': line})
        self.assertEqual(model.call_args.args[0], {
            'product_name': 'Black Headphones', 'reviewed_details': ['Padded earcups and a wide headband.'],
        })
        self.assertFalse(Product.objects.exists())

    def test_form_loader_hidden_and_initial_symbol_defined_before_use(self):
        rendered = render_to_string('products/form.html', {'form': ProductForm(), 'user': self.owner,
                                                          'categories': [self.category], 'is_edit': False})
        self.assertIn('class="checkout-loader" hidden', rendered)
        self.assertIn('/products/ai/autofill/', rendered)
        self.assertLess(rendered.index('const activeSymbol ='), rendered.index('syncPrice(priceCol1.value)'))
        self.assertIn('form.requestSubmit()', rendered)

    def test_analyzed_product_with_seo_can_be_published_by_seller(self):
        self.client.force_login(self.seller)
        analyzed = self.upload().json()['fields']
        self.assertEqual(analyzed['seo_title'], 'Black Over-Ear Headphones')
        self.assertFalse(Product.objects.exists())
        # Mirror the form: seller supplies only price and stock; optional cost is blank.
        response = self.client.post(reverse('products:create'), {**analyzed, 'price': '79.99',
            'stock_quantity': '4', 'cost_per_item': '', 'low_stock_threshold': '', 'is_active': 'on',
            'images': image_file()})
        self.assertRedirects(response, reverse('products:manage'))
        product = Product.objects.get()
        self.assertEqual(product.seller.user, self.seller)
        self.assertEqual(product.company, self.owner.company_profile)
        self.assertEqual(product.seo_title, analyzed['seo_title'])
        self.assertEqual(product.seo_description, analyzed['seo_description'])
        self.assertEqual(product.cost_per_item, 0)
        self.assertEqual(product.low_stock_threshold, 5)
        self.assertTrue(ProductImage.objects.get(product=product).is_main)
        detail = self.client.get(reverse('products:detail', args=[product.slug]))
        self.assertContains(detail, f'<meta name="description" content="{product.seo_description}">', html=True)
        self.assertContains(detail, 'property="og:image"')
        edit = self.client.get(reverse('products:edit', args=[product.pk]))
        self.assertContains(edit, f'value="{product.seo_title}"')

    def test_invalid_publish_shows_field_errors_without_creating_product(self):
        analyzed = self.upload().json()['fields']
        response = self.client.post(reverse('products:create'), {**analyzed, 'price': '', 'stock_quantity': ''})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Please correct these fields before publishing')
        self.assertFalse(Product.objects.exists())

    def test_generated_seo_is_validated_and_never_creates_product(self):
        valid = {'seo_title': 'Headphones', 'seo_description': 'Padded over-ear headphones.'}
        with patch('apps.products.ai_views.LLMRouter') as router:
            router.return_value.generate_product_seo.return_value = valid
            response = self.client.post(reverse('products:ai_seo'), json.dumps({'name': 'Headphones', 'description': 'Padded earcups.'}), content_type='application/json')
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()['fields'], valid)
            self.assertFalse(Product.objects.exists())
            router.return_value.generate_product_seo.return_value = {**valid, 'seo_title': 'x' * 71}
            self.assertEqual(self.client.post(reverse('products:ai_seo'), json.dumps({'name': 'Headphones', 'description': 'Padded earcups.'}), content_type='application/json').status_code, 400)

    def test_seo_endpoint_denies_buyers_and_requires_product_facts(self):
        self.assertEqual(self.client.post(reverse('products:ai_seo'), '{}', content_type='application/json').status_code, 400)
        buyer = User.objects.create_user('seo-buyer@example.test', 'pass', role='customer')
        self.client.force_login(buyer)
        self.assertEqual(self.client.post(reverse('products:ai_seo'), '{}', content_type='application/json').status_code, 403)

    def test_optional_cost_and_metadata_lengths_are_validated(self):
        data = {'name': 'Product', 'category': self.category.pk, 'description': 'Details', 'price': '0', 'stock_quantity': '0',
                'seo_title': 'Title', 'seo_description': 'Description'}
        self.assertTrue(ProductForm(data).is_valid())
        self.assertFalse(ProductForm({**data, 'seo_description': 'x' * 161}).is_valid())


class AutofillJavascriptTests(SimpleTestCase):
    def test_upload_fills_visible_fields_and_preserves_manual_input(self):
        node = shutil.which('node')
        if not node:
            self.skipTest('Node is required for frontend tests')
        source = (settings.BASE_DIR / 'static/js/products/autofill.js').read_text(encoding='utf-8')
        script = '''
const assert = require('node:assert/strict');
class Field {
  constructor(id, value = '') { this.id = id; this.value = value; this.events = {}; this.title = ''; this.hidden = false;
    const classes = new Set(); this.classList = {contains: v => classes.has(v), add: v => classes.add(v)}; }
  addEventListener(type, fn) { (this.events[type] ||= []).push(fn); }
  dispatchEvent(event) { for (const fn of this.events[event.type] || []) fn(event); }
}
const fields = {};
for (const id of ['id_name', 'id_category', 'id_description', 'id_short_description', 'id_price', 'id_stock_quantity', 'optionalBrand', 'optionalType', 'seoTitle', 'seoDescription']) fields[id] = new Field(id);
fields.id_name.value = 'My manual product name'; fields.id_price.value = '99';
const panel = {dataset: {url: '/products/ai/autofill/', timeout: '10'}};
const input = new Field('imageInput'); input.files = [new Blob(['photo'], {type: 'image/png'})];
input.files[0].name = 'photo.png'; input.files[0].lastModified = 1;
const status = new Field('autofillStatus'), retry = new Field('retryAutofill');
const seoButton = new Field('generateSeo'); seoButton.dataset = {url: '/products/ai/seo/', timeout: '10'};
const seoStatus = new Field('seoStatus');
const form = {querySelectorAll: () => Object.values(fields), querySelector: () => ({value: 'csrf'})};
const nodes = {...fields, productAutofill: panel, imageInput: input, productForm: form, autofillStatus: status, retryAutofill: retry, generateSeo: seoButton, seoStatus};
global.document = {getElementById: id => nodes[id]};
let requests = 0, partial = false;
global.fetch = async () => { requests++; return {ok: true, redirected: false, headers: {get: () => 'application/json'},
  json: async () => partial
    ? {identification: 'unclear', fields: {brand: 'OCR BRAND'}, analysis_warnings: ['Local image analysis timed out.']}
    : {identification: 'single_product', fields: {name: 'AI name', category: 4, description: 'Visible product features', short_description: 'Short visible description', seo_title: 'Headphones SEO', seo_description: 'Grounded product metadata.', price: 123}, brand: 'VisibleBrand', product_type: 'Headphones'}}; };
''' + source + '''
input.dispatchEvent({type: 'change'});
setTimeout(async () => {
  try {
    assert.equal(requests, 1); assert.equal(fields.id_name.value, 'My manual product name');
    assert.equal(fields.id_category.value, '4'); assert.equal(fields.id_description.value, 'Visible product features');
    assert.equal(fields.id_short_description.value, 'Short visible description');
    assert.equal(fields.id_price.value, '99'); assert.equal(fields.id_stock_quantity.value, '');
    assert.equal(fields.optionalBrand.value, 'VisibleBrand');
    assert.equal(fields.seoTitle.value, 'Headphones SEO'); assert.equal(fields.seoDescription.value, 'Grounded product metadata.');
    assert.equal(status.textContent.includes('Automatically filled'), true);
    fields.seoTitle.value = ''; fields.seoTitle.dispatchEvent({type: 'input'});
    await seoButton.events.click[0]();
    assert.equal(fields.seoTitle.value, 'Headphones SEO');
    assert.equal(seoStatus.textContent.includes('SEO fields filled'), true);
    fields.seoTitle.value = 'Seller SEO title'; fields.seoTitle.dispatchEvent({type: 'input'});
    await seoButton.events.click[0]();
    assert.equal(fields.seoTitle.value, 'Seller SEO title');
    assert.equal(seoButton.disabled, false);
    partial = true;
    await retry.events.click[0]();
    assert.equal(status.textContent.includes('timed out'), true);
    assert.equal(retry.hidden, false);
    assert.equal(fields.optionalBrand.value, 'OCR BRAND');
    assert.equal(fields.id_name.value, 'My manual product name');
  } catch (error) { process.stderr.write(String(error)); process.exitCode = 1; }
}, 20);
'''
        result = subprocess.run([node, '-'], input=script, text=True, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
