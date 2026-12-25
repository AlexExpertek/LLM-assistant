"""Tender AI v6.2 / installed v65. Read-only diagnostics in the app container.
Does not deploy, change records, download attachments, call the LLM or enqueue work.
Run from the project directory: docker compose exec -T app python -B -u - < check-tender-flow-v66.py
"""
import copy
import hashlib
import json
import re
import time
import unicodedata
from collections import Counter, defaultdict
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from urllib.parse import urljoin, urlsplit, parse_qsl, unquote
from pathlib import Path
from zoneinfo import ZoneInfo

from sqlalchemy import select, text as sql, func, case, and_
from app.sources import tenderplan_nine as nine
from app.core.config import settings
from app.db.session import SyncSessionLocal
from app.models.database import Tender, ProcessingStatus
from app.reports.review_dismissals import is_dismissed

UTC=timezone.utc
MSK=ZoneInfo('Europe/Moscow')
NUM='663979772'
VERSION='flow-inspect-20261225-66'
SOURCE='metal_it'
def now():return datetime.now(UTC)
def msk(value):
    if value is None:return None
    if isinstance(value,str):
        try:value=datetime.fromisoformat(value.replace('Z','+00:00'))
        except ValueError:return None
    if not value.tzinfo:value=value.replace(tzinfo=UTC)
    return value.astimezone(MSK).strftime('%d.%m.%Y %H:%M')

def report(tag,**fields):
    print(json.dumps(dict(check='V66_'+tag,**fields),ensure_ascii=False,default=str,allow_nan=False),flush=True)
def short(value,n=112):
    s=' '.join(unicodedata.normalize('NFC',str(value or '')).split())
    s=re.sub(r'(?:https?://|www\.|[\w.+-]+@)\S+|\+?[78](?:[() .-]*\d){10}\b|\b\d{10,}\b','[…] ',s,flags=re.I)
    return re.sub(r'[\x00-\x1f\x7f\u202a-\u202e\u2066-\u2069]','',s)[:n]
def reason(exc):
    resp=getattr(exc,'response',None)
    if resp is not None and isinstance(getattr(resp,'status_code',None),int):return 'http_'+str(resp.status_code)
    code=str(exc).partition(':')[0].strip()
    if re.fullmatch(r'(?:GPB|EXTRACTION|V66|METAL_IT|REPLAY)_[A-Z0-9_]{1,82}',code):return code
    if re.fullmatch(r'(?:http_\d{3}|access_challenge|tender_[a-z_]{1,36}|purchase_type_not_confirmed)',code):return code
    return nine.failure(exc)
def identity(value):return ' '.join(str(value or '').casefold().split())
def digest(text):return hashlib.sha256(text.encode('utf-8')).hexdigest()

def readonly(db):
    db.autoflush=False
    if db.get_bind().dialect.name=='postgresql':
        db.execute(sql('SET TRANSACTION READ ONLY'))
        db.execute(sql("SET LOCAL statement_timeout = '30s'"))
    elif db.get_bind().dialect.name=='sqlite':db.execute(sql('PRAGMA query_only=ON'))
    else:raise ValueError('V66_UNSUPPORTED_DB')

def backlog():
    # Count only. Active + unexpired is not sufficient to retry a tender.
    p=ProcessingStatus
    with SyncSessionLocal() as db:
        readonly(db)
        d=Tender.submission_deadline
        live=and_(Tender.is_active.is_(True),d>now().replace(tzinfo=None))
        query=select(Tender.source,Tender.processing_status,func.count(),
            func.sum(case((live,1),else_=0)),func.max(Tender.updated_at)).where(
            Tender.processing_status.in_([p.DOCUMENTS_PENDING,p.DOCUMENTS_READY,p.ANALYZING]),
            Tender.analysis_done.is_(False)).group_by(Tender.source,Tender.processing_status)
        data=[dict(source=src,stage=stage.value,count=count,active_with_future_deadline=int(active or 0),
            last_update_msk=msk(changed)) for src,stage,count,active,changed in db.execute(query)]
    report('WAITING',groups=sorted(data,key=lambda x:(-x['count'],x['source']))[:25],
           total=sum(r['count'] for r in data),active_with_future_deadline=sum(r['active_with_future_deadline'] for r in data),
           queue_inspected=False,submitted=0)

