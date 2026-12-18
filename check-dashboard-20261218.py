"""Сверка 18.12.2026 · Tender AI v6.2 · запуск через docker compose exec -T app python -.
Чтение сохранённых данных. Не создаёт заявок и заданий, не меняет фильтры.
"""
import json, re, sys, unicodedata, contextlib, io, logging
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit, parse_qs, unquote
from zoneinfo import ZoneInfo

VERSION = 'dashboard-compare-20261218-1'
# Короткие идентификаторы действительны только на своей площадке.
TARGETS = {
    '3523511': ('fabrikant', 'ОКБМ Африкантов · пруток АМг6 Ø200', 'поставка алюминиевого проката'),
    '1274244': ('tender_pro', 'ИРЗ-Ринкос · АМг6 30×1200×3000', 'алюминиевого проката на срок до 31'),
    '4725039': ('b2b_center', 'ГК ФСК · лист с полимерным покрытием', 'лист оцинкованный с полимерным покрытием'),
    '32616694156': ('rad', 'Завод РЭТО · шина АД31 и зажимы', 'поставка зажимов и шины алюминиевой'),
    '32616718727': ('zakupki_gov_ru', 'ИНМЭ РАН · конструкционный профиль', 'конструкционного алюминиевого профиля'),
    '0373200001226001032': ('zakupki_gov_ru', 'ГКБ Давыдовского · рифлёный лист', 'рифленый алюминиевый лист'),
}
RAD='gpmslt19718u80000q4nrfgjl9kragmo'
NATIVE='rad260064046'
MSK=ZoneInfo('Europe/Moscow')
MAIN='Подходящие'
MAN='Выбраны вручную к закупке'
REV='Требуют уточнения'
def text(x,n=150):
    s=' '.join(''.join(' ' if unicodedata.category(c).startswith('C') else c for c in str(x or '')).split())
    s=re.sub(r'https?://\S+|\S+@\S+','[…] ',s,flags=re.I)
    return s[:n]
def norm(x):
    return ' '.join(re.findall(r'[а-яa-z0-9]+',str(x or '').lower().replace('ё','е')))
def val(v):return getattr(v,'value',v)
def stamp(t):
    if not t:return None
    if isinstance(t,datetime):
        if t.tzinfo is None:t=t.replace(tzinfo=timezone.utc)
        return t.astimezone(MSK).strftime('%d.%m.%Y %H:%M')
    try:
        d=datetime.fromisoformat(str(t).replace('Z','+00:00'))
        if d.tzinfo:return stamp(d)
    except ValueError:pass
    return text(t,34)
def key(r):
    return str(r.get('source') or ''),str(r.get('external_id') or r.get('id') or '')
def identity(r):
    src,num=key(r)
    if src=='tender_pro_public':src='tender_pro'
    found=set()
    def match(x):
        z=str(x or '').strip().lower()
        if src=='rad' and z in (RAD,NATIVE):found.add('32616694156')
        for ref,(source,_,_) in TARGETS.items():
            if len(ref)>7:
                if z==ref or (src=='b2b_center' and re.fullmatch('l?'+ref+r'-\d+(?:-\d+)*',z)):found.add(ref)
            elif src==source and (z==ref or (source=='b2b_center' and re.fullmatch('l?'+ref+r'-\d+(?:-\d+)*',z))):
                found.add(ref)
    match(num)
    def link(url):
        try:
            u=urlsplit(str(url or ''))
            host=(u.hostname or '').lower()
            path=unquote(u.path).rstrip('/').lower()
            q=parse_qs(u.query)
            if u.scheme not in ('https','http') or u.username or u.password:return
            def domain(v):return host==v or host.endswith('.'+v)
            if domain('fabrikant.ru') and path=='/trades/atom/pricemonitoring' and q.get('id')==['1044359']:found.add('3523511')
            if domain('tender.pro') and path=='/api/tender/1274244/view_public':found.add('1274244')
            if domain('b2b-center.ru') and (path.endswith('/tender-4725039') or path=='/search/number/l4725039-4-12-1'):found.add('4725039')
            if domain('lot-online.ru') and q.get('LotCard.lotEntity')==['LT:'+RAD]:found.add('32616694156')
            if domain('zakupki.gov.ru'):
                for x in q.get('regNumber',[])+q.get('purchaseNumber',[]):
                    if x in TARGETS and len(x)>7:found.add(x)
            if domain('b2b-center.ru'):
                for ref in TARGETS:
                    if len(ref)>7 and path=='/search/number/l'+ref+'-1':found.add(ref)
        except ValueError:pass
    def record(d,level):
        if not isinstance(d,dict):return
        for name in ('external_id','native_number','eis_number','reg_number','regNumber','registry_number','registration_number','purchase_number','purchaseNumber','notice_number','tender_number','procedure_number','number'):
            match(d.get(name))
        for name in ('source_url','eis_url','public_url','url','card_url'):link(d.get(name))
        if level:
            for name in ('raw_payload','search_item','public','detail','card','source_item','metadata'):
                record(d.get(name),level-1)
    record(r,3)
    return found
