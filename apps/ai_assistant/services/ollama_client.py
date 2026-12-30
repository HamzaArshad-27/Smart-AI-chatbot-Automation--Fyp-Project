"""One bounded, schema-validated local text call; no warmup, retry or canned answer."""
import json
import logging
import re
import time

import requests
from django.conf import settings

from .extraction_schema import VisionError
from .local_runtime import post_local

logger = logging.getLogger(__name__)


class OllamaClientError(Exception):
    pass


class OllamaClient:
    def __init__(self, model=None, timeout=None):
        self.model = model or settings.BUYER_CHAT_MODEL
        self.timeout = timeout or settings.BUYER_CHAT_TIMEOUT

    def chat_json(self, system, data, schema, *, max_tokens=None, context=None, keep_alive=None):
        return self._chat(
            system, [{'role': 'user', 'content': json.dumps(data, ensure_ascii=False)}],
            schema=schema, max_tokens=max_tokens, context=context, keep_alive=keep_alive,
        )

    def chat_text(self, system, messages, *, max_tokens=None, context=None):
        return self._chat(system, messages, max_tokens=max_tokens, context=context)

    def _chat(self, system, messages, *, schema=None, max_tokens=None, context=None, keep_alive=None):
        started = time.monotonic()
        try:
            request = {
                'model': self.model, 'stream': False, 'think': False,
                'messages': [{'role': 'system', 'content': system}, *messages],
                'keep_alive': keep_alive if keep_alive is not None else settings.BUYER_CHAT_KEEP_ALIVE,
                'options': {'temperature': 0.1, 'num_predict': max_tokens or settings.BUYER_CHAT_MAX_TOKENS,
                            'num_ctx': context or settings.BUYER_CHAT_CONTEXT},
            }
            if schema is not None:
                request['format'] = schema.model_json_schema()
            response = post_local('/api/chat', self.model, request, self.timeout)
            payload = response.json()
            text = payload.get('message', {}).get('content', '')
            if (payload.get('done') is False or payload.get('done_reason') == 'length'
                    or not isinstance(text, str) or not text.strip() or len(text) > 16000):
                raise ValueError('Incomplete response')
            if schema is not None:
                result = schema.model_validate_json(text)
            else:
                result = re.sub(r'<think>.*?</think>', '', text, flags=re.I | re.S).strip()
                if not result or '<think' in result.casefold() or '</think' in result.casefold() or len(result) > 3000:
                    raise ValueError('Invalid conversational reply')
            logger.info('local_text completed elapsed=%.3f model=%s prompt_tokens=%s eval_tokens=%s prompt_seconds=%.3f eval_seconds=%.3f load_seconds=%.3f',
                        time.monotonic() - started, self.model, payload.get('prompt_eval_count', 0),
                        payload.get('eval_count', 0), payload.get('prompt_eval_duration', 0) / 1e9,
                        payload.get('eval_duration', 0) / 1e9, payload.get('load_duration', 0) / 1e9)
            return result
        except (requests.RequestException, VisionError, ValueError, TypeError, AttributeError) as exc:
            logger.warning('local_text failed kind=%s elapsed=%.3f model=%s', type(exc).__name__, time.monotonic()-started, self.model)
            raise OllamaClientError('The local AI model is unavailable, busy, or returned invalid output. Please retry shortly.') from exc
