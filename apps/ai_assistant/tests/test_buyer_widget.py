"""Regression coverage for role routing and visible chat failures."""
import json
import os
import shutil
import subprocess
from decimal import Decimal
from pathlib import Path
from unittest import skipUnless
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth.models import AnonymousUser
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.core.cache import cache
from django.template.loader import render_to_string
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from apps.accounts.models import User
from apps.ai_assistant.services.ollama_client import OllamaClientError
from apps.products.models import Category, Product, ProductReview


@skipUnless(os.environ.get('VENDORA_TEST_BROWSER') and shutil.which('node'), 'Set VENDORA_TEST_BROWSER to an Edge or Chrome executable.')
class BrowserBuyerFlowTests(StaticLiveServerTestCase):
    @patch('apps.ai_assistant.graph.OllamaClient.chat_json', side_effect=OllamaClientError('offline'))
    def test_widget_multiturn_uses_live_database_facts(self, model):
        cache.clear()
        buyer = User.objects.create_user('browser-buyer@example.test', 'pass', role='customer', email_verified=True)
        owner = User.objects.create_user('browser-owner@example.test', 'pass', role='company', email_verified=True)
        category = Category.objects.create(name='Travel Bags')
        products = []
        for index, amount in enumerate(('75.00', '50.00', '65.00', '80.00', '90.00')):
            products.append(Product.objects.create(
                company=owner.company_profile, category=category, name=f'Travel Bag {index + 1}',
                price=Decimal(amount), description='Carry bag.', stock_quantity=index + 1,
            ))
        ProductReview.objects.create(product=products[1], user=buyer, title='Good', comment='The fabric feels sturdy.', rating=5, is_approved=True)
        for index in range(3):
            reviewer = User.objects.create_user(f'browser-reviewer-{index}@example.test', 'pass')
            ProductReview.objects.create(product=products[0], user=reviewer, title='Fine', comment='Review', rating=3, is_approved=True)
        ratings = {0: '3.00/5 (3 approved reviews)', 1: '5.00/5 (1 approved reviews)'}
        urls = [reverse('products:detail', kwargs={'slug': product.slug}) for product in products]
        self.client.force_login(buyer)
        self.client.get(reverse('products:list'))
        csrf = self.client.cookies.get(settings.CSRF_COOKIE_NAME)
        if csrf is None:
            self.client.get(reverse('accounts:login'))
            csrf = self.client.cookies[settings.CSRF_COOKIE_NAME]
        fixture = {
            'base': self.live_server_url,
            'cookies': {settings.CSRF_COOKIE_NAME: csrf.value,
                        settings.SESSION_COOKIE_NAME: self.client.cookies[settings.SESSION_COOKIE_NAME].value},
            'turns': [
                {'message': 'Show me Travel Bags under $100', 'expected': 'matching listings', 'urls': urls[:4]},
                {'message': 'Is the second one cheaper than the first?', 'expected': 'Travel Bag 2 has the lowest price', 'urls': [urls[1], urls[0]]},
                {'message': 'Which is better rated?', 'expected': 'Travel Bag 2 has the highest approved average', 'urls': [urls[1], urls[0]]},
                {'message': 'Show me an in-stock alternative', 'expected': 'matching listings', 'urls': [urls[4]]},
                {'message': 'Reviews for Travel Bag 2', 'expected': 'The fabric feels sturdy.', 'urls': [urls[1]]},
                {'message': 'Help me choose a travel bag', 'expected': 'What will you mainly use it for?', 'urls': []},
                {'message': 'I need it for travel', 'expected': 'What’s the most you’d like to spend?', 'urls': []},
                {'quickReply': 'No set budget', 'expected': 'Here are a few options to start with.', 'urls': urls[:4]},
                {'message': 'give me the list..', 'expected': 'Travel Bags', 'urls': []},
                {'message': 'any travel bag available in black color', 'expected': 'marked black', 'urls': []},
                {'message': 'what is the travel bag model', 'expected': 'The listings are Travel Bag 1', 'urls': urls[:4]},
                {'message': 'is there any Travel Bag 2 available?', 'expected': 'Yes, Travel Bag 2 is in stock', 'urls': [urls[1]]},
            ],
            'products': {url: {'name': product.name, 'price': f'$ {product.price:,.2f} USD',
                               'rating': ratings.get(index, 'Unrated'),
                               'availability': 'In stock'}
                         for index, (url, product) in enumerate(zip(urls, products))},
        }
        result = subprocess.run(
            ['node', str(Path(__file__).with_name('browser_buyer_flow.js'))],
            input=json.dumps(fixture), text=True, capture_output=True, timeout=70,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        print(result.stdout)
        self.assertEqual(model.call_count, 5)
        for url in urls:
            self.assertEqual(self.client.get(url).status_code, 200)


class WidgetAccessTests(TestCase):
    def setUp(self):
        cache.clear()

    def test_company_and_admin_get_information_instead_of_buyer_composer(self):
        for role in ('company', 'admin'):
            user = User.objects.create_user(f'widget-{role}@example.test', 'pass', role=role)
            rendered = render_to_string('includes/chatbot_widget.html', {'user': user})
            self.assertNotIn('id="vendoraChatInput"', rendered)
            self.assertNotIn('fetch("/ai/chat/"', rendered)
            self.assertIn('Shopping chat is available to customer and retailer accounts.', rendered)
            self.client.force_login(user)
            response = self.client.post(reverse('ai_assistant:chat'), json.dumps({'message': 'hi'}), content_type='application/json')
            self.assertEqual(response.status_code, 403)
            self.assertEqual(response.json()['error'], 'Only buyers can use AI chat.')

    def test_seller_widget_opens_dedicated_product_assistant(self):
        user = User.objects.create_user('widget-seller@example.test', 'pass', role='seller')
        rendered = render_to_string('includes/chatbot_widget.html', {'user': user})
        self.assertIn(reverse('ai_assistant:seller_assistant'), rendered)
        self.assertNotIn('id="vendoraChatInput"', rendered)

    def test_buyers_and_guests_retain_shopping_widget(self):
        for role in ('customer', 'retailer'):
            user = User.objects.create_user(f'widget-{role}@example.test', 'pass', role=role)
            rendered = render_to_string('includes/chatbot_widget.html', {'user': user})
            self.assertIn('id="vendoraChatInput"', rendered)
            self.assertIn('fetch("/ai/chat/"', rendered)
            self.assertIn(f'vendora_chat_history_{user.pk}', rendered)
        rendered = render_to_string('includes/chatbot_widget.html', {'user': AnonymousUser()})
        self.assertIn('Please login or create an account', rendered)

    def test_buyer_message_validation_returns_json_errors(self):
        user = User.objects.create_user('widget-validation@example.test', 'pass', role='customer')
        self.client.force_login(user)
        for payload in ([], {'message': 8}, {'message': None}, {}, {'message': 'a' * 2001}):
            response = self.client.post(reverse('ai_assistant:chat'), json.dumps(payload), content_type='application/json')
            self.assertEqual(response.status_code, 400)
            self.assertIn('error', response.json())


class WidgetResponseTests(SimpleTestCase):
    def test_real_card_renderer_uses_server_currency_and_blocks_external_urls(self):
        node=shutil.which('node')
        if not node:self.skipTest('Node is required for widget execution tests')
        source=(settings.BASE_DIR/'templates/includes/chatbot_widget.html').read_text(encoding='utf-8')
        function = 'function renderMessage(' + source.split('    function renderMessage(', 1)[1].split('    function renderTyping() {', 1)[0]
        harness=r'''
const assert=require('assert');
class Element { constructor(tag){this.tag=tag;this.children=[];this.style={};this.textContent='';this.scrollHeight=0;} appendChild(child){this.children.push(child);} }
const document={createElement:tag=>new Element(tag)},messagesEl=new Element('messages');
''' + function + r'''
renderMessage('bot','<script>literal text</script>',[
 {name:'Verified shoes',display_price:'Rs. 16,680.00 PKR',url:'/products/detail/shoes/',rating_label:'Unrated',availability:'In stock',image:'/media/products/shoes.jpg'},
 {name:'<img onerror=alert(1)>',price:'10',currency:'USD',url:'javascript:alert(1)',image:'https://evil.example/image'}
]);
assert.equal(messagesEl.children[0].textContent,'<script>literal text</script>');
const [valid,invalid]=messagesEl.children[1].children;
assert(valid.children.some(node=>node.textContent==='Rs. 16,680.00 PKR'));
assert(valid.children.some(node=>node.textContent==='Unrated'));
assert(valid.children.some(node=>node.href==='/products/detail/shoes/'));
assert(invalid.children.some(node=>node.href==='#'));
assert(!invalid.children.some(node=>node.tag==='img'));
'''
        result=subprocess.run([node,'-e',harness],capture_output=True,text=True,timeout=15)
        self.assertEqual(result.returncode,0,result.stderr)

    def test_real_send_function_handles_success_forbidden_expired_session_and_failure(self):
        node = shutil.which('node')
        if not node:
            self.skipTest('Node is required for widget JavaScript execution tests.')
        source = (settings.BASE_DIR / 'templates/includes/chatbot_widget.html').read_text(encoding='utf-8')
        function = source.split('    async function sendMessage() {', 1)[1].split('    // ===== TOGGLE FULLSCREEN', 1)[0]
        function = 'async function sendMessage() {' + function
        script = '''
const getChatId = () => 'test-tab';
const assert = require('node:assert/strict');
let inputEl = {value: 'hi', disabled: false, focus() {}}, isLoggedIn = true, isProcessing = false;
let sendBtn = {disabled: false}, replies = [], status = '', history = [];
function getChatHistory() { return history; }
function saveChatHistory(value) { history = value; }
function renderMessage(role, text) { if (role === 'bot') replies.push(text); }
function renderTyping() {} function removeTyping() {} function getCsrfToken() { return 'test'; }
function updateStatus(text) { status = text; }
console.error = () => {};
let nextResponse;
async function fetch() { return nextResponse; }
''' + function + '''
async function scenario(response, expected, online) {
  nextResponse = response; inputEl.value = 'hi'; replies = []; history = [];
  await sendMessage();
  assert.equal(replies[0], expected);
  assert.equal(inputEl.disabled, false); assert.equal(sendBtn.disabled, false);
  assert.equal(status.includes('Online - Ready'), online);
}
function jsonResponse(ok, data) {
  return {ok, status: ok ? 200 : 403, redirected: false,
          headers: {get: () => 'application/json'}, json: async () => data};
}
(async () => {
  await scenario(jsonResponse(true, {response: 'Hello!', suggestions: []}), 'Hello!', true);
  await scenario(jsonResponse(false, {error: 'Only buyers can use AI chat.'}), 'Only buyers can use AI chat.', false);
  await scenario(jsonResponse(false, {response: 'Temporarily unavailable.'}), 'Temporarily unavailable.', false);
  await scenario({ok: true, status: 200, redirected: true, headers: {get: () => 'text/html'}},
                 'Your session may have expired. Sign in again and refresh the page.', false);
  await scenario(jsonResponse(true, {}), 'The assistant returned an empty response. Please try again.', false);
})().catch(error => { console.error = process.stderr.write.bind(process.stderr); console.error(String(error)); process.exitCode = 1; });
'''
        result = subprocess.run([node, '-'], input=script, text=True, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
