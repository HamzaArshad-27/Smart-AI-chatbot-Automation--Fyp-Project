"""Buyer entry point: bounded session context, live graph, audit history; no answer cache."""
import time
import logging
from .graph import build_assistant_graph
from .models import ChatHistory

logger = logging.getLogger(__name__)
assistant_graph = build_assistant_graph()


def process_chat_message(user, message, graph_state=None, currency='USD'):
    started = time.monotonic()
    state = graph_state if isinstance(graph_state,dict) and graph_state.get('owner_id') == user.pk else {}
    history = [row for row in state.get('messages',[])[-8:]
               if isinstance(row,dict) and row.get('role') in ('user','assistant') and isinstance(row.get('content'),str)]
    history = [{'role':row['role'],'content':row['content'][:1500]} for row in history]
    display_currency = state.get('currency',currency) if currency == state.get('session_currency',currency) else currency
    result = assistant_graph.invoke({
        'user':user, 'message':message, 'history':history,
        'constraints':state.get('constraints',{}), 'previous_ids':state.get('previous_ids',[])[:4],
        'focused_ids':state.get('focused_ids',[])[:4],
        'currency':display_currency,
    })
    suggestions = result.get('suggestions',[])
    updated = {
        'owner_id':user.pk,
        'messages':(history+[{'role':'user','content':message},
                            {'role':'assistant','content':result['response']}])[-8:],
        'constraints':result['constraints'], 'currency':result['currency'],
        'session_currency':currency,
        'previous_ids':([p['id'] for p in suggestions] if result['plan'].intent in ('search','refine','top_rated','bestsellers','featured') and suggestions
                        else state.get('previous_ids',[])[:4]),
        'focused_ids':result.get('resolved_ids',[])[:4] if result['plan'].intent in ('compare','detail') else [],
        'previous_question':result.get('previous_question',''),
    }
    ChatHistory.objects.create(user=user,message=message,response=result['response'],
                               context_used={'source':'live_catalog_graph','product_ids':[p['id'] for p in suggestions]})
    logger.info('buyer_chat completed elapsed=%.3f cards=%s',time.monotonic()-started,len(suggestions))
    return {'response':result['response'],'suggestions':suggestions}, updated
