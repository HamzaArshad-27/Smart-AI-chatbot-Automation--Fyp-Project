"""Bound local inference and prevent proxy, redirect and remote-model escape."""
import ipaddress
import json
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from contextlib import contextmanager
from contextvars import ContextVar
from functools import lru_cache
from urllib.parse import urlsplit

import requests
from django.conf import settings
from django.core.cache import caches
from django.core.cache.backends.redis import RedisCache

from .extraction_schema import VisionError
from .inference_cache import acquire, release

logger = logging.getLogger(__name__)
_deadline = ContextVar('local_ai_deadline', default=float('inf'))
_inference_id = ContextVar('local_ai_inference_id', default='-')


def inference_id():
    return _inference_id.get()


@contextmanager
def inference_budget(seconds, correlation='-'):
    token = _deadline.set(min(_deadline.get(), time.monotonic() + seconds))
    trace = _inference_id.set(correlation if correlation != '-' else _inference_id.get())
    try:
        yield
    finally:
        _inference_id.reset(trace)
        _deadline.reset(token)


@lru_cache(maxsize=4)
def _executor(kind, limit):
    return ThreadPoolExecutor(max_workers=limit, thread_name_prefix=kind), threading.BoundedSemaphore(limit)


def run_bounded(kind, limit, seconds, operation, *, admission=0):
    deadline = min(_deadline.get(), time.monotonic() + seconds)
    pool, gate = _executor(kind, max(1, limit))
    started = time.monotonic()
    if not gate.acquire(timeout=max(0, min(admission, deadline - started))):
        raise VisionError('Local AI is busy. Retry shortly or enter the details manually.')
    correlation = _inference_id.get()
    def guarded():
        _remaining(deadline)
        return operation(deadline, correlation)

    try:
        task = pool.submit(guarded)
    except BaseException:
        gate.release()
        raise
    task.add_done_callback(lambda future: gate.release())
    logger.info('local_ai admission id=%s kind=%s elapsed=%.3f', correlation, kind, time.monotonic() - started)
    try:
        return task.result(timeout=_remaining(deadline))
    except TimeoutError as exc:
        raise VisionError('Local AI reached its time limit. Retry or enter the details manually.') from exc


def _remaining(deadline):
    left = deadline - time.monotonic()
    if left <= 0:
        raise VisionError('Local AI reached its time limit. Retry or enter the details manually.')
    return left


def local_endpoint(path, model):
    url = urlsplit(settings.OLLAMA_BASE_URL)
    try:
        local = url.hostname == 'localhost' or ipaddress.ip_address(url.hostname).is_loopback
    except (ValueError, TypeError):
        local = False
    if (not local or url.scheme != 'http' or url.username or url.password
            or url.query or url.fragment or url.path not in ('', '/')
            or not isinstance(model, str) or 'cloud' in model.lower()):
        raise VisionError('Local AI requires a loopback Ollama URL and a locally installed model; cloud inference is disabled.')
    host = '127.0.0.1' if url.hostname == 'localhost' else url.hostname
    if ':' in host:
        host = f'[{host}]'
    port = f':{url.port}' if url.port is not None else ''
    return f'http://{host}{port}{path}'


def post_local(path, model, payload, timeout):
    if path not in ('/api/chat', '/api/generate') or payload.get('model', model) != model:
        raise VisionError('Invalid local inference request.')
    return run_bounded('ollama', settings.LOCAL_AI_MAX_CONCURRENT, timeout,
                       lambda deadline, trace: _post_local(path, model, payload, deadline, trace),
                       admission=settings.LOCAL_AI_QUEUE_TIMEOUT)


def _request(session, endpoint, payload, deadline, limit):
    remaining = _remaining(deadline)
    with session.post(endpoint, json=payload, stream=True, timeout=(min(2, remaining), remaining),
                      allow_redirects=False) as response:
        if 300 <= response.status_code < 400:
            raise VisionError('The local AI server attempted a redirect; the request was stopped.')
        response.raise_for_status()
        data = bytearray()
        for chunk in response.iter_content(chunk_size=8192):
            _remaining(deadline)
            data.extend(chunk)
            if len(data) > limit:
                raise VisionError('The local AI response exceeded its size limit.')
        parsed = json.loads(data)
        if not isinstance(parsed, dict):
            raise VisionError('The local AI response was invalid.')
        return parsed


def check_local_model(session, model, deadline):
    metadata = _request(session, local_endpoint('/api/show', model), {'model': model},
                        min(deadline, time.monotonic() + 10), 1024 * 1024)
    modelfile = metadata.get('modelfile', '')
    remote_source = isinstance(modelfile, str) and any(
        line.lower().startswith(('from http:', 'from https:')) for line in modelfile.splitlines()
    )
    if metadata.get('remote_model') or metadata.get('remote_host') or remote_source:
        raise VisionError('The configured Ollama model is remote. Provision a local model.')
    return metadata


class LocalResponse:
    def __init__(self, data):
        self.data = data

    def json(self):
        return self.data

    def raise_for_status(self):
        pass


def _post_local(path, model, payload, deadline, trace):
    if not isinstance(caches['default'], RedisCache):
        return _generate(path, model, payload, deadline, trace)
    for index in range(max(1, settings.LOCAL_AI_MAX_CONCURRENT)):
        lease = f'local-ai-ollama-slot:{index}'
        token = acquire(lease, int(_remaining(deadline)) + 120)
        if token:
            try:
                return _generate(path, model, payload, deadline, trace)
            finally:
                release(lease, token)
    raise VisionError('Local AI is busy. Retry shortly or enter the details manually.')


def _generate(path, model, payload, deadline, trace):
    endpoint = local_endpoint(path, model)
    with requests.Session() as session:
        session.trust_env = False
        # A local alias can refer to an Ollama cloud model. Inspect it before
        # sending any image bytes or seller text to generation.
        started = time.monotonic()
        metadata = check_local_model(session, model, deadline)
        logger.info('local_ai metadata id=%s elapsed=%.3f', trace, time.monotonic() - started)
        if path == '/api/chat' and metadata.get('capabilities') and 'completion' not in metadata['capabilities']:
            raise VisionError('The configured local model does not support text generation.')
        controls = metadata.get('thinking') or {}
        supported = controls.get('values', []) if isinstance(controls, dict) else []
        if 'images' in payload and payload.get('think') is False and supported and not any(value is False for value in supported):
            raise VisionError('The configured local model requires thinking and cannot return a quick extraction. '
                              'Use a local Instruct model, such as qwen3-vl:4b-instruct, and restart Django.')
        return LocalResponse(_request(session, endpoint, payload, deadline, 256 * 1024))
