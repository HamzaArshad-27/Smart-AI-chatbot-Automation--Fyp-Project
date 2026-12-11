"""Opt-in live OCR/VLM seller flow, using only an isolated in-memory database.

Run: python -X utf8 -B scripts/smoke_local_seller_listing.py --model qwen3-vl:4b-instruct
Downloads must be completed first. No project database or products are modified.
"""
import argparse
from datetime import date
from decimal import Decimal
import json
import os
from pathlib import Path
import sys
import time


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--model', default='qwen3-vl:4b-instruct')
    parser.add_argument('--form-autofill', action='store_true', help='Test image-to-form filling instead of the chat draft flow')
    parser.add_argument('--image', type=Path, help='Use an existing local product photo instead of the generated box fixture')
    parser.add_argument('--category', default='Boxes', help='Active category to supply to the isolated test')
    options = parser.parse_args()
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    os.environ['DJANGO_SETTINGS_MODULE'] = 'vendora.test_settings'
    os.environ['VLM_MODEL'] = options.model
    os.environ['VLM_KEEP_ALIVE'] = '2m'

    import django
    django.setup()
    from django.conf import settings
    from django.core.files.uploadedfile import SimpleUploadedFile
    from django.core.management import call_command
    from django.test import Client
    from django.urls import reverse
    from apps.accounts.models import User
    from apps.ai_assistant.management.commands.check_local_product_ai import sample_image
    from apps.companies.models import Seller
    from apps.products.models import Category, Product

    # Guard before creating tables, users, drafts or images. Never change an
    # already initialized production database connection to imitate isolation.
    database = settings.DATABASES['default']
    if database['ENGINE'] != 'django.db.backends.sqlite3' or database['NAME'] != ':memory:':
        raise RuntimeError('Live listing smoke test requires isolated in-memory SQLite.')
    call_command('migrate', verbosity=0, interactive=False)
    owner = User.objects.create_user('local-owner@example.test', 'test-only', role='company', email_verified=True, is_approved=True)
    company = owner.company_profile
    company.is_active = True
    company.currency = 'USD'
    company.save(update_fields=['is_active', 'currency'])
    user = User.objects.create_user('local-seller@example.test', 'test-only', role='seller', email_verified=True, is_approved=True)
    Seller.objects.create(user=user, company=owner.company_profile, employee_id='LOCAL-SMOKE',
                          department='Sales', position='Seller', hire_date=date.today())
    category = Category.objects.create(name=options.category)
    client = Client()
    client.force_login(user)
    started = time.monotonic()

    if options.form_autofill:
        def upload_image():
            if options.image:
                import mimetypes
                return SimpleUploadedFile(options.image.name, options.image.read_bytes(),
                                          content_type=mimetypes.guess_type(options.image.name)[0])
            return sample_image()
        response = client.post(reverse('products:ai_autofill'), {'image': upload_image()})
        result = response.json()
        print(json.dumps(result, ensure_ascii=False), flush=True)
        assert response.status_code == 200, result
        assert not result.get('analysis_warnings'), result.get('analysis_warnings')
        assert result['identification'] == 'single_product', result['identification']
        for field in ('name', 'description', 'short_description', 'seo_title', 'seo_description'):
            assert result['fields'].get(field), f'Missing automatic field: {field}'
        assert not Product.objects.exists()
        elapsed = time.monotonic() - started
        cached_started = time.monotonic()
        repeated = client.post(reverse('products:ai_autofill'), {'image': upload_image()})
        assert repeated.status_code == 200 and repeated.json() == result
        print(f'Live form autofill passed: {", ".join(result["fields"])}; {elapsed:.1f}s; repeat {time.monotonic() - cached_started:.2f}s. No products created.', flush=True)
        return

    def checked(response, expected=200):
        if response.status_code != expected:
            raise AssertionError(f'HTTP {response.status_code}: {response.content[:500]!r}')
        return response.json()['draft']

    draft = checked(client.post(reverse('ai_assistant:seller_start')), 201)
    draft = checked(client.post(reverse('ai_assistant:seller_upload'),
        {'draft_id': draft['id'], 'revision': draft['revision'], 'image': sample_image()}))
    extracted = draft['extracted_data']
    if extracted.get('analysis_warnings') or not extracted.get('vlm_result'):
        raise AssertionError(f'Local vision did not complete: {extracted.get("analysis_warnings") or draft["response"]}')
    if not extracted.get('ocr_result', {}).get('text_blocks'):
        raise AssertionError('Local OCR did not read the sample label.')
    if extracted.get('identification') != 'single_product' or not extracted.get('description'):
        raise AssertionError('The sample product was not identified with a usable description.')
    assert not Product.objects.exists(), 'Image upload must never create a Product.'
    print('Live OCR/VLM extraction passed; no Product created by upload.', flush=True)

    def turn(action, message=''):
        nonlocal draft
        draft = checked(client.post(reverse(f'ai_assistant:seller_{action}'),
            json.dumps({'draft_id': draft['id'], 'revision': draft['revision'], 'message': message}),
            content_type='application/json'))

    # Confirm proposed text if its confidence requires review, then explicitly
    # supply business fields. No model is used for these deterministic commands.
    if not draft['data'].get('name'):
        turn('chat', 'name: ' + extracted['product_name']['value'])
    if not draft['data'].get('description'):
        turn('chat', 'description: ' + extracted['description'])
    if not draft['data'].get('category'):
        turn('chat', f'category: {category.pk}')
    turn('chat', 'price: 89.99')
    turn('chat', 'stock: 2')
    turn('chat', 'skip uncertain fields')
    assert draft['ready_for_confirmation'], draft['response']
    assert not Product.objects.exists()

    turn('save')
    product = Product.objects.get()
    product_id = product.pk
    assert not product.is_active
    assert product.seller.user_id == user.pk and product.company_id == owner.company_profile.pk
    assert product.price == Decimal('89.99') and product.stock_quantity == 2
    assert product.images.count() == 1 and product.images.get().is_main
    assert client.get(reverse('products:detail', args=[product.slug])).status_code == 404
    print('Save as Draft passed: owned Product and main image saved; public detail hidden.', flush=True)

    turn('publish')
    product.refresh_from_db()
    assert product.is_active and product.pk == product_id and Product.objects.count() == 1
    assert client.get(reverse('products:detail', args=[product.slug])).status_code == 200
    assert draft['product_url'] and draft['sku']
    print(json.dumps({'ok': True, 'model': options.model, 'name': product.name,
                      'ocr_blocks': len(extracted['ocr_result']['text_blocks']),
                      'saved_inactive': True, 'published_same_product': True,
                      'seconds': round(time.monotonic() - started, 1),
                      'database': 'isolated in-memory SQLite'}), flush=True)


if __name__ == '__main__':
    main()