def hints(r):
    s=norm(r.get('title'))
    return {x for x,(_,_,phrase) in TARGETS.items() if phrase in s and not (x=='3523511' and 'на срок до 31' in s)}

class AuditLog:
    def __init__(self):self.filtered={}
    def info(self,event,**kw):
        if event=='dashboard_tender_filtered':self.filtered[key(kw)]=text(kw.get('reason'),100)
    def exception(self,*args,**kwargs):
        raise RuntimeError('dashboard_data_unavailable')

def run():
    from sqlalchemy import select,func,or_,cast,Text
    from sqlalchemy.orm import sessionmaker
    from app.db import session as ds
    from app.models.database import Tender as T,SourceDiscoveryCache as C,Document,Lot,TenderItem
    from app.reports import active_tenders as dash,review_dashboard as review,manual_analysis as manual
    from app.reports.review_dismissals import is_dismissed
    from app.sources.eis_freshness import eligibility
    from app.sources.connection_status import CATALOG
    from app.core.config import settings
    from app.scoring.selection_policy import material_status,volume_status
    now=datetime.now(timezone.utc)
    events=[];issues=[]
    def log(kind_name,**data):events.append(dict(check=kind_name,**data))
    def warn(place,ex):issues.append(dict(section=place,error=type(ex).__name__))
    def maybe(place,fn):
        try:return fn()
        except Exception as ex:warn(place,ex);return None
    evidence=defaultdict(lambda:defaultdict(dict))
    visible={}
    similar=defaultdict(dict)
    def observe(r,layer,detail):
        k=key(r)
        if not k[0]:return
        ref=identity(r)
        if k[1]:
            for target in tuple(evidence):
                if k in evidence[target]:ref.add(target)
        for x in ref:
            evidence[x][k][layer]=detail
            similar[x].pop(k,None)
        if not ref:
            for x in hints(r):
                if k not in evidence[x] and len(similar[x])<5:
                    similar[x][k]={'source':text(k[0],36),'id':text(k[1],81),'title':text(r.get('title')),'layer':layer}
    log('START',version=VERSION,moscow=stamp(now),references=len(TARGETS),v57_sources_in_catalog='ntstrans' in CATALOG,read_only=True)
    audit=AuditLog()
    with ds.sync_engine.connect() as conn:
        dialect=conn.dialect.name
        if dialect=='postgresql':
            conn=conn.execution_options(isolation_level='REPEATABLE READ')
            conn.exec_driver_sql('SET TRANSACTION READ ONLY')
            conn.exec_driver_sql("SET LOCAL statement_timeout = '60s'")
        elif dialect=='sqlite':
            conn.exec_driver_sql('PRAGMA query_only=ON')
        else:raise RuntimeError('unsupported_db')
        factory=sessionmaker(bind=conn,autoflush=False,expire_on_commit=False,join_transaction_mode='create_savepoint')
        with patch.object(ds,'SyncSessionLocal',factory),patch.object(dash,'SyncSessionLocal',factory),patch.object(review,'SyncSessionLocal',factory),patch.object(dash,'logger',audit):
            main=maybe('dashboard',dash.get_tender_dashboard)
            if main is None:raise RuntimeError('cannot_compare_dashboard')
            with patch.object(dash,'get_tender_dashboard',return_value=main):
                selected=maybe('manual',manual.selected_rows)
                needs=maybe('review',lambda:review.get_review_dashboard()['tenders'])
            primary_keys={key(r) for r in main}
            manual_rows=[r for r in (selected or []) if key(r) not in primary_keys]
            used=primary_keys|{key(r) for r in manual_rows}
            review_rows=[r for r in (needs or []) if key(r) not in used]
            ok=selected is not None and needs is not None
            log('UI_BEFORE_BROWSER_FILTERS',suitable=len(main),manual=None if selected is None else len(manual_rows),
                review=len(review_rows) if ok else None,total_active_label=len(main)+len(review_rows) if ok else None,
                suitable_by_source=dict(Counter(x['source'] for x in main)))
            for kind,rows in ((MAIN,main),(MAN,manual_rows),(REV,review_rows if ok else [])):
                for a in rows:
                    src,num=key(a)
                    info=dict(section=kind,deadline_msk=stamp(a.get('submission_deadline')),title=text(a.get('title')),
                              status=text(a.get('status') or a.get('state'),55),volume_rule=text(a.get('dashboard_eligibility_reason'),85))
                    visible[(src,num)]=info
                    observe(a,'screen',info)
                    log('UI_ROW',source=text(src,45),external_id=text(num,85),**info)
            def database():
                known_keys={k for group in evidence.values() for k in group}
                with factory() as db:
                    # Читаем карточки, не передавая документы, учётные данные и исходные JSON в отчёт.
                    refs=[*TARGETS,NATIVE,RAD,'1044359']
                    words=['алюминиевого проката','конструкционного алюминиевого','зажимов и шины','рифленый алюминиевый','рифлёный алюминиевый','лист оцинкованный с полимерным']
                    if dialect=='postgresql':
                        pat='|'.join(re.escape(x) for x in refs)
                        where=or_(T.external_id.op('~*')(pat),T.source_url.op('~*')(pat),cast(T.raw_payload,Text).op('~*')(pat),
                                  T.title.op('~*')('|'.join(words)),T.external_id.in_([n for _,n in known_keys]))
                    else:where=True
                    cols=(T.source,T.external_id,T.source_url,T.title,T.raw_payload,T.id,T.submission_deadline,T.updated_at,T.status,T.processing_status,T.analysis_done,T.is_active)
                    matches=[]
                    for row in db.execute(select(*cols).where(where).execution_options(yield_per=60)).mappings():
                        d=dict(row)
                        if not identity(d) and key(d) not in known_keys:
                            observe(d,'db',{});continue
                        matches.append(d)
                    for d in matches:
                        src,num=key(d);raw=d['raw_payload'] if isinstance(d['raw_payload'],dict) else {}
                        dismissed=is_dismissed(src,num)
                        end=d['submission_deadline']
                        if end and end.tzinfo is None:end=end.replace(tzinfo=timezone.utc)
                        if not d['is_active']:why='inactive'
                        elif dismissed:why='manually_dismissed'
                        elif end is None:why='deadline_unknown'
                        elif end<=now:why='deadline_expired'
                        else:
                            why=eligibility(src,end,raw,True,now=now)
                            if not why and d['analysis_done'] and d['status'] not in dash.REPORT_STATUSES:why='decision_not_in_report'
                            if not why:why=audit.filtered.get((src,num))
                        docs={str(val(k)):n for k,n in db.execute(select(Document.ocr_status,func.count()).where(Document.tender_id==d['id']).group_by(Document.ocr_status))}
                        positions=[]
                        for it in db.scalars(select(TenderItem).join(Lot,TenderItem.lot_id==Lot.id).where(Lot.tender_id==d['id'])):
                            positions.append(dict(name=it.name,product_type=it.product_type,alloy=it.alloy,quantity=it.quantity,unit=it.unit,mass_kg=it.mass_kg,thickness_mm=it.thickness_mm,coating_type=it.coating_type))
                        origin='items'
                        if not positions:
                            origin='source'
                            positions=[p for p in (raw.get('positions') or []) if isinstance(p,dict)] if isinstance(raw.get('positions'),list) else []
                        reasons=Counter()
                        for p in positions:
                            m=material_status(p);v=volume_status(p)
                            reasons['material_unconfirmed' if m is not True else 'volume_unknown' if v is None else 'volume_ok' if v else 'below_threshold']+=1
                        data=dict(title=text(d['title']),active=d['is_active'],dismissed=dismissed,deadline_msk=stamp(end),
                           changed_msk=stamp(d['updated_at']),status=val(d['status']),processing=val(d['processing_status']),analysis_done=d['analysis_done'],
                           exclusion=why or ('on_dashboard' if (src,num) in primary_keys else 'requires_review'),
                           documents=docs,position_origin=origin,position_checks=dict(reasons))
                        observe(d,'db',data)
                        for by_id in evidence.values():
                            if (src,num) in by_id:by_id[(src,num)]['db']=data
            maybe('db',database)
            def cache():
                with factory() as db:
                    for c in db.scalars(select(C).where(C.external_id.in_([*TARGETS,RAD,NATIVE.upper()]))):
                        observe(dict(source=c.source,external_id=c.external_id),'discovery_cache',
                                dict(decision=text(c.decision,55),seen_msk=stamp(c.last_seen_at)))
            maybe('discovery_cache',cache)
        conn.rollback()
    root=Path(settings.storage_path)
    interesting={'b2b_center','tender_pro','tender_pro_public','fabrikant','zakupki_gov_ru','rad','roseltorg'}
    def snapshots():
        for folder in ('marketplace_primary','marketplace_review','source_runs'):
            base=root/folder
            if not base.is_dir():
                log('REPORT_FOLDER_ABSENT',name=folder);continue
            files=sorted(base.glob('*.json'),key=lambda f:f.stat().st_mtime,reverse=True)
            if folder=='marketplace_review' and len(files)>500:
                log('REVIEW_SCOPE',checked=500,total=len(files));files=files[:500]
            for path in files:
                try:
                    if path.is_symlink() or path.stat().st_size>24000000:raise ValueError('limit')
                    item=json.loads(path.read_text(encoding='utf-8'))
                    if not isinstance(item,dict):raise ValueError('shape')
                    src=str(item.get('source') or path.stem)
                    if src=='tender_pro_public':src='tender_pro'
                    when=stamp(item.get('checked_at') or item.get('recorded_at'))
                    if folder=='marketplace_review':
                        observe(item,'review_file',dict(saved_msk=stamp(datetime.fromtimestamp(path.stat().st_mtime,timezone.utc)),title=text(item.get('title'))))
                        continue
                    if src in interesting:
                        log('SOURCE_SNAPSHOT',source=text(src,44),store=folder,at_msk=when,status=text(item.get('status'),70),
                            errors=len(item.get('errors') or []) if 'errors' in item else item.get('error_count'))
                    for f in ('items','candidates','material_review_candidates','items_requiring_deadline_confirmation'):
                        for row in item.get(f) or []:
                            if isinstance(row,dict):
                                row_src=row.get('source') or src
                                observe({**row,'source':'tender_pro' if row_src=='tender_pro_public' else row_src},'report_'+f,dict(at_msk=when,title=text(row.get('title')),deadline_msk=stamp(row.get('submission_deadline'))))
                except Exception as ex:warn(folder,ex)
    maybe('snapshots',snapshots)
    exact=0
    for ref,(src,title,_) in TARGETS.items():
        rows=[]
        for (s,n),details in sorted(evidence[ref].items()):
            if (s,n) in visible:details['screen']=visible[s,n]
            rows.append(dict(source=text(s,45),external_id=text(n,85),**details))
        exact+=bool(rows)
        log('COMPARE',reference=ref,label=title,expected_source=src,
            result='matched' if rows else ('unresolved_incomplete' if issues else 'not_found_in_checked_data'),
            matches=rows,similar_title_only=list(similar[ref].values()))
    if issues:log('LIMITS',issues=issues[:12],errors=len(issues))
    log('COMPARE_INCOMPLETE' if issues else 'COMPARE_COMPLETE',references=6,matched=exact,
        suitable_matches=sum(any(x.get('screen',{}).get('section')==MAIN for x in v.values()) for v in evidence.values()))
    return events,bool(issues)

if __name__=='__main__':
    logging.disable(logging.CRITICAL)
    try:
        with contextlib.redirect_stdout(io.StringIO()),contextlib.redirect_stderr(io.StringIO()):
            result,partial=run()
    except Exception as exc:
        print(json.dumps(dict(check='COMPARE_FAILED',error_type=type(exc).__name__,hint='check container version, database and dashboard'),ensure_ascii=False),flush=True)
        raise SystemExit(2) from None
    for event in result:print(json.dumps(event,ensure_ascii=False,default=str),flush=True)
    if partial:raise SystemExit(3)