def required_chunks(text,data):
    from app.llm import extraction as ex
    from app.llm.large_input import SMALL_LIMIT,split_large
    if data.get('state')!='failed' or not str(data.get('error','')).startswith('EXTRACTION_POSITION_CONFLICT:'):
        raise ValueError('V66_OTHER_ANALYSIS_RESULT')
    if digest(text)!=data.get('input_sha256'):raise ValueError('V66_TEXT_CHANGED')
    chunks=split_large(text) if len(text)>SMALL_LIMIT else ex._document_chunks(text,limit=8000)
    responses=data.get('responses')
    if not chunks or not isinstance(responses,list) or data.get('chunk_count')!=len(chunks) or len(responses)!=len(chunks):
        raise ValueError('V66_INCOMPLETE_FRAGMENTS')
    result=[]
    for i,(chunk,r) in enumerate(zip(chunks,responses)):
        if not isinstance(r,dict) or i!=r.get('chunk_index') or digest(chunk)!=r.get('chunk_sha256'):
            raise ValueError('V66_FRAGMENT_CHANGED')
        parsed=ex.TenderMultiExtractionResult.model_validate(r['result'])
        result.append(ex._normalize_extraction(parsed,text))
    return chunks,result

def numeric(value):
    s=str(value or '').strip()
    if re.fullmatch(r'[+-]?\d+(?:[.,]\d+)?',s):
        try:return Decimal(s.replace(',','.'))
        except InvalidOperation:pass
    return None
def compact_field(value):
    if value is None:return None
    v=numeric(value)
    return v if v is not None else identity(value) or None

def source_pos(rows):
    from app.scoring.selection_policy import qualifies
    return [dict(row=i,name=short(r.get('name')),quantity=short(r.get('quantity'),24),
        unit=short(r.get('unit'),16),mass_kg=short(r.get('mass_kg'),24),passes_current_rule=bool(qualifies(r)))
        for i,r in enumerate(rows[:12],1)]

def diagnostics(text,chunks,results,rows):
    from app.llm import extraction as ex
    groups=defaultdict(list)
    for i,batch in enumerate(results):
        for pos in batch.positions:
            groups[(str(pos.lot_number or '1'),pos.position_number)].append((i,pos))
    groups_seen=Counter()
    examples=[]
    for (lot,position),variants in groups.items():
        if len(variants)<2:continue
        fields=[]
        for f in type(variants[0][1]).model_fields:
            if f in ('lot_number','position_number'):continue
            values={compact_field(getattr(pos,f).value) for _,pos in variants}-{None}
            if len(values)>1:fields.append(f)
        if not fields:continue
        groups_seen.update(fields)
        if len(examples)>=6:continue
        evidence=[];links=[]
        for i,pos in variants[:8]:
            field=pos.product_name
            name=identity(field.value)
            orig=identity(field.raw_quote)
            hits=[n for n,r in enumerate(rows,1) if name and name==identity(r.get('name'))]
            quotes=[n for n,r in enumerate(rows,1) if orig and orig==identity(r.get('name')) and orig in identity(chunks[i])]
            links.append(hits[0] if len(hits)==1 else None)
            evidence.append(dict(fragment=i+1,product_name=short(field.value),name_rows=hits[:5],
                quoted_rows=quotes[:5],literal_quote_in_fragment=bool(orig and orig in identity(chunks[i])),
                name_in_fragment=bool(name and name in identity(chunks[i])),
                alloy=short(pos.alloy.value,18),quantity=short(pos.quantity.value,20),
                unit=short(pos.unit.value,12),mass_kg=short(pos.mass_kg.value,20)))
        shape='unresolved'
        if len(links)==len(variants) and None not in links:
            shape='distinct_source_rows_same_number' if len(set(links))>1 else 'same_source_row'
        examples.append(dict(lot=short(lot,20),position=position,fields=fields,variants=len(variants),
                             evidence=evidence,observation=shape))
    try:
        ex._merge_extractions(copy.deepcopy(results));outcome='merge_completed_in_memory'
    except ValueError as exc:outcome=reason(exc)
    return dict(groups=len(groups),conflict_fields=dict(groups_seen),examples=examples,merge_result=outcome)

