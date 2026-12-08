#!/usr/bin/env bash
set -euo pipefail
cd /home/stdadmin/LLM-assistant/tender-ai-platform-v6.2

docker compose exec -T app python - <<'PY' 2>&1 | tee sber-transport-public.log
import base64, gzip, hashlib, json, signal
from urllib.parse import urljoin, urlsplit
from bs4 import BeautifulSoup
from app.sources.sber_purchase import Reader, Stop, VERSION, check_html

def emit(**data):
    print(json.dumps(data, ensure_ascii=False), flush=True)

def timeout(*_):
    raise TimeoutError('public_assets_time_limit')

signal.signal(signal.SIGALRM, timeout)
signal.alarm(180)
card = 'https://utp.sberbank-ast.ru/Transneft/NBT/PurchaseView/5/0/0/4296387'
reader = Reader(card, 'SBR043-2611190008.100256888')
try:
    if VERSION != 'sber-public-purchase-read-20261207-45':
        raise Stop('expected_installed_v45')
    body = reader.get(card)['body']
    check_html(body)
    soup = BeautifulSoup(body, 'html.parser')
    tag = soup.find('a-form', attrs={'ref': 'form'})
    if tag is None:
        raise Stop('public_form_not_observed')
    keys = ('ref', ':window-code', ':action-code', ':action-type',
            'action-type', ':parm', 'parm', ':options', ':document-schema')
    emit(check='sber_transport_start', version=VERSION, read_only=True,
         form={k:tag.get(k) for k in keys if tag.has_attr(k)})
    for path, limit in (('/CoreApl/core.js', 8000000),
                        ('/js/apl/aplFormScript.js', 500000)):
        urls = {urljoin(card, t['src']) for t in soup.select('script[src]')
                if urlsplit(urljoin(card, t['src'])).path == path}
        if len(urls) != 1:
            raise Stop('public_script_link_missing_or_ambiguous')
        url = urls.pop()
        reader.asset_urls.add(url)
        data = reader.get(url, limit=limit)['body']
        if not data.decode('utf-8-sig').strip():
            raise Stop('empty_public_script')
        packed = base64.b64encode(gzip.compress(data, mtime=0)).decode('ascii')
        parts = [packed[i:i+1600] for i in range(0, len(packed), 1600)]
        emit(check='public_asset', path=path, bytes=len(data),
             sha256=hashlib.sha256(data).hexdigest(),
             encoding='gzip+base64', parts=len(parts))
        for index, part in enumerate(parts):
            emit(check='public_asset_part', path=path, index=index, data=part)
    emit(check='sber_transport_complete', status='completed',
         javascript_executed=False, api_posts=0,
         database_updated=False, analysis_started=False)
finally:
    reader.close()
    signal.alarm(0)
PY
