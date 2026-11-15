"""Standalone DeepSeek Search adapter with one durable successful-request fee."""
from hashlib import sha256
from html import unescape
import json
import re
import time
from urllib.parse import urlsplit

import requests

PRICE_URL = 'https://api-docs.deepseek.com/zh-cn/guides/search/'
SEARCH_URL = 'https://api.deepseek.com/v1/tools/search'
PRICE_MICRO = 5000


def checked_search_price(html):
    text = unescape(re.sub('<[^>]+>', ' ', html))
    if (not re.search(r'Search\s+每\s*1[,]?000\s*次成功请求\s*5\s*元', text)
            or 'results' not in text or '不计费' not in text):
        raise ValueError('voice_search_price_changed')
    return PRICE_MICRO


def _read(response, limit):
    with response:
        if response.status_code != 200:
            raise ValueError('voice_search_http_'+str(response.status_code))
        out = bytearray()
        for chunk in response.iter_content(65536):
            out.extend(chunk)
            if len(out) > limit:
                raise ValueError('voice_search_response_too_large')
        return bytes(out)


class DeepSeekSearch:
    last_call = None

    def search(self, client, query):
        from .voice_cloud import VoiceLedger, paid_voice_scope
        from .voice_time import current_time_context
        if type(query) is not str or not 1 <= len(query.strip()) <= 128:
            raise ValueError('voice_search_query_invalid')
        client._permission()
        session = client.session
        if session.trust_env or session.proxies:
            raise ValueError('voice_search_direct_required')
        ledger = VoiceLedger('search', path=client.ledger.path)
        payload = json.dumps(dict(query=query.strip(), count=5, need_content=False),
            ensure_ascii=False, separators=(',', ':')).encode('utf-8')
        self.last_call = None
        with paid_voice_scope(ledger):
            price = checked_search_price(_read(session.get(PRICE_URL, stream=True, timeout=(5,20),
                allow_redirects=False), 1024*1024).decode('utf-8'))
            key = client._read_key(client.key_path)
            reservation = ledger.reserve(price, sha256(payload).hexdigest())
            self.last_call = dict(reservation_id=reservation, state='pending', provider='deepseek',
                capability='search', network='direct', reserved_micro=price,
                query=query,
                query_sha256=sha256(query.encode()).hexdigest(), price_url=PRICE_URL)
            started = time.monotonic()
            try:
                session.cookies.clear()
                raw = _read(session.post(SEARCH_URL, data=payload, headers={
                    'Authorization':'Bearer '+key, 'Content-Type':'application/json'},
                    stream=True, timeout=(5,35), allow_redirects=False), 2*1024*1024)
                data = json.loads(raw)
                if type(data) is not dict or type(data.get('results')) is not list:
                    raise ValueError('voice_search_response_invalid')
                results = data['results']
                charge = price if results else 0
                usage = dict(successful_searches=int(bool(results)), result_count=len(results))
                # A billed success remains billed even if its source schema is unusable.
                ledger.settle(reservation, charge, usage)
                self.last_call.update(state='settled', charged_micro=charge, usage=usage,
                    response_sha256=sha256(raw).hexdigest(), elapsed_seconds=round(time.monotonic()-started,3))
                sources = []
                for row in results:
                    if type(row) is not dict or any(type(row.get(k)) is not str for k in ('url','title','summary','snippet')):
                        raise ValueError('voice_search_source_invalid')
                    url = urlsplit(row['url'])
                    if url.scheme not in ('http','https') or not url.hostname or url.username or url.password:
                        raise ValueError('voice_search_source_invalid')
                    sources.append(dict(id=len(sources)+1, url=row['url'], title=row['title'],
                        host=url.hostname, retrieval_method='search_summary',
                        summary=row['summary'], snippet=row['snippet'], published_at=row.get('date')))
                return dict(query=query, retrieved_at=current_time_context(), sources=sources,
                    full_pages_read=False, untrusted=True)
            except requests.RequestException:
                raise ValueError('voice_search_network_unknown') from None