def inspect_snapshot(t,docs,rows):
    from app.workers.selected_repair import snapshot_input,snapshot_failure
    from app.llm import validated_replay as replay
    from app.llm.position_reconcile import reconcile
    text=snapshot_input(t,docs)
    if not text or len(text)>8000000:raise ValueError('V66_INPUT_UNAVAILABLE_OR_LIMIT')
    evidence=snapshot_failure(t,docs,settings.storage_path)
    if not evidence:raise ValueError('V66_EXACT_SNAPSHOT_NOT_FOUND')
    saved,_=replay._read(settings.storage_path,evidence['snapshot'])
    chunks,batches=required_chunks(text,saved)
    aligned,mapping=reconcile(copy.deepcopy(batches),text)
    try:
        replay.validate_saved(t,docs,settings.storage_path)
        replay_result='validated_in_memory_only'
    except Exception as exc:replay_result=reason(exc)
    detail=diagnostics(text,chunks,aligned,rows)
    report('METAL_CONFLICT',number=NUM,exact_input=True,fragments=len(chunks),mapping_count=len(mapping),
        saved_mapping_count=len(saved.get('source_position_mapping') or []),
        stored_public_rows=len(rows),replay_check=replay_result,**detail)

def metal():
    from app.sources.metal_it import renewal,adapter
    if is_dismissed(SOURCE,NUM):
        report('METAL',number=NUM,state='dismissed');return 'dismissed'
    with SyncSessionLocal() as db:
        readonly(db)
        t=renewal.find(db,NUM)
        if t is None:raise ValueError('V66_NO_METAL_RECORD')
        raw=t.raw_payload or {};docs=list(t.documents)
        rows=raw.get('positions') or [];url=t.source_url
        failure=(raw.get('analysis_failure') or {}).get('code')
        state=(raw.get('document_quality') or {}).get('state')
        oldend=renewal.utc(t.submission_deadline)
        oldlot=renewal.source_identity(raw,NUM)
        oldtrade=((raw.get('metal_it') or {}).get('public_card') or {})
        adapter.identity(dict(external_id=NUM,source_url=url))
        report('METAL',number=NUM,active=t.is_active,deadline_msk=msk(oldend),documents=len(docs),
               quality=state,analyzed=t.analysis_done,failure=failure,positions=len(rows),
               public_positions=source_pos(rows),positions_truncated=len(rows)>12)
        check_snapshot=not t.analysis_done and failure=='EXTRACTION_POSITION_CONFLICT' and state=='complete'
        db.expunge_all()
    incomplete=[]
    if check_snapshot:
        try:inspect_snapshot(t,docs,rows)
        except Exception as exc:
            incomplete.append('snapshot')
            report('METAL_CONFLICT',number=NUM,error=reason(exc),error_type=type(exc).__name__)
    try:
        fresh=adapter.MetalItAdapter().fetch_by_id(NUM,source_url=url)
        if fresh is None:report('METAL_PUBLIC',number=NUM,state='no_eligible_open_card')
        else:
            latest=fresh.raw_payload;newlot=renewal.source_identity(latest,NUM)
            info=(latest.get('metal_it') or {}).get('public_card')
            newrows=latest.get('positions') or []
            report('METAL_PUBLIC',number=NUM,deadline_msk=msk(fresh.submission_deadline),
               deadline_unchanged=oldend==renewal.utc(fresh.submission_deadline),
               same_single_lot=bool(newlot and oldlot==newlot),rows_unchanged=bool(rows and rows==newrows),
               public_card_unchanged=bool(info and info==oldtrade),positions=len(newrows),listed_files=len(fresh.documents))
    except Exception as exc:
        incomplete.append('public_card');report('METAL_PUBLIC',number=NUM,error=reason(exc))
    return 'partial' if incomplete else 'checked'

