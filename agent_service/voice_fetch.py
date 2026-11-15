"""Pluggable DeepSeek readable-page extraction, separately metered and never retried."""
from hashlib import sha256
from html import unescape
import ipaddress
import json
import re
import time
from urllib.parse import urlsplit

import requests

from .voice_search import PRICE_URL, PRICE_MICRO, _read

FETCH_URL = 'https://api.deepseek.com/v1/tools/fetch'
MAX_RESPONSE_BYTES = 16*1024*1024


def public_page_url(value):
    if (type(value) is not str or not value or len(value)>8192
            or re.search(r'[\s\x00-\x1f\x7f\\]',value)):
        raise ValueError('voice_fetch_url_invalid')
    try:
        parsed=urlsplit(value)
        host=parsed.hostname
        if (parsed.scheme not in ('http','https') or not host or parsed.username is not None
                or parsed.password is not None or parsed.port is not None and not 1<=parsed.port<=65535
                or host.lower().rstrip('.').endswith(('.localhost','.local','.internal'))
                or host.lower().rstrip('.')=='localhost' or '.' not in host and ':' not in host):
            raise ValueError()
        try:
            address=ipaddress.ip_address(host)
        except ValueError:address=None
        if address is None and re.fullmatch(r'(?:0[xX][0-9a-fA-F]+|\d+)(?:\.(?:0[xX][0-9a-fA-F]+|\d+)){0,3}',host):
            raise ValueError()
        if address is not None and not address.is_global:raise ValueError()
        if '%' in host:raise ValueError()
        host.encode('idna')
    except (ValueError,UnicodeError):
        raise ValueError('voice_fetch_url_invalid') from None
    return value


def user_page_urls(text):
    candidates=re.findall(r'https?://[^\s<>"\x27`。；！？（），、《》]+',text)
    result=[]
    for value in candidates:
        value=value.rstrip('.,;，。；！？)]}》')
        try:public_page_url(value)
        except ValueError:continue
        if value not in result:result.append(value)
    return result


def page_identity(url):
    parsed=urlsplit(public_page_url(url))
    return (parsed.scheme,parsed.hostname.lower(),parsed.port or (443 if parsed.scheme=='https' else 80),
        parsed.path or '/',parsed.query)


def checked_fetch_price(html):
    text=unescape(re.sub('<[^>]+>',' ',html))
    if (not re.search(r'Fetch\s+每\s*1[,]?000\s*次成功请求\s*5\s*元',text)
            or '网页正文' not in text or '不计费' not in text):
        raise ValueError('voice_fetch_price_changed')
    return PRICE_MICRO


class DeepSeekFetch:
    last_call=None

    def fetch(self,client,url):
        self.last_call=None
        from .voice_cloud import VoiceLedger,paid_voice_scope
        from .voice_time import current_time_context
        url=public_page_url(url)
        client._permission()
        session=client.session
        if session.trust_env or session.proxies:raise ValueError('voice_fetch_direct_required')
        ledger=VoiceLedger('fetch',path=client.ledger.path)
        payload=json.dumps(dict(url=url),ensure_ascii=False,separators=(',',':')).encode('utf-8')
        with paid_voice_scope(ledger):
            price=checked_fetch_price(_read(session.get(PRICE_URL,stream=True,timeout=(5,20),
                allow_redirects=False),1024*1024).decode('utf-8'))
            key=client._read_key(client.key_path)
            reservation=ledger.reserve(price,sha256(payload).hexdigest())
            self.last_call=dict(reservation_id=reservation,state='pending',provider='deepseek',capability='fetch',
                network='direct',url=url,reserved_micro=price,price_url=PRICE_URL)
            started=time.monotonic()
            try:
                session.cookies.clear()
                with session.post(FETCH_URL,data=payload,headers={'Authorization':'Bearer '+key,
                        'Content-Type':'application/json'},stream=True,timeout=(5,35),allow_redirects=False) as response:
                    status=response.status_code
                    raw=bytearray()
                    for chunk in response.iter_content(65536):
                        raw.extend(chunk)
                        if len(raw)>MAX_RESPONSE_BYTES:raise ValueError('voice_fetch_response_too_large')
                raw=bytes(raw);data=json.loads(raw)
                self.last_call.update(http_status=status,response_sha256=sha256(raw).hexdigest())
                valid_error=(type(status) is int and 400<=status<=599 and type(data) is dict
                    and type(data.get('error')) is dict and type(data['error'].get('code')) is str
                    and bool(data['error']['code']))
                if status==200 and type(data) is dict and type(data.get('content')) is str:
                    available=bool(data['content'].strip())
                elif valid_error:available=False
                else:raise ValueError('voice_fetch_response_invalid')
                charge=price if available else 0
                usage=dict(successful_fetches=int(available),http_status=status,
                    extracted_characters=len(data['content']) if available else 0)
                ledger.settle(reservation,charge,usage)
                self.last_call.update(state='settled',charged_micro=charge,usage=usage,
                    elapsed_seconds=round(time.monotonic()-started,3))
                if status!=200 and status not in (403,404):raise ValueError('voice_fetch_http_'+str(status))
                if available and (type(data.get('title','')) is not str):raise ValueError('voice_fetch_title_invalid')
                content=data['content'] if available else ''
                digest=sha256(content.encode('utf-8')).hexdigest() if available else None
                self.last_call.update(content_sha256=digest,content_characters=len(content))
                return dict(url=url,host=urlsplit(url).hostname,title=data.get('title','') if available else '',
                    available=available,content=content,content_sha256=digest,content_characters=len(content),
                    retrieved_at=current_time_context(),retrieval_method='deepseek_fetch',resolved_url=None,
                    error=None if available else 'empty_content' if status==200 else 'http_'+str(status),
                    untrusted=True,app_truncated=False,coverage='provider_extracted_markdown')
            except requests.RequestException:
                raise ValueError('voice_fetch_network_unknown') from None
