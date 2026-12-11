import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'vendora.test_settings')
sys.path.insert(0, str(Path.cwd()))
import django
django.setup()
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import Client, override_settings
from django.test.utils import CaptureQueriesContext, setup_databases, teardown_databases
from apps.accounts.models import User
from apps.products.models import Category, Product, ProductReview
from apps.ai_assistant.services.product_description_writer import reviewed_listing_copy
from apps.ai_assistant.services.ollama_client import OllamaClientError
from django.core.exceptions import ValidationError

db = setup_databases(verbosity=0, interactive=False)
try:
    def client(email,role):
        c=Client()
        u=User.objects.create_user(email, 'isolated-only', role=role, email_verified=True)
        c.force_login(u)
        return c,u

    form, owner = client('live-owner@example.test','company')
    other_form, _ = client('live-owner-2@example.test','company')
    buyer, customer = client('live-shopper@example.test','customer')
    category = Category.objects.create(name='Phone Chargers')
    entries = [Product.objects.create(name=f'Phone Charger {suffix}', category=category,
                                      company=owner.company_profile, description='USB charging adapter.',
                                      stock_quantity=2, price=price)
               for suffix, price in [('A', 29), ('B', 39), ('C', 49), ('D', 59), ('E', 69)]]
    ProductReview.objects.create(product=entries[0], user=customer, title='Good', comment='Good', rating=4, is_approved=True)
    image = Path('media/products/20w-usb-c-fast-charger.jpg')
    raw=image.read_bytes()

    def seller(c, label):
        start=time.perf_counter()
        with CaptureQueriesContext(connection) as queries:
            result=c.post('/products/ai/autofill/', {'image':SimpleUploadedFile(image.name, raw,content_type='image/jpeg')})
        data=result.json()
        print(json.dumps({'scenario':label,'seconds':round(time.perf_counter()-start,3),'status':result.status_code,
                          'queries':len(queries),'identification':data.get('identification'),
                          'proposed_fields':list(data.get('fields',{})),'error':data.get('error')}),flush=True)

    def buyer_turn(message, model, scenario, conversation):
        start=time.perf_counter()
        with CaptureQueriesContext(connection) as queries:
            result=buyer.post('/ai/chat/',json.dumps({'message':message,'conversation_id':conversation}),
                              content_type='application/json')
        data=result.json()
        print(json.dumps({'scenario':scenario,'model':model,'seconds':round(time.perf_counter()-start,3),
                          'status':result.status_code,'queries':len(queries),
                          'cards':[(p['id'],p['price'],p['rating_label']) for p in data.get('suggestions',[])],
                          'reply':data.get('response')}),flush=True)

    with override_settings(AI_IMAGE_BUDGET=110):
        for label in ([] if os.getenv('VENDORA_BENCH_TEXT_ONLY') else ['first-ordinary','warm-ordinary','cache-hit']):
            if label != 'cache-hit':
                cache.clear()
            seller(form,label)
        cache.clear()
        gate=Barrier(3)
        def mixed(index):
            gate.wait()
            if index==0:
                seller(form,'mixed-seller-1')
            elif index==1:
                seller(other_form,'mixed-seller-2')
            else:
                time.sleep(.25)
                buyer_turn('Show me Phone Chargers under $60','configured','mixed-buyer','mixed')
        if not os.getenv('VENDORA_BENCH_TEXT_ONLY'):
            with ThreadPoolExecutor(max_workers=3) as pool:
                list(pool.map(mixed,range(3)))

    for model in ('qwen3:4b','qwen3.5:4b'):
        with override_settings(BUYER_CHAT_MODEL=model, BUYER_CHAT_TIMEOUT=55):
            buyer_turn('Show me Phone Chargers under $60',model,'model-comparison',model.replace(':','-').replace('.','-'))
            buyer_turn('Is the second one cheaper than the first?',model,'model-comparison',model.replace(':','-').replace('.','-'))

    facts={'name':'Wall Charger','category':category.pk,'color':'black','brand':'Fixture Brand',
           'model':'X1','material':'plastic','product_type':'USB wall adapter'}
    notes='\n'.join((
        'The front face holds two rectangular ports beside a smaller oval receptacle in the center',
        'The input prongs are mounted opposite the ports with the black plastic enclosure between them',
        'A small printed label identifies the middle port on the front face of the charger',
        'The enclosure has rounded corners and a flat face that holds the three ports in one row',
        'The outer shell shows a shallow seam around the top edge where the front section meets the body',
        'Each rectangular port is set back slightly from the surface with its opening completely visible from the front',
        'The brand marking sits below all three ports toward the lower part of the front face',

    ))
    start=time.perf_counter()
    try:
        copy=reviewed_listing_copy(facts,notes)
        print(json.dumps({'scenario':'seller-copy','seconds':round(time.perf_counter()-start,3),
                          'sentences':copy.count('.'),'words':len(copy.split())}),flush=True)
    except (OllamaClientError,ValidationError) as exc:
        print(json.dumps({'scenario':'seller-copy','seconds':round(time.perf_counter()-start,3),
                          'error':type(exc).__name__}),flush=True)
finally:
    teardown_databases(db,verbosity=0)