def route(url):
    """Describe the link shape without query values, filenames, credentials or unrecognized path segments."""
    try:
        p=urlsplit(url)
        host=p.hostname if p.hostname and re.fullmatch('[a-z0-9.-]{1,88}',p.hostname) else None
        allowed={'file','files','filedownload','getfile','get_file','documents','document','attachment','attachments',
            'download','download_file','api','tender','tenders','procedure','view','public','open','show','notice',
            'login','auth','signin','register','cabinet','vitrina-z','smallpurchases','gzwsp','noticesgrid',
            'zakupki','zakupka','project-work','supply-monitoring','services','procurement','market','purchases',
            'supply-incoming','search','offers','index','index.aspx','purchase','trade','card','request','auction'}
        parts=[a if a in allowed else '{id}' if a.isdigit() else '*' for a in p.path.lower().split('/') if a][:9]
        keys=[k.lower() for k,v in parse_qsl(p.query,keep_blank_values=True,max_num_fields=45)
              if k.lower() in ('file','filename','id','lot','tender_id','document_id','docid','file_id','noticeid','number','tenderid','download','view','purchaseid','page')]
        return dict(host=host,path='/'.join(parts),query=bool(p.query),known_keys=sorted(set(keys)))
    except Exception:return dict(error='invalid_link')

def tp(number):
    from app.reports import public_intake as intake,review_actions as actions
    if is_dismissed('tender_pro',number):return 'dismissed'
    base='https://www.tender.pro/api/tender/'+number+'/view_public'
    doc=intake.public_page(base)
    saved=intake.tp_card(number,read=lambda _:doc)
    if not intake.identity(saved,'card') or saved.get('external_id')!=number:raise ValueError('V66_TP_IDENTITY')
    table=doc.select_one('#tender_docs')
    nodes=table.select('a[href]') if table else []
    links=[]
    for a in nodes[:8]:
        href=a.get('href','')
        u=urljoin(base,href)
        parts=urlsplit(u)
        login=bool(re.search('(?:login|registration|register|authorize|participat|signin|cabinet|auth)',parts.path,re.I))
        name=' '.join(a.stripped_strings)
        ext=Path(name).suffix.lower()
        if ext not in {'.doc','.docx','.txt','.xlsx','.xls','.zip','.7z','.rar','.pdf','.rtf','.csv'}:ext='other'
        links.append(dict(**route(u),extension=ext,host_matches=parts.netloc=='www.tender.pro',
            inline_control=bool(a.get('onclick') or href.startswith(('#','javascript:'))),
            login_or_participation=login,filename_matches=bool(name and name==Path(unquote(parts.path)).name)))
    body=nine.txt(doc,65000)
    try:
        refs=actions._tp_documents(doc,saved)
        verdict='recognized_links_only' if refs else 'no_links'
    except actions.Blocked:verdict='no_document_section' if table is None else 'links_not_accepted'
    report('TP',number=number,stage=saved.get('stage'),deadline_msk=msk(saved.get('submission_deadline')),
        rows_seen=len(saved.get('positions',[])),section=table is not None,controls=len(nodes),links=links,
        explicit_no_files=bool(re.search(r'(?:файлы|документы|приложения)\s*(?:отсутствуют|не прикреплены|не загружены)',body,re.I)),
        access_note=bool(nine.LOGIN.search(body)),verdict=verdict,downloaded=0)
    return verdict

