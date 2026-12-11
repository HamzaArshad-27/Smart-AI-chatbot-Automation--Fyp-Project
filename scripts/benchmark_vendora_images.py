"""Measure real seller autofill POSTs against a running Vendora without saving a product."""
import argparse
import hashlib
import json
import math
import mimetypes
import os
from pathlib import Path
import statistics
import time
from urllib.parse import urlsplit

import requests


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('images', nargs='+', type=Path)
    parser.add_argument('--base-url', default='http://127.0.0.1:8000')
    parser.add_argument('--count', type=int, default=30)
    parser.add_argument('--scenario', choices=('cold', 'warm-uncached', 'cache-hit', 'ocr'), required=True)
    parser.add_argument('--timeout', type=int, default=70)
    args = parser.parse_args()
    base = urlsplit(args.base_url)
    if base.scheme != 'http' or base.hostname not in ('localhost', '127.0.0.1', '::1'):
        parser.error('Use a loopback Vendora deployment.')
    if args.count < 1:
        parser.error('Use at least one request.')
    session = requests.Session()
    session.trust_env = False
    session.cookies.set('sessionid', os.environ['VENDORA_BENCH_SESSION'])
    csrf = os.environ['VENDORA_BENCH_CSRF']
    session.cookies.set('csrftoken', csrf)
    successes = []
    errors = 0
    timeouts = 0
    for index in range(args.count):
        path = args.images[index % len(args.images)]
        content = path.read_bytes()
        started = time.perf_counter()
        try:
            response = session.post(args.base_url.rstrip('/') + '/products/ai/autofill/',
                                    files={'image': (path.name, content, mimetypes.guess_type(path)[0])},
                                    data={'verify_labels': '1' if args.scenario == 'ocr' else '0'},
                                    headers={'X-CSRFToken': csrf}, timeout=(3, args.timeout), allow_redirects=False)
            result = response.json()
        except (requests.RequestException, ValueError) as exc:
            errors += 1
            timeouts += isinstance(exc, requests.Timeout)
            print(json.dumps({'run': index + 1, 'error': type(exc).__name__}), flush=True)
            continue
        elapsed = time.perf_counter() - started
        successful = response.ok and result.get('identification') == 'single_product' and not result.get('analysis_warnings')
        if successful:
            successes.append(elapsed)
        else:
            errors += 1
            timeouts += 'time limit' in result.get('error', '').lower() or 'timed out' in result.get('error', '').lower()
        print(json.dumps({'run': index + 1, 'digest': hashlib.sha256(content).hexdigest()[:16],
                          'seconds': round(elapsed, 3), 'http': response.status_code,
                          'identification': result.get('identification'), 'success': successful,
                          'fields': list(result.get('fields', {}))}), flush=True)
    ordered = sorted(successes)
    print(json.dumps({'scenario': args.scenario, 'requests': args.count, 'successes': len(ordered),
                      'errors': errors, 'timeouts': timeouts, 'error_rate': errors / args.count,
                      'p50': statistics.median(ordered) if ordered else None,
                      'p95': ordered[math.ceil(len(ordered) * .95) - 1] if ordered else None,
                      'worst': ordered[-1] if ordered else None}), flush=True)


if __name__ == '__main__':
    main()
