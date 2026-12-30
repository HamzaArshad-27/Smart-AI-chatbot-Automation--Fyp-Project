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
    effective_message = state.get('retry_message') if message and not message.strip('? ') else message
    last_answer = history[-1]['content'] if history and history[-1]['role'] == 'assistant' else ''
    previous_offer = state.get('topic') in ('top_rated', 'bestsellers') and last_answer.endswith(
        'Would you like to see them without the ranking?'
    )
    result = assistant_graph.invoke({
        'user':user, 'message':effective_message or message, 'history':history,
        'constraints':state.get('constraints',{}), 'previous_ids':state.get('previous_ids',[])[:4],
        'browse_ids':state.get('browse_ids',[])[:4],
        'focused_ids':state.get('focused_ids',[])[:4],
        'topic':state.get('topic'),
        'last_intent':state.get('last_intent'),
        'guidance': state.get('guidance', {}),
        'waiting_for': state.get('pending_question'),
        'offered_unranked': state.get('offered_unranked', previous_offer),
        'currency':display_currency,
    })
    suggestions = result.get('suggestions',[])
    intent = result['plan'].intent
    side_conversation = intent in ('general', 'identity', 'appreciation')
    updated = {
        'owner_id':user.pk,
        'last_intent': state.get('last_intent') if intent == 'appreciation' else intent,
        'messages':(history+[{'role':'user','content':message},
                            {'role':'assistant','content':result['response']}])[-8:],
        'constraints':result['constraints'], 'currency':result['currency'],
        'session_currency':currency,
        'previous_ids': [p['id'] for p in suggestions][:4] if suggestions else state.get('previous_ids', [])[:4],
        'browse_ids': [p['id'] for p in suggestions if p['in_stock']][:4]
                      if suggestions and result['plan'].intent in ('search', 'refine', 'top_rated', 'bestsellers', 'trending', 'featured')
                      else state.get('browse_ids', [])[:4],
        'focused_ids': [p['id'] for p in result.get('facts', [])][:4]
                       if result['plan'].intent in ('compare', 'detail', 'feedback') else [],
        'topic': intent if not side_conversation and intent not in ('greeting', 'thanks', 'farewell', 'clarify')
                 else state.get('topic'),
        'offered_unranked': result.get('offered_unranked', False),
        'guidance': result.get('guidance', {}),
        'pending_question': result.get('pending_question'),
        'retry_message': (effective_message or message)[:2000]
                         if not suggestions and not side_conversation
                         and intent not in ('greeting', 'thanks', 'farewell', 'order', 'categories')
                         else None,
    }
    if side_conversation:
        for key in ('focused_ids', 'offered_unranked', 'guidance', 'pending_question', 'retry_message'):
            updated[key] = state.get(key, updated[key])
    ChatHistory.objects.create(user=user,message=message,response=result['response'],
                               context_used={'source': 'general_conversation' if side_conversation else 'live_catalog_graph',
                                             'product_ids':[p['id'] for p in suggestions]})
    logger.info('buyer_chat completed elapsed=%.3f cards=%s',time.monotonic()-started,len(suggestions))
    return {'response':result['response'],'suggestions':suggestions,
            'quick_replies':result.get('quick_replies', [])}, updated