# Public pages only. Keep the host and transport restrictions of the installed adapter.
HALT={'http_401','http_403','http_429','access_challenge'}
PUBLIC_NAV={
    'severstal':('/services/supply-monitoring','/services/supply-incoming'),
    'orenburg_zmo':('/vitrina-z',),
    'kurgan_zmo':('/smallpurchases/gzwsp/noticesgrid',),
    'zhcom':('/materials',),
}
def hints(site,doc,url):
    nav=[];info=[];seen=set()
    for tag in doc.select('a[href]')[:1600]:
        try:
            u=urljoin(url,tag['href']).split('#')[0]
            p=urlsplit(u)
            if u in seen or not p.hostname or p.scheme!='https' or p.username or p.password:continue
            title=nine.txt(tag,160);path=p.path.casefold().rstrip('/')
            expected=path in PUBLIC_NAV.get(site,()) and not p.query and nine.allowed(site,u)
            if expected and u.rstrip('/')!=url.rstrip('/'):nav.append(u)
            category=next((key for key,pat in [
                ('small_purchases',r'малого объ[её]ма|малые закупки|электронный магазин'),
                ('showcase',r'витрин[аы]|реестр закупок|объявленные закупки'),
                ('materials',r'^материалы$|закупки материалов|тендеры на поставку'),
                ('suppliers',r'закупочные процедур|мониторинг закупок|поставщик\w* и подрядчик\w*|потребности в закупках')
              ] if re.search(pat,title,re.I)),None)
            if not expected and not category:continue
            seen.add(u)
            if len(info)<7:info.append(dict(category=category or 'linked_section',**route(u)))
        except (ValueError,TypeError):continue
    return nav,info

def page_profile(site,doc,url):
    forms=[]
    for f in doc.select('form')[:18]:
        if f.select_one('input[type="password"]'):continue
        method=str(f.get('method') or 'GET').upper()
        target=urljoin(url,str(f.get('action') or ''))
        fields=[]
        for t in f.select('input[name]')[:90]:
            if str(t.get('type','text')).lower() not in ('text','search'):continue
            name=t['name']
            if re.fullmatch(r'[a-zA-Z0-9_$.\[\]-]{1,65}',name) and re.search(r'query|search|filter|keyword|title|name|tender|notice|subject|text|^q$',name,re.I):
                fields.append(name)
        if fields or len(f.select('input[type=search]')):forms.append(dict(method=method if method in ('GET','POST') else 'other',action=route(target),fields=fields[:8]))
    grid=doc.select('table,[role=grid],[role=table]')
    body=nine.txt(doc,65000)
    nav,info=hints(site,doc,url)
    return nav,dict(page=route(url),public_forms=forms[:3],
        tables=len(grid),table_rows=len(doc.select('table tbody tr,[role=row]')),
        dynamic_grid=bool(doc.select_one('app-root,[data-role=grid],.k-grid,.dx-datagrid,.ag-root,.ui-jqgrid')),
        purchase_labels=bool(re.search(r'предмет закупки|дата окончания подачи|наименование закупки|реестр извещений',body,re.I)),
        needs_login_notice=bool(nine.LOGIN.search(body)),navigation=info)

TITLE_FIELD=re.compile(r'(?:наименование|предмет|название|краткое наименование)(?: (?:закупки|извещения|тендера|процедуры|договора|лота|торгов|торговой процедуры))?',re.I)
def labeled_titles(doc):
    vals=[]
    for t in doc.select('tr,dt')[:350]:
        if t.name=='dt':
            cells=[t,t.find_next_sibling('dd')]
        else:cells=t.find_all(['th','td'],recursive=False)
        if len(cells)!=2 or not TITLE_FIELD.fullmatch(nine.norm(nine.txt(cells[0],140))):continue
        val=nine.txt(cells[1],360)
        if val:vals.append(val)
    return list(dict.fromkeys(vals))[:5]
