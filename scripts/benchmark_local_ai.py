"""Opt-in local AI benchmark. Default buyer mode reads the real catalog, never writes it.

--isolated-api uses only a disposable in-memory SQLite DB for the exact nine-turn
API baseline workload. --seller-copy uses an explicitly labelled isolated evidence
fixture, not a fabricated production product. No model downloads or fallback.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import statistics
import sys
import time


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--live',action='store_true',required=True)
    parser.add_argument('--model',required=True)
    parser.add_argument('--seller-copy',type=Path,help='JSON containing reviewed facts and notes; category must be active in the selected database')
    parser.add_argument('--isolated-api',action='store_true')
    parser.add_argument('--sessions',type=int,nargs='+',default=[1])
    parser.add_argument('--rounds',type=int,default=1)
    parser.add_argument('--messages',nargs='+',default=['I need running shoes under $80','only black','compare the first two'])
    args=parser.parse_args()
    sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
    os.environ['DJANGO_SETTINGS_MODULE']='vendora.test_settings' if args.isolated_api else 'vendora.settings'
    os.environ['BUYER_CHAT_MODEL']=args.model
    os.environ['SELLER_DESCRIPTION_MODEL']=args.model
    import django
    django.setup()
    from django.conf import settings
    from django.db import connection,close_old_connections
    from django.test.utils import CaptureQueriesContext
    if args.seller_copy:
        from apps.ai_assistant.services.product_description_writer import reviewed_listing_copy
        data = json.loads(args.seller_copy.read_text(encoding='utf-8'))
        started = time.perf_counter()
        result = reviewed_listing_copy(data['facts'], data.get('notes', ''))
        print(json.dumps({'mode': 'REVIEWED COPY', 'model': args.model,
                          'elapsed_s': round(time.perf_counter() - started, 3),
                          'words': len(result.split())}), flush=True)
        return
    if args.isolated_api:
        assert settings.DATABASES['default']['ENGINE']=='django.db.backends.sqlite3' and settings.DATABASES['default']['NAME']==':memory:'
        from django.core.management import call_command
        from django.test import Client
        from apps.accounts.models import User
        call_command('migrate',verbosity=0,interactive=False)
        user=User.objects.create_user('baseline@example.test','test-only',role='customer',email_verified=True)
        client=Client();client.force_login(user)
        times=[];queries=[];cards=[];statuses=[]
        for message in ['hello','running shoes under $80','only black']*3:
            start=time.perf_counter()
            with CaptureQueriesContext(connection) as q:
                response=client.post('/ai/chat/',json.dumps({'message':message}),content_type='application/json')
            times.append((time.perf_counter()-start)*1000);queries.append(len(q));statuses.append(response.status_code)
            cards.append(len(response.json().get('suggestions',[])))
        print(json.dumps({'mode':'9 actual API turns; ISOLATED EMPTY CATALOG','model':args.model,
                         'p50_ms':round(statistics.median(times),2),'p95_ms':round(max(times),2),
                         'queries':queries,'cards':cards,'statuses':statuses}),flush=True)
        return
    from apps.ai_assistant.graph import build_assistant_graph
    graph=build_assistant_graph()
    def session(index):
        close_old_connections()
        state={'user':None,'currency':'USD','history':[],'previous_ids':[],'constraints':{}}
        elapsed=[];counts=[];errors=[];example=None
        for message in args.messages[:args.rounds]:
            start=time.perf_counter()
            with CaptureQueriesContext(connection) as q:
                try:
                    result=graph.invoke({**state,'message':message})
                    example={'response':result['response'],'suggestions':result['suggestions']}
                    state.update(constraints=result['constraints'],currency=result['currency'],
                                 previous_ids=[p['id'] for p in result['suggestions']],
                                 history=(state['history']+[{'role':'user','content':message},{'role':'assistant','content':result['response']}])[-8:])
                except Exception as exc:
                    errors.append(type(exc).__name__)
            elapsed.append(time.perf_counter()-start);counts.append(len(q))
        close_old_connections()
        return {'session':index,'seconds':elapsed,'query_counts':counts,'errors':errors,'example':example}
    for count in args.sessions:
        if not 1 <= count <= 10:raise ValueError('Use 1 to 10 sessions')
        start=time.perf_counter()
        with ThreadPoolExecutor(max_workers=count) as pool:
            results=list(pool.map(session,range(count)))
        timings=[v for r in results for v in r['seconds']]
        print(json.dumps({'mode':'REAL CATALOG READ ONLY','model':args.model,'sessions':count,
                         'wall_s':round(time.perf_counter()-start,3),'p50_s':round(statistics.median(timings),3),
                         'p95_s':round(sorted(timings)[max(0,__import__('math').ceil(len(timings)*.95)-1)],3),
                         'results':results},ensure_ascii=False),flush=True)


if __name__=='__main__':main()