def inspect_card(site,doc,url,label,at):
    number=nine.canonical_key(site,url)
    text=nine.txt(doc.find('main') or doc.body or doc,100000)
    match_id=bool(number and re.search(r'(?:номер|идентификатор|id|код|№)\s*(?:закупки|процедуры|извещения|тендера)?\s*:?\s*№?\s*'+re.escape(number)+r'(?![\w-])',text,re.I))
    out=dict(route=route(url),listed_title=short(label,104),public_number_confirmed=match_id if nine.kind(site,url)=='keyed' else None)
    try:
        row,links=nine.detail(site,url,copy.deepcopy(doc),label,at)
        if is_dismissed(site,row['external_id']):return dict(identity_verified=False,reason='dismissed')
        candidate,why=nine.project(row,at)
        out.update(identity_verified=True,deadline_msk=msk(row['submission_deadline']),
             deadline_issue=row.get('deadline_issue'),preliminary=why,possible_review=bool(candidate),
             documents=row['document_state'],controls=len(links),positions=len(row['positions']))
        if candidate:out.update(number=row['external_id'],title=short(row['title']))
        return out
    except Exception as exc:
        out.update(identity_verified=False,reason=reason(exc))
    if site=='etp_rt' or out['reason'] in ('title_mismatch','open_stage_unconfirmed','number_mismatch'):
        comp=nine.norm(nine.link_title(label))
        titles=labeled_titles(doc)
        heading=nine.txt(doc.find('h1'),220)
        end,issue=nine.cutoff(text)
        out.update(heading=short(heading,110),named_fields=[short(v,105) for v in titles[:3]],
            title_in_named_field=any(nine.norm(nine.link_title(v))==comp for v in titles),
            number_in_heading=bool(number and number in heading),deadline_issue=issue,
            explicit_application_stage=bool(re.search(r'при[её]м\s+заявок|подача\s+предложений',text,re.I)),
            deadline_text_labels=list(dict.fromkeys(re.findall(r'(?:дата|окончание|срок|до)[а-яё ]{0,42}(?:при[её]ма|подачи) (?:заявок|предложений)',text,re.I)))[:3])
        if end:out['public_deadline_msk']=msk(end)
        # A heading diagnosis may propose a parser change. It cannot verify a card by itself.
        matches=[v for v in titles if comp and nine.norm(nine.link_title(v))==comp]
        out['matching_title_and_number']=bool(match_id and len(matches)==1)
    return out

def public_register(site):
    if site not in nine.SPEC:raise ValueError('V66_NO_PROFILE')
    reader=nine.Reader(site)
    listings=[];links={};seen=set();errors=[];checks=[];halt=False
    start=nine.SPEC[site][2][0]
    queue=[start]
    if site=='zhcom':queue.append(nine.SPEC[site][2][1])
    elif site=='gns':queue=[nine.SPEC[site][2][1],start]
    max_pages={'etp_rt':2,'severstal':2,'gns':2,'zhcom':3,'kurgan_zmo':1,'orenburg_zmo':2}.get(site,1)
    while queue and len(listings)+len(errors)<max_pages:
        u=queue.pop(0)
        if u.rstrip('/') in seen or not nine.allowed(site,u):continue
        seen.add(u.rstrip('/'))
        try:
            doc,final=reader.page(u)
            seen.add(final.rstrip('/'))
            nav,shape=page_profile(site,doc,final)
            found,steps,_,_=nine.get_links(site,doc,final)
            for key,title in found.items():
                if key not in links or nine.relevant(title):links[key]=title
            listings.append(dict(rows=len(found),**shape))
            if site in ('etp_rt','zhcom'):
                for step in steps:
                    p=urlsplit(step)
                    if site=='etp_rt' and p.path.rstrip('/')=='/search/open' and re.fullmatch(r'(?:page|[a-zA-Z_]+_page)=2',p.query,re.I):queue.append(step)
            queue.extend(nav)
        except Exception as exc:
            code=reason(exc);errors.append(dict(at='list',reason=code))
            if code in HALT:halt=True;break
    # For the supplier portal inspect public navigation only; no repeat of the challenged search.
    # The other three sites are limited to their published registry, never the login redirect.
    max_cards={'etp_rt':4,'zhcom':4,'gns':2}.get(site,0)
    ranked=sorted(links,key=lambda u:(not nine.relevant(links[u]),not nine.possible(links[u])))
    if not any(nine.possible(links[u]) for u in ranked) and len(ranked)>4:
        # Spread control checks across the page, instead of repeating only the first closed entry.
        ranked=[ranked[i] for i in dict.fromkeys([0,len(ranked)-1,len(ranked)//2,len(ranked)//3])]
    for url in ranked:
        if halt or len(checks)>=max_cards or reader.count>=nine.LIMIT:break
        ref=nine.canonical_key(site,url)
        if ref and is_dismissed(site,ref):continue
        try:
            doc,final=reader.page(url,detail=True)
            check=inspect_card(site,doc,final,links[url],now())
            if check.get('number') and is_dismissed(site,check['number']):continue
            checks.append(check)
            if check.get('identity_verified') and check.get('deadline_msk') and not any(nine.possible(links[u]) for u in links):break
        except Exception as exc:
            code=reason(exc);errors.append(dict(at='detail',reason=code))
            checks.append(dict(identity_verified=False,reason=code))
            if code in HALT:halt=True;break
    verified=sum(bool(c['identity_verified']) for c in checks)
    eligible=sum(bool(c.get('possible_review')) for c in checks)
    if halt:state='access_limited'
    elif errors and not listings:state='request_failed'
    elif not max_cards:state='registry_only' if links else 'public_navigation_only'
    elif eligible:state='review_preview'
    elif not links:state='list_unconfirmed'
    elif not verified:state='card_unconfirmed'
    elif not any(c.get('identity_verified') and c.get('deadline_msk') for c in checks):state='time_unconfirmed'
    else:state='control_verified'
    report('SOURCE',source=site,result=state,requests=reader.count,rows=len(links),
        possible_titles=sum(bool(nine.possible(s)) for s in links.values()),pages=listings,
        checked=len(checks),verified=verified,review_preview=eligible,errors=errors,coverage='sample')
    for i,item in enumerate(checks,1):report('CARD',source=site,sample=i,**item)
    return state

def inspect_docx(tid,doc):
    import zipfile
    from app.ocr.equation3 import MAX_OLE
    from app.ocr.word_visual import MAX_XML
    base=Path(settings.storage_path)/'tenders'/str(tid)
    if not doc.storage_uri or not doc.file_hash:return dict(state='manifest_missing')
    path=Path(doc.storage_uri)
    if (base.is_symlink() or base.parent.is_symlink() or path.is_symlink()
        or not path.resolve().is_relative_to(base.resolve()) or not path.is_file()):
        return dict(state='outside_tender_or_missing')
    if not 0<path.stat().st_size<=20*1024*1024:return dict(state='file_limit')
    data=path.read_bytes()
    if hashlib.sha256(data).hexdigest()!=doc.file_hash:return dict(state='hash_changed')
    import io
    if not zipfile.is_zipfile(io.BytesIO(data)):return dict(state='not_zip_package')
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        items=archive.infolist()
        if len(items)>3000 or len(set(archive.namelist()))!=len(items):return dict(state='package_unconfirmed')
        embedded=[i for i in items if i.filename.startswith('word/embeddings/') and not i.is_dir()]
        docinfo=archive.getinfo('word/document.xml')
        info=dict(state='verified_file_metadata',bytes=len(data),xml_bytes=docinfo.file_size,package_parts=len(items),
             media=sum(i.filename.startswith('word/media/') and not i.is_dir() for i in items),
             embedded_objects=len(embedded),over_ole_limit=sum(i.file_size>MAX_OLE for i in embedded),
             embedded_sizes=[i.file_size for i in embedded[:8]],macro_present='word/vbaProject.bin' in archive.namelist())
        # Inspect only the main XML. Never unpack files, launch Office, activate OLE or rerun OCR.
        if not docinfo.flag_bits&1 and 0<docinfo.file_size<=MAX_XML:
            body=archive.read(docinfo)
            info.update(tables=len(re.findall(rb'<w:tbl(?:\s|>)',body)),paragraphs=len(re.findall(rb'<w:p(?:\s|>)',body)),
                 equations=body.count(b'Equation.3'),manual_breaks=body.count(b'w:type="page"'),
                 ole_tags=len(re.findall(rb'<o:OLEObject(?:\s|>)',body)))
        return info

def word_status(source,number):
    from app.scoring.product_scope import item_in_scope
    from app.reports.public_intake import db_price
    from app.ocr.word_visual import CONVERT_TIMEOUT
    if is_dismissed(source,number):return 'dismissed'
    with SyncSessionLocal() as db:
        readonly(db)
        tender=db.execute(select(Tender).where(Tender.source==source,Tender.external_id==number)).scalar_one_or_none()
        if not tender:return 'absent'
        raw=tender.raw_payload or {}
        scope=bool(item_in_scope({'title':tender.title,'raw_payload':raw}))
        price=bool(db_price(tender))
        docs=list(tender.documents);db.expunge_all()
    quality=raw.get('document_quality') or {}
    by_id={str(d.id):d for d in docs}
    files=[]
    for row in (quality.get('documents') or []):
        if not isinstance(row,dict) or row.get('status') not in ('failed','low_confidence'):continue
        d=by_id.get(str(row.get('document_id')))
        codes=sorted(set(re.findall(r'\b(?:word|unsupported|ocr|pdf)_[a-z0-9_]{2,70}\b',str(row.get('error') or '').lower())))[:6]
        info=dict(codes=codes,status=row.get('status'),document_matched=d is not None)
        if d is not None and str(d.filename).casefold().endswith('.docx'):
            try:info.update(inspect_docx(tender.id,d))
            except Exception as exc:info['metadata_error']=type(exc).__name__
        files.append(info)
        if len(files)==4:break
    report('WORD',source=source,number=number,scope=scope,price_only=price,active=tender.is_active,
           end_msk=msk(tender.submission_deadline),quality=quality.get('state'),conversion_limit_s=CONVERT_TIMEOUT,
           failed_sample=files,render_started=False)
    return 'blocked' if quality.get('state')=='blocked' else 'checked'

def intake_status():
    from app.reports.public_intake import status
    def tag(s):
        return s if isinstance(s,str) and re.fullmatch(r'[a-zA-Z0-9_]{1,70}',s) else 'unclassified'
    for item in status():
        report('SAVED_SEARCH',source=tag(item.get('source')),checked_msk=msk(item.get('at')),
               status=tag(item.get('status')),found=item.get('found') if isinstance(item.get('found'),int) else None,
               errors=[tag(e) for e in (item.get('errors') or [])[:3]] if isinstance(item.get('errors'),list) else [])

def main():
    if nine.VERSION!='public-nine-20261225-65':raise SystemExit('V66_REQUIRES_INSTALLED_V65')
    report('START',version=VERSION,moscow=msk(now()),read_only=True,server_version=nine.VERSION)
    failed=[];summary={};blocked=set()
    def attempt(key,func,*args):
        try:
            result=func(*args)
            if result is not None:summary[key]=result
        except Exception as exc:
            report('ERROR',source=key,error_type=type(exc).__name__,reason=reason(exc))
            failed.append(key)
            if reason(exc) in HALT:blocked.add(key)
    attempt('metal_it',metal)
    attempt('old_pipeline_counts',backlog)
    attempt('saved_intake',intake_status)
    attempt('tektorg',word_status,'tektorg','20665136')
    attempt('rad',word_status,'rad','gpmslt19718u80000q59rcvbdapta2d4')
    for n in ('1274244','1285427'):
        attempt('tender_pro_'+n,tp,n)
        if 'tender_pro_'+n in blocked:break
        if n=='1274244':time.sleep(1.1)
    for site in ('etp_rt','zhcom','gns','orenburg_zmo','kurgan_zmo','severstal','chpt','oilb2b','rb2b'):
        attempt(site,public_register,site)
    report('END',read_only=True,result='diagnostic_partial' if failed or summary.get(SOURCE)=='partial' else 'diagnostic_completed',
           outcomes=summary,failed_checks=failed,db_updates=0,requeued=0,submitted=0,attachments_downloaded=0,llm_calls=0)
    if failed:raise SystemExit(2)

if __name__=='__main__':main()
