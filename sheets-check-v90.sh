#!/usr/bin/env bash
# СТД • открытый поиск по листам. v88/v89 • без изменения кода приложения и расписания.
# bash sheets-check-v90.sh [all|boards|local]
set -Eeuo pipefail
umask 077
cd /home/stdadmin/LLM-assistant/tender-ai-platform-v6.2
mode="${1:-all}"
case "$mode" in all|boards|local) ;; *) echo 'Допустимые режимы all, boards, local' >&2; exit 64;; esac
log=$(mktemp "$PWD/sheets-v90-$(date +%Y%m%d-%H%M%S)-XXXXXX.log")
echo "Лог $log"
trap 'echo "Лог $log"' EXIT
docker compose exec -T app python -B -u - "$mode" <<'PY90' 2>&1 | tee "$log"
from app.scoring import selection_policy as p82
import json, re, time, unicodedata
from collections import Counter,defaultdict
from datetime import datetime,timezone,timedelta
from decimal import Decimal,InvalidOperation
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo
from app.reports import coverage75 as cv, dashboard_handoff as h, public_intake as intake
from app.sources import tenderplan_nine as tn
from app.scoring.selection_policy import volume_status, minimum_pieces

from app.scoring import product_scope as sc
from app.scoring.selection_policy import material_status, mass_kg, piece_count
from app.sources.purchase_subject import non_target_position,subject_reason
MSK=ZoneInfo('Europe/Moscow')
Q=tuple(dict.fromkeys(('лист алюминиевый','АМг2М','алюминиевый лист','алюминиевые листы',
    'алюминиевый прокат','листы из алюминиевых сплавов',*sc.rotating82())))
SHEET=re.compile(r'\b(?:лист(?:ов|ы|а|ам|ами|ах|овой|овые|ового)?|sheets?)\b',re.I)
def clean(s,n=600):
    return ' '.join(unicodedata.normalize('NFKC',str(s or '')[:n]).split())
def norm(s):return sc.norm(clean(s,6000))
def metal(text):
    # This audit covers aluminium. The standard dashboard run keeps coated steel.
    head=norm(text)
    return (not sc.subject_block(head) and not sc.STEEL.search(head) and not sc.OTHER.search(head)
        and not non_target_position(head) and not subject_reason(head))
def deadline(r):
    raw=r.get('submission_deadline') or r.get('deadline')
    if isinstance(raw,datetime) and raw.tzinfo is None:return raw.replace(tzinfo=timezone.utc)
    if r.get('deadline_precision') in h.DATE_ONLY:return None
    return h.stamp(raw)
RANK={'POSITION_OK':6,'VOLUME_UNKNOWN':5,'BELOW_THRESHOLD':4,'TEXT_ONLY':3,'TITLE_ONLY':2,'VERIFY_GRADE':1}
def fmt(t):
    if isinstance(t,str):t=h.stamp(t)
    if not isinstance(t,datetime):return None
    return (t if t.tzinfo else t.replace(tzinfo=timezone.utc)).astimezone(MSK).strftime('%d.%m.%Y %H:%M')
def emit(tag,**kw):print(json.dumps(dict(check='SHEETS90_'+tag,**kw),ensure_ascii=False,default=str),flush=True)
def why(exc):
    if isinstance(exc,RuntimeError) and 'PAGINATION_REPEATED' in str(exc):return 'b2b_pagination_repeated'
    if isinstance(exc,cv.SiteLimit):return 'time_limit'
    code=getattr(getattr(exc,'response',None),'status_code',None)
    if isinstance(code,int):return 'http_'+str(code)
    # Avoid logging URLs, secrets, bodies, database values or stack traces.
    if isinstance(exc,ValueError):
        s=str(exc).split(':')[0]
        if re.fullmatch(r'(?:(?:gpb|tmk|b2b|bidzaar|eis|rad|strip|listing|tender|naumen|new_source|card|source|public|tls|registry)_[a-z0-9_]{1,70}|access_challenge|purchase_type_not_confirmed|identity_mismatch|title_changed|unsupported_procurement_host|invalid_tls_context|bad_public_url)',s):return s
    return type(exc).__name__

def blocked(e):
    return bool(re.search('challenge|captcha|http_40[13]|http_429|access_denied|blocked|forbidden|rate_limit',why(e),re.I))

class Audit:
    def __init__(self):
        self.stats=Counter();self.hit={};self.errors=[];self.seen=set();self.views=defaultdict(list)
        self.failed_views=[];self.online={};self.closed=set();self.card_keys=set()
    def issue(self,s,e,**context):
        self.errors.append((s,why(e)))
        emit('ERROR',source=s,error=type(e).__name__,reason=why(e),**context)
    def snapshot(self):
        def section(key):
            if key=='review':
                from app.reports.review_dashboard import get_review_dashboard
                return get_review_dashboard()['tenders']
            if key=='suitable':
                from app.reports.active_tenders import get_tender_dashboard
                return get_tender_dashboard()
            from app.reports.manual_analysis import selected_rows
            return selected_rows()
        for sec in ('suitable','review','manual'):
            try:
                for r in section(sec):
                    self.views[h.key(r)].append(sec)
                    self.record(r,'dashboard')
            except Exception as e:self.failed_views.append(sec);self.issue(sec,e)
    def detail(self,site,r):
        n=str(r['external_id'])
        if site=='tender_pro':return intake.tp_card(n)
        if site=='bidzaar':
            from app.sources import bidzaar as b
            # The adapter normally gates on mass/volume before returning the card.
            # Inspect the same anonymous, version-bound rows without queueing an analysis.
            n=b.identity(n)
            data=b.api(b.API+'/read/'+n+'/main-view')
            if data.get('id')!=n or b.current(data,detail=True)!=h.stamp(r['submission_deadline']):raise ValueError('card_changed')
            info=data['generalInformation']
            if b.plain(info.get('name'))!=r['title']:raise ValueError('title_changed')
            ps=[]
            if data['parameters'].get('positionsEnabled') is True:
                v=b.identity(data['versionInformation']['id'])
                base=b.API+'/read/'+n+'/versions/'+v
                groups=b.api(base+'/groups')
                ps=b.positions_from(b.api(base+'/positions'),groups)
            return dict(r,positions=ps,description=b.plain(info.get('description')))
    def cards(self,site,rows,status):
        from app.scoring.product_scope import subject_block
        unique={};excluded=set();conflicts=set()
        cap={'gpb':32,'b2b_center':48,'bidzaar':14,'tender_pro':32,'zakupki_gov_ru':14}.get(site,8)
        for r in rows:
            n=str(r['external_id']);name=r.get('title') or ''
            if n in unique:
                if any(unique[n].get(k)!=r.get(k) for k in ('source_url','title','submission_deadline')):
                    conflicts.add(n)
                continue
            unique[n]=r
            end=h.stamp(r.get('submission_deadline'))
            if h.is_dismissed(site,n) or subject_block(name) or intake.price_only(site,r) or (end and end<=cv.utc()):
                excluded.add(n)
        pool=[r for n,r in unique.items() if n not in excluded|conflicts]
        for n in sorted(conflicts)[:16]:emit('CONFLICT',source=site,number=n,reason='listing_versions_disagree')
        for row in pool:
            self.record(row,'live_listing')
        pool.sort(key=lambda x:(not (site=='b2b_center' and str(x.get('external_id'))=='4738890'),not bool(sc.target_evidence(x.get('title'))),
                                not bool(SHEET.search(norm(x.get('title')))),
                                not bool(re.search(r'алюмин|прокат',norm(x.get('title'))))))
        status.update(unique=len(unique),candidates=len(pool),card_limit=cap,attempts=0,empty_positions=0,excluded=len(excluded),conflicts=len(conflicts))
        if len(pool)>cap or conflicts:status['state']='partial'
        for r in pool[:cap]:
            n=str(r['external_id'])
            diag=dict(source=site,number=n,title=clean(r.get('title'),140),deadline_msk=fmt(r.get('submission_deadline')))
            status['attempts']+=1
            try:
                time.sleep(.85)
                data=self.detail(site,r)
                if not data or data.get('stage')=='closed':
                    self.closed.add((site,n));emit('CARD',**diag,state='closed');continue
                end=h.stamp(data.get('submission_deadline'))
                if not end or end<=cv.utc():
                    self.closed.add((site,n));emit('CARD',**diag,state='expired_or_unconfirmed');continue
                diag['deadline_msk']=fmt(end)
                status['cards']+=1
                ps=data.get('positions') or []
                if site=='tender_pro':
                    info=data.get('tp_table87') or {}
                    emit('TENDER_PRO',source=site,number=n,table=info,complete=False)
                    if info.get('skipped') or info.get('pagination'):status['state']='partial'
                status['positions']+=len(ps)
                if not ps:
                    status['empty_positions']+=1
                    if site!='zakupki_gov_ru':status['state']='partial'
                if site=='b2b_center' and not data.get('position_list_complete'):status['state']='partial'
                self.record(data,'live_card')
                emit('CARD',**diag,state='rows_read' if ps else 'no_structured_rows',positions=len(ps),
                     aluminium_rows=sum(metal(sc.position_text(p)) and material_status(p) is True for p in ps if isinstance(p,dict)))
            except (cv.SiteLimit,Exception) as e:
                status['card_errors']+=1
                self.issue(site+'_card',e,number=n,stage='positions_or_card')
                if isinstance(e,cv.SiteLimit):status['state']='time_limit';break
                if blocked(e) or why(e)=='access_challenge':break
        status['not_attempted']=len(pool)-status['attempts']
        if status['not_attempted']:status['state']='partial'
    def live(self,site,st):
        rows=[]
        if site in ('tender_pro','gpb','bidzaar'):
            from unittest.mock import patch
            if site=='tender_pro':
                from app.sources.tender_pro import public_probe as tp
                with patch.object(tp,'KEYWORDS',tuple(dict.fromkeys((*Q,'АМг6','АМг2М','алюминиевого проката')))):
                    rep=tp.check_public(persist=False)
                for detail in rep.get('searches',[]):
                    emit('QUERY',source=site,query=detail.get('query'),rows=detail.get('rows_checked'),
                        total=detail.get('total_rows'),candidates=detail.get('purchase_candidates'),skipped=detail.get('skipped'))
                emit('LISTING',source=site,rows=sum(i.get('rows_checked',0) for i in rep.get('searches',[])),
                     candidates=len(rep.get('items') or []),excluded=rep.get('skipped',{}))
            elif site=='gpb':
                from app.marketplace_discovery.primary import gpb_search as gp
                with patch.object(gp,'QUERIES',Q[:2]):rep=gp.search()
            else:
                from app.sources import bidzaar as b
                with patch.object(b,'TERMS',Q[:3]):rep=b._collect()
            rows=rep.get('items') or []
            st.update(queries=len(rep.get('searches',[])),rows=len(rows),listing=rep.get('status'),
                      listing_errors=len(rep.get('errors') or []))
            if (rep.get('errors') or rep.get('status') in ('blocked','partial')
                or rep.get('all_listings_complete') is False or rep.get('listing_complete') is False):st['state']='partial'
            if site=='tender_pro':
                st['candidates_returned']=len(rows)
                st['rows']=sum(i.get('rows_checked',0) for i in rep.get('searches',[]))
                for issue in rep.get('errors') or []:
                    if isinstance(issue,dict):
                        code=cv.code(issue.get('reason'))
                        self.errors.append((site,code))
                        emit('ERROR',source=site,stage='listing',reason=code,query=issue.get('query'))
                if not st['queries'] and rep.get('errors'):st['state']='error'
                if any(isinstance(e,dict) and e.get('reason') in ('access_challenge','access_refused','login_required','blocked_by_captcha') for e in rep.get('errors') or []):return
            st['search_details']=[{k:x[k] for k in ('query','pages','complete','listing_complete','rows_checked') if k in x} for x in rep.get('searches',[]) if isinstance(x,dict)]
            if rep.get('status')=='blocked' or any(isinstance(e,dict) and e.get('reason') in ('access_refused','login_required','blocked_by_captcha') for e in rep.get('errors',[])):return
        elif site=='zakupki_gov_ru':
            from app.sources.public_positions77 import eis_search,tls_problem
            trust='system'
            for q in Q:
                if st['queries']:time.sleep(.9)
                layouts=[];tls=None
                try:
                    try:batch=eis_search(q,layouts,system=(trust=='system'))
                    except Exception as e:
                        tls=tls_problem(e)
                        if trust!='system' or (tls or {}).get('code') not in (19,20,21):raise
                        trust='host_scoped_chain'
                        batch=eis_search(q,layouts)
                except Exception as e:
                    emit('EIS',query=q,trust=trust,tls_code=(tls or {}).get('code'),layouts=layouts,reason=why(e))
                    self.issue(site,e,stage='listing',query=q)
                    st['state']='partial' if st['queries'] else 'error'
                    if blocked(e) or not isinstance(e,ValueError) or tls or why(e) in ('eis_maintenance','eis_missing_html'):break
                    continue
                emit('EIS',query=q,trust=trust,tls_code=(tls or {}).get('code'),layouts=layouts,returned=len(batch))
                st['queries']+=1;st['rows']+=len(batch)
                if (not batch and (not layouts or layouts[-1].get('state')!='explicit_empty')) or len(batch)>=20:st['state']='partial'
                for x in batch:
                    n=str(x.external_id)
                    if x.status=='Подача заявок' and intake.native_eis(n,str(x.source_url)):
                        rows.append(dict(source=site,external_id=n,title=x.title,source_url=str(x.source_url),_item=x))
        elif site=='b2b_center':
            from app.marketplace_discovery.b2b_center import B2BCenterDiscoveryClient
            client=B2BCenterDiscoveryClient(verify=True,timeout=12)
            found=set();rejected=Counter()
            abort=False
            for q in Q:
                for page in range(1,4):
                    if st['queries']:time.sleep(1.2)
                    try:batch=client.search(q,page=page)
                    except Exception as e:
                        self.issue(site,e,stage='listing',query=q,page=page)
                        st['state']='partial' if st['queries'] else 'error'
                        if blocked(e) or why(e)=='access_challenge':
                            st.update(listing_distinct=len(found),excluded_row_reasons=dict(rejected))
                            emit('LISTING',source=site,rows=st['rows'],distinct=len(found),skipped_rows=dict(rejected),stopped='access')
                            return
                        abort='PAGINATION_REPEATED' not in str(e)
                        break
                    st['queries']+=1;st['rows']+=len(batch)
                    first=len(found)
                    for x in batch:
                        found.add(str(x.external_id))
                        r,reason=intake.b2b_decision(x)
                        if reason in ('ready','material_unconfirmed_in_title') and intake.identity(r,'listing'):
                            end=h.stamp(x.deadline)
                            if end and end>cv.utc():
                                rows.append(dict(r,submission_deadline=end.isoformat()));continue
                            reason='expired_or_unconfirmed'
                        rejected[reason]+=1
                    emit('QUERY',source=site,query=q,page=page,rows=len(batch),new_ids=len(found)-first)
                    if len(batch)<20:break
                    if page==3:st['state']='partial'
                if abort:
                    if self.errors and re.search('access|captcha|challenge|http_40[13]|http_429',self.errors[-1][1],re.I):return
                    break
            st.update(listing_distinct=len(found),excluded_row_reasons=dict(rejected))
            emit('LISTING',source=site,rows=st['rows'],distinct=len(found),skipped_rows=dict(rejected))
        else:raise ValueError('unexpected_site')
        if (site=='b2b_center' and not abort and '4738890' not in found
                and not h.is_dismissed(site,'4738890') and cv.utc()<datetime(2027,1,18,7,tzinfo=timezone.utc)):
            # A diagnostic reference only. read_positions must verify number, title, stage,
            # current deadline, source URL and positions again on the public site.
            rows.append(dict(source=site,external_id='4738890',stage='open',
                        source_url='https://www.b2b-center.ru/search/number/l4738890-4-12-1/',
                        title='Алюминиевый прокат',submission_deadline='2027-01-18T07:00:00+00:00'))
            emit('CONTROL',number='4738890',source=site,mode='public_recheck_only')
        self.cards(site,rows,st)


import os,fcntl
_guard_dir=h.root()/'execution_locks'
_guard_dir.mkdir(exist_ok=True,parents=True)
_guard_file=os.open(_guard_dir/'tender85.lock',os.O_CREAT|os.O_WRONLY|os.O_NOFOLLOW,0o600)
try:fcntl.flock(_guard_file,fcntl.LOCK_EX|fcntl.LOCK_NB)
except BlockingIOError:raise SystemExit('На сервере уже запущен поиск.')


from app.sources.connection_status import CATALOG
from app.marketplace_discovery.primary import collector as col
from app.sources import naumen_public as np, new_public_sources as nr, rad_estp_public as rad
from app.marketplace_discovery.primary import roseltorg_search as rt, tektorg_search as tk, metal_it_search as mi
from app.sources import public_positions77 as pp

# Только текущий процесс. Не меняем расписание, файлы и курсоры.
Q=tuple(dict.fromkeys((*Q[:6],'АМг 2М','лист АМг2М','2х1500х3200','2х1500х2800','2х1500х2400','2х1500х2000',*pp.sheet_queries86(),'лист дюралевый','цветной металлопрокат','алюминий','алюминиевого проката')))
p82.FALLBACK_QUERIES=col.FALLBACK_QUERIES=rt.FALLBACK_QUERIES=tk.FALLBACK_QUERIES=mi.FALLBACK_QUERIES=Q[:5]
col.OKPD2_PREFIXES=rt.OKPD2_PREFIXES=()
rad.QUERIES={k:Q[:2] for k in rad.QUERIES}
plan=np.query_plan
def sheets_plan(previous,base):
    _,meta=plan(previous,base)
    meta.update(query=Q[2],next_query=Q[2],next_after_success=Q[2])
    return list(Q[:3]),meta
np.query_plan=nr.query_plan=sheets_plan
special=('b2b_center','tender_pro','zakupki_gov_ru')
detailed=(*special,'gpb','bidzaar')
names={'review':'Требуют уточнения','manual':'Выбранные вручную','suitable':'Подходящие'}
def output(tag,**values):
    print(json.dumps(dict(check='SHEETS90_'+tag,**values),ensure_ascii=False,default=str),flush=True)
def safe(x,n=120):
    return re.sub(r'[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]','',clean(x,n))
def snapshot(label):
    a=Audit()
    a.record=lambda r,origin:scanner.record(r,origin) if label=='DASHBOARD' else None
    a.snapshot()
    output(label,cards=len(a.views),sections=dict(Counter(v for vv in a.views.values() for v in vv)),failed=a.failed_views)
    return a

def eis_rows(doc):
    # Только простые таблицы с однозначными колонками и единицей измерения на той же строке.
    fields=(r'наименование(?: товара| продукции| объекта закупки| позиции| товара работы услуги)?',
            r'количество(?: товара| поставляемого товара| объем)?|кол во',
            r'ед измерения|ед изм|единица измерения|единица измерения по океи')
    result=[]
    for table in doc.select('table'):
        cols=None
        for tr in table.select('tr'):
            if tr.find_parent('table') is not table:continue
            td=tr.find_all(['th','td'],recursive=False)
            if not td or any(c.get('rowspan','1')!='1' or c.get('colspan','1')!='1' or c.find('table') for c in td):
                cols=None
                continue
            cells=[clean(c.get_text(' ',strip=True),900) for c in td]
            labels=[re.sub(r'[^а-я0-9]+',' ',s.lower().replace('ё','е')).strip() for s in cells]
            idx=[[i for i,s in enumerate(labels) if re.fullmatch(p,s)] for p in fields]
            if any(re.search(r'\b(?:масс\w*|вес\w*|масса|кг|тонн\w*)\b',s) for s in labels) and any(idx):
                cols=None
                continue
            if all(len(x)==1 for x in idx):
                cols=[x[0] for x in idx]; width=len(td)
                continue
            if any(c.name=='th' for c in td):cols=None
            if not cols or width!=len(td):continue
            name,q,u=(cells[i] for i in cols)
            if not name or not re.fullmatch(r'\d+(?:[.,]0+)?',q) or len(u)>22:continue
            result.append(dict(name=name,quantity=q,unit=u))
    return result

class Fresh(Audit):
    def record(self,r,origin):
        if origin=='live_card':self.fresh.append(r)
        if origin=='live_listing':self.raw90.append(r)
    def detail(self,site,r):
        if site=='b2b_center':
            rows,info=pp.read_positions(r,h.stamp(r['submission_deadline']))
            layout=info.get('layout') or {}
            emit('B2B',number=r['external_id'],read=len(rows),expected=info.get('expected'),complete=info.get('complete'),
                lots=info.get('lots'),lot_only=info.get('lot_only'),pages=info.get('pages'),page_rows=info.get('page_rows'),
                binding=layout.get('missing_binding89'),joined=layout.get('joined_tables'),unbound=layout.get('unbound_tables'),layout=layout.get('table_shapes'),
                rejected=layout.get('rejected_rows'),reason=('only_lot_totals' if info.get('lot_only') else
                    'verified_all_rows' if info['complete'] else 'visible_part_only' if rows else 'no_readable_rows'))
            return dict(r,source_url=info['verified_url'],positions=rows,verified_public_positions77=True,
                position_list_complete=info['complete'],partial_positions=not info['complete'],documents_verified=False)
        if site=='zakupki_gov_ru':
            pages=[]
            def page(url):
                doc=intake.public_page(url); pages.append(doc); return doc
            row=intake.eis_card(r['_item'],page)
            if row.get('stage')=='open':
                row.update(positions=eis_rows(pages[0]),partial_positions=True,documents_verified=False)
            return row
        if site=='gpb':
            from app.sources.gpb.card import card_path,decode_store
            from app.sources.gpb.transport import fetch
            from app.sources.evidence79 import check_gpb
            card_path(r['source_url'])
            scanned=[]
            try:info,passed=check_gpb(r,decode_store(fetch(r['source_url'])),cv.utc(),inspected=scanned)
            except ValueError:
                if scanned:self.raw90.append(dict(r,positions=scanned,partial_positions=True))
                raise
            for p in scanned:
                if minimum_pieces(p)==20 and volume_status(p) is not True:
                    emit('GPB_BELOW',number=r['external_id'],name=safe(p['product_name']),kg=mass_kg(p),
                         pieces=piece_count(p),reason='insufficient_or_unconfirmed_volume')
            return dict(r,positions=scanned,verified_gpb79=True,card_verified=True,
                        partial_positions=bool(len(passed)<info['lines']),documents_verified=False)
        return super().detail(site,r)

def fetch_report(site):
    if site not in detailed:
        with cv.budget(100):return col.collect(site,persist=False)
    a=Fresh();a.fresh=[];a.raw90=[]
    st=dict(state='checked_slice',queries=0,rows=0,cards=0,positions=0,card_errors=0)
    try:
        with cv.budget(660 if site=="b2b_center" else 360 if site=="tender_pro" else 180):a.live(site,st)
    except (cv.SiteLimit,Exception) as exc:
        a.issue(site,exc);st['state']='partial' if a.fresh else 'error'
    if (a.errors or st['card_errors'] or st.get('empty_positions') or st.get('listing_errors')) and st['state']=='checked_slice':
        st['state']='partial'
    return dict(source=site,status=st['state'],items=a.fresh,raw90=a.raw90,rows_checked=st['rows'],
                cards_checked=st['cards'],queries=st['queries'],listing=st.get('listing'),
                details={k:st[k] for k in ('listing_distinct','candidates_returned','unique','candidates','conflicts','excluded','attempts','not_attempted','card_errors','empty_positions','positions') if k in st},
                errors=[v for _,v in a.errors])


REF={3200:204,2800:729,2400:946,2000:152}
def refnorm(s):
    return re.sub(r'(?<=\d)\s*(?:мм|mm)(?=\s*[xх×*])','',clean(s,6000).casefold()).replace('ё','е')
GRADE=re.compile(r'(?<![а-яa-z0-9])[аa]\s*[мm]\s*(?:г|g)\s*[-.]?\s*2\s*[-.]?\s*[мm](?![а-яa-z0-9])',re.I)
OTHER=re.compile(r'(?<!\w)(?:[аa][мm](?:г|g|ц)\s*\d*\w*|ад\d+\w*|д16\w*|в95\w*|сталь|стал[ьи]н\w*|steel|медн\w*)(?!\w)',re.I)
REFSHEET=re.compile(r'(?<!\w)(?:лист(?:а|ов|ы|у|ом|ах|овой|ового|овая|овые)?|sheets?)(?!\w)',re.I)
PIECES=r'(?:лист(?:а|ов|ы)?|шт(?:ук(?:а|и)?)?|pcs?|pieces?|sheets?)'
SEP=r'\s*[xх×*]\s*'
NUM=r'(?:2|1500|3200|2800|2400|2000)(?:[.,]0+)?'
TRI=re.compile(r'(?<![\d.,])('+NUM+')'+SEP+'('+NUM+')'+SEP+'('+NUM+r')(?![\d.,]\d|\d|\s*[xх×*]\s*\d)',re.I)

def number(s):
    try:
        v=Decimal(str(s).strip().replace(',','.'))
        if v.is_finite() and 0<v<100000 and int(v)==v:return int(v)
    except (ValueError,InvalidOperation):pass
def sheet_unit(u):
    if isinstance(u,dict):u=u.get('title') or u.get('code')
    return bool(re.fullmatch(PIECES+'|796',refnorm(u).rstrip('.')))
def split_rows(text):
    for raw in str(text or '').splitlines():
        raw=re.sub(r'(?<=\d)[ \u00a0\u202f](?=\d{3}(?!\d)(?:\s*[хx×*]|\s+мм))','',raw)
        raw=re.sub(r'\b(?i:м[мm])\s*([хx×*])',r'\1',raw)
        if '1500' not in raw:continue
        for piece in re.split(r';|(?i:(?<=\s)(?=лист(?:\s+алюмин\w*)?\s+(?:2|1500)[,.хx×* ]))',raw):
            if len(piece)>6000:continue
            # OCR / Excel exports can use tab or pipe columns instead of multiplication signs.
            piece=re.sub(r'(?<=\d)(?:[ ]*[|\t][ ]*)(?=(?:1500|3200|2800|2400|2000)(?!\d))','×',piece)
            yield dict(name=piece.replace('|',' '))
def parse_row(r):
    u=r.get('unit') or r.get('okei_name')
    q=r.get('quantity')
    name=refnorm(' '.join(clean(r.get(k),4000) for k in ('name','name_product','product_name','title','product_type','alloy','alloy_normalized','description') if r.get(k)))
    # A separate temper column is evidence only when both fields refer to this same position.
    if re.fullmatch(r'[аa][мm][гg]\s*2',refnorm(r.get('alloy'))) and refnorm(r.get('temper')) in ('м','m'):
        name=re.sub(r'(?<!\w)[аa][мm][гg]\s*2(?!\w)','амг2м',name)
    dims=set()
    for m in TRI.finditer(name):
        a,b,c=sorted(number(x) for x in m.groups())
        if (a,b)==(2,1500) and c in REF:dims.add(c)
    nums=[number(r.get(k)) for k in ('thickness_mm','width_mm','length_mm')]
    if all(nums):
        if nums[0]!=2 or nums[1]!=1500 or nums[2] not in REF:return
        dims.add(nums[2])
    if len(dims)!=1:return
    d=next(iter(dims))
    if any(r.get(key) not in (None,'') and value!=expected for key,value,expected in zip(
          ('thickness_mm','width_mm','length_mm'),nums,(2,1500,d))):return
    if OTHER.search(GRADE.sub('',name)):return
    if q not in (None,''):
        paired=number(q)==REF[d] and sheet_unit(u)
    else:
        tail=TRI.sub(' ',name)
        # Ambiguous quantities never constitute an exact pair.
        counts=set(re.findall(r'(?<![\d.,])(\d+)(?:[.,]0+)?\s*'+PIECES+r'(?!\w)',tail))
        if len(counts)>1:return d,False,bool(GRADE.search(name)),bool(REFSHEET.search(name))
        pattern=r'(?<![\d.,])'+str(REF[d])+r'(?:[.,]0+)?'
        paired=bool(re.search(pattern+r'\s*'+PIECES+r'(?!\w)',tail) or
                    re.search(r'(?<!\w)'+PIECES+r'\.?\s*[:|—-]?\s*'+pattern+r'(?!\d|[.,]\d)',tail))
        if u and not sheet_unit(u):paired=False
        if re.search(pattern+r'\s*(?:кг|kg|тонн\w*|т|м2|м3|шт\s*[/])(?=\W|$)',tail):paired=False
    return d,paired,bool(GRADE.search(name)),bool(REFSHEET.search(name) or REFSHEET.search(refnorm(u)))
def match90(title,rows,header=''):
    # A header never turns a row into an independently confirmed grade.
    title=refnorm(title)
    header=refnorm(header)
    context=bool(GRADE.search(title+' '+header)) and not OTHER.search(GRADE.sub('',title+' '+header))
    dims=set();pairs=set();strong=set();grades=set()
    for r in rows:
        if not isinstance(r,dict):continue
        info=parse_row(r)
        if not info:continue
        d,ok,grade,sheet=info
        dims.add(d)
        if grade:grades.add(d)
        if ok:
            pairs.add(d)
            if grade and sheet:strong.add(d)
    if not (pairs or grades or len(dims)>=2 or context and (dims or REFSHEET.search(title) or GRADE.search(title))):return
    level=('4_ROWS_WITH_GRADE' if len(strong)==4 else
           '4_PAIRS_CHECK_GRADE' if len(pairs)==4 else 'PARTIAL' if pairs or dims else 'TITLE_ONLY')
    return dict(level=level,dimensions=sorted(dims),paired=sorted(pairs),graded_pairs=sorted(strong),
                missing=sorted(set(REF)-pairs),header_grade=context)
def for_text(text):
    first=' '.join(line.strip() for line in str(text or '')[:360].splitlines()[:2] if '1500' not in line)
    return split_rows(text),first

def sections(text):
    # Keep explicitly numbered lots separate. A document is never approval evidence.
    for i,part in enumerate(re.split(r'(?im)^[ \t]*лот[ \t]*(?:№|#|N)?[ \t]*\d+\b',str(text or ''))):
        if '1500' in part:yield i,part


import httpx,sys
from urllib.parse import urljoin,parse_qs
from bs4 import BeautifulSoup
EM='https://e-metall.ru/zajavki/'
M100='https://metal100.ru/orders?city=all'
# Public buyer cards for independent verification. These are not evidence until re-read.
CONTROLS=('https://saransk.metal100.ru/orders/251688','https://yaroslavl.metal100.ru/orders/251548',
          'https://rostov-na-donu.metal100.ru/orders/251723')
B_NAMES={'e_metall':'Е-Металл','metal100':'Metal100'}
def allowed90(u):
    m=urlsplit(u)
    if u==EM or u==M100:return True
    if m.scheme!='https' or m.fragment or m.username or m.password:return False
    if m.netloc=='metal100.ru' and m.path=='/orders':
        qs=parse_qs(m.query,keep_blank_values=True)
        return set(qs)=={'city','page'} and qs['city']==['all'] and len(qs['page'])==1 and bool(re.fullmatch('[0-9]{1,8}',qs['page'][0]))
    return bool(re.fullmatch(r'(?:[a-z0-9-]+\.)?metal100\.ru',m.netloc) and not m.query and re.fullmatch(r'/orders/[0-9]{3,12}/?',m.path))
def html90(u):
    if not allowed90(u):raise ValueError('unapproved_url')
    with httpx.stream('GET',u,timeout=httpx.Timeout(18,connect=8),verify=True,follow_redirects=False,
                      trust_env=False,headers={'User-Agent':'STD-PublicSheetCheck/1.0','Accept':'text/html','Accept-Language':'ru'}) as response:
        if response.status_code!=200:raise ValueError('http_'+str(response.status_code))
        if 'text/html' not in response.headers.get('content-type','').lower():raise ValueError('not_html')
        buf=bytearray()
        for part in response.iter_bytes():
            buf.extend(part)
            if len(buf)>6500000:raise ValueError('page_limit')
    try:page=bytes(buf).decode('utf-8')
    except UnicodeDecodeError:page=bytes(buf).decode('cp1251')
    doc=BeautifulSoup(page,'html.parser')
    for tag in doc.select('script,style,noscript,iframe,svg,template'):tag.decompose()
    if re.search(r'проверка браузера|подтвердите,? что вы|access denied|verify you are human|just a moment|введите код с картинки',doc.get_text(' ',strip=True)[:1800],re.I):
        raise ValueError('access_challenge')
    return doc
def code90(e):
    if isinstance(e,cv.SiteLimit):return 'time_limit'
    if isinstance(e,ValueError) and re.fullmatch('[a-z_0-9]{3,60}',str(e)):return str(e)
    return why(e)
def text90(node):
    for br in node.select('br'):br.replace_with('\n')
    for t in node.select('p,tr,div,li'):t.insert_after('\n')
    return '\n'.join(' '.join(x.split()) for x in node.get_text(' ',strip=False).splitlines() if x.strip())
def em90(doc):
    result={}
    for table in doc.select('table'):
        title=' '.join(x.get_text(' ',strip=True) for x in table.select('th'))
        if not title:title=table.get_text(' ',strip=True)[:140]
        if 'заявка' not in title.lower() or 'дата' not in title.lower():continue
        for tr in table.select('tr'):
            cols=tr.find_all('td',recursive=False)
            if len(cols)<3:continue
            n=cols[0].get_text(' ',strip=True).strip('#№ ')
            if not re.fullmatch('[0-9]{1,10}',n):continue
            dt=re.search(r'\b(?:20\d\d-\d\d-\d\d|\d\d\.\d\d\.20\d\d)\b',cols[2].get_text(' ',strip=True))
            if not dt:continue
            body=text90(cols[1])
            if not body:continue
            if n in result and result[n]['text']!=body:raise ValueError('inconsistent_public_card')
            result[n]=dict(number=n,url=EM,published=dt[0],text=body,closed=closed90(body))
    if not result:raise ValueError('buyer_table_not_recognized')
    return list(result.values())
def closed90(body):
    return bool(re.search(r'заявка\s+(?:уже\s+)?(?:закрыта|снята|отменена|неактуальна)|закупка завершена|спрос закрыт',body,re.I))
def list90(doc):
    links={};pages={}
    for a in doc.select('a[href]'):
        u=urljoin(M100,a['href']).split('#')[0]
        if not allowed90(u):continue
        txt=' '.join(a.get_text(' ',strip=True).split())
        if urlsplit(u).path=='/orders':
            qs=parse_qs(urlsplit(u).query)
            if 'page' in qs:pages[int(qs['page'][0])]=u
        else:
            n=urlsplit(u).path.rstrip('/').split('/')[-1]
            if re.fullmatch(r'Заявка\s*№?\s*'+n,txt,re.I):
                links[n]=u
                a.replace_with('\n@STDROW'+n+'@\n')
    body=text90(doc)
    page=re.search(r'Страница\s*(\d+)\s*из\s*(\d+)',body,re.I)
    previous=None
    if page:
        i=int(page[1])
        if i>1:previous=pages.get(i-1)
    parts=re.split(r'@STDROW(\d{3,12})@',body)
    if not links or len(parts)<3:raise ValueError('order_listing_unrecognized')
    records=[]
    for n,raw in zip(parts[1::2],parts[2::2]):
        if n not in links:continue
        raw=re.split(r'Страница\s*[0-9]+\s*из|Ответить на заявку|←',raw,1,flags=re.I)[0]
        dt=re.search(r'Размещена\s*:?\s*(\d\d\.\d\d\.20\d\d)',raw,re.I)
        if dt:records.append(dict(number=n,url=links[n],text=raw[:60000],published=dt[1],closed=closed90(raw)))
    if not records:raise ValueError('order_dates_not_recognized')
    return records,previous
def order90(doc,url):
    n=urlsplit(url).path.rstrip('/').split('/')[-1]
    header=doc.find('h1')
    if not header or not re.search(r'Куплю\b.*?заявка\s*№\s*'+n+r'\b',header.get_text(' ',strip=True),re.I|re.S):
        raise ValueError('order_identity_mismatch')
    # Keep one position per row even if its cells contain separate divs.
    for tr in doc.select('tr'):
        if tr.find('table'):continue
        cells=tr.find_all(['td','th'],recursive=False)
        if cells:
            value=' '.join(' '.join(c.stripped_strings) for c in cells)
            tr.clear();tr.append(value)
    body=text90(doc)
    date=re.search(r'заявка\s*№\s*'+n+r'\s+от\s+(\d\d\.\d\d\.20\d\d)',body,re.I)
    parts=re.split(r'Состав\s+заявки\s*:?',body,1,flags=re.I)
    if not date or len(parts)!=2:raise ValueError('order_layout_changed')
    rows=re.split(r'\bЗаказчик\b',parts[1],1,flags=re.I)[0].strip()
    if not rows:raise ValueError('order_empty')
    comment=re.split('Комментарий к заявке:',parts[0],flags=re.I)
    return dict(number=n,url=url,published=date[1],text=rows,closed=closed90(body[:15000]),
                comment=comment[-1] if len(comment)>1 else '')
def possible90(text):
    return bool(('1500' in text and re.search('3200|2800|2400|2000',text)) or
         (re.search(r'лист|sheet',text,re.I) and re.search(r'алюмин|alumin|АМ[ГЦ]|д16|ад[0-9]|в95|дюрал|21631|EN\s*AW|[45]0[58][0-9]',text,re.I)))
def boards90(get=html90,pause=time.sleep,max_pages=26,max_cards=32):
    try:
        with cv.budget(45):
            records=em90(get(EM))
            for r in records:inspect_board('e_metall',r)
            outcome('e_metall','public_page_only',records=len(records),pages=1)
    except (Exception,cv.SiteLimit) as e:outcome('e_metall',code90(e),failure=True)
    errors=[];seen=set();pages=set();candidates={};verified=0;stop=False
    try:
        with cv.budget(300):
            url=M100
            for i in range(max_pages):
                if not url:break
                if url in pages:errors.append('page_repeated');break
                if i:pause(1.35)
                rec,url2=list90(get(url))
                pages.add(url)
                if not any(x['number'] not in seen for x in rec):errors.append('old_page_repeated');break
                for r in rec:
                    n=r['number']
                    if n in seen:continue
                    seen.add(n)
                    if possible90(r['text']):candidates[n]=r
                url=url2
                if not url:
                    errors.append('no_more_public_links')
                    break
            detail={r['number']:r['url'] for r in candidates.values()}
            for u in CONTROLS:detail.setdefault(u.split('/')[-1],u)
            for i,(n,u) in enumerate(detail.items()):
                if i>=max_cards:errors.append('card_limit');break
                pause(1.35)
                try:
                    record=order90(get(u),u)
                    if n in candidates:
                        if record['published']!=candidates[n]['published']:raise ValueError('date_conflict')
                        record['closed']|=candidates[n]['closed']
                    inspect_board('metal100',record)
                    verified+=1
                except Exception as e:
                    code=code90(e);errors.append(code)
                    emit('BOARD_ERROR',source='metal100',number=n,reason=code)
                    if re.search('access|http_40[13]|http_429|timeout|Connect|http_30',code):stop=True;break
    except (Exception,cv.SiteLimit) as e:errors.append(code90(e))
    for n,r in candidates.items():
        if ('metal100',n) not in board_checked:inspect_board('metal100',r,listing=True)
    outcome('metal100','public_slice' if pages else 'unavailable',failure=not pages or stop or bool(errors and errors!=['no_more_public_links']),
            pages=len(pages),records=len(seen),relevant=len(candidates),verified_cards=verified,errors=dict(Counter(errors)))

from functools import lru_cache
@lru_cache(maxsize=25000)
def dismissed90(src,n):
    return False if src in B_NAMES else h.is_dismissed(src,n)
board_checked=set(); runs90={}; problems90={}; findings90={}; combined90={}; rows90=Counter()
def outcome(src,state,failure=False,**kw):
    runs90[src]=state
    if failure:problems90[src]=state
    emit('SOURCE',source=src,status=state,limited=True,issue=failure,**kw)
def view90(key):
    return ', '.join(names[x] for x in view.views.get(key,[])) or ('проверка неполная' if view.failed_views else 'нет на дашборде')
def base_state90(r):
    k=h.key(r)
    if r.get('closed90') or r.get('stage')=='closed' or r.get('is_active') is False:return 'closed'
    if k[0] in B_NAMES:return 'listing_only' if r.get('listing90') else 'no_confirmed_deadline'
    if dismissed90(*k):return 'dismissed'
    if intake.price_only(k[0],r):return 'price_only'
    if r.get('is_sale') or r.get('is_purchase') is False:return 'not_purchase'
    if any(r.get(x) for x in ('cached','from_cache','is_cached','from_backlog','quantity_seen')):return 'cached'
    if h.CLOSED.search(str(r.get('status') or '')+' '+str(r.get('stage') or '')):return 'closed'
    if sc.subject_block(r.get('title') or '') or subject_reason(r.get('title') or ''):return 'excluded_subject'
    end=deadline(r)
    if not end:return 'deadline_unknown'
    return 'future_deadline' if end>cv.utc() else 'expired'
def volume90(p):
    q=piece_count(p); w=mass_kg(p)
    if q is not None and q<20:return 'under_20'
    if p.get('mass_kg') not in (None,'') and p82.number(p['mass_kg']) is None:return 'unknown'
    if w is not None:
        if w<=0:return 'unknown'
        if w>=500 and volume_status(p) is True:return 'weight500'
        if q is None and str(p.get('unit') or '').strip('. ').lower() in ('кг','т','тн','kg','t','166','168','килограмм','килограммов','тонн','тонна','тонны','tonne','ton','килограммы',''):return 'review_weight'
        return 'under_weight'
    if q is not None and q>=20 and volume_status(p) is True:return 'sheets20'
    return 'unknown'
def rowcheck(r,origin,rows,header='',part=None):
    site,n=h.key(r)
    if not site or n in ('None','') or not re.fullmatch('[a-z0-9_]{2,45}',site) or not re.fullmatch('[a-zA-Z0-9_.:-]{1,160}',n):return
    key=site,n
    rows=list(rows)
    title=safe(r.get('title'),230)
    info=match90(title,rows,header)
    if info:
        rank=(len(info['paired']),len(info['graded_pairs']),len(info['dimensions']),origin.startswith('live'),info['header_grade'])
        if key not in combined90 or rank>combined90[key][0]:
            combined90[key]=(rank,dict(origin=origin,part=safe(part,60),**info,state=base_state90(r),deadline=fmt(deadline(r))))
    if origin=='document':return
    if origin in ('live_board_text','live_board') and len(rows)>5000:rows=rows[:5000]
    for i,item in enumerate(rows,1):
        if not isinstance(item,dict):continue
        p=h.raw_position(item,i)
        if minimum_pieces(p)!=20 or not metal(sc.position_text(p)):continue
        cat=volume90(p)
        rows90[(site,cat)]+=1
        if cat not in ('sheets20','weight500','review_weight'):continue
        if not info and base_state90(r) in ('price_only','not_purchase','excluded_subject'):continue
        if not info and not origin.startswith('live') and base_state90(r) in ('closed','expired','dismissed'):continue
        rank=(int(origin.startswith('live')),cat!='review_weight',float(mass_kg(p) or 0),int(piece_count(p) or 0))
        if key in findings90 and rank<=findings90[key][0]:continue
        prod=safe(p.get('product_name'),132)
        if site in B_NAMES:
            prod=re.sub(r'(?:https?://|@|телефон|тел\.|\+7\s*\d).*','',prod,flags=re.I)
        findings90[key]=(rank,dict(origin=origin,position=prod,unit=safe(p.get('unit'),19),
             pieces=piece_count(p),kg=mass_kg(p),basis=cat,state=base_state90(r),deadline=fmt(deadline(r)),
             published=r.get('published90'),board_url=r.get('source_url') if site in B_NAMES else None))
class Local90:
    def __init__(self):
        self.stats=Counter();self.errors=[]
    def issue(self,s,e):
        self.errors.append((s,code90(e)))
        emit('LOCAL_ERROR',part=s,reason=code90(e))
    def offer(self,r,origin,rows=(),header='',part=None):
        self.stats[origin]+=1
        rowcheck(r,origin,rows,header,part)

    def record(self,r,origin):
        if not isinstance(r,dict):return
        if isinstance(r.get('raw_payload'),dict):
            raw=r['raw_payload']
            r={**raw,**r}
        if isinstance(r.get('native_positions'),list):
            r=dict(r,amg_native=[dict(p,quantity=p.get('qty'),unit=p.get('unit_name'))
                         for p in r['native_positions'][:5000] if isinstance(p,dict)])
        for k in ('title','description','raw_text'):
            text=r.get(k)
            if isinstance(text,str) and '1500' in text:
                for i,part in sections(text):
                    rows,header=for_text(part)
                    self.offer(r,origin,rows,header,k+'#'+str(i))
        self.offer(r,origin)
        for k in ('positions','items','products','lines','lots','source_positions','amg_native','public_positions'):
            if not isinstance(r.get(k),list):continue
            if len(r[k])>5000:self.stats['truncated_records']+=1
            groups=defaultdict(list)
            for i,x in enumerate(r[k][:5000]):
                if not isinstance(x,dict):continue
                lot=str(x.get('lot_id') or x.get('lot_number') or x.get('source_group_id') or '')[:75]
                if k=='lots':
                    for sub in ('positions','items'):
                        if isinstance(x.get(sub),list):self.offer(r,origin,x[sub],part='lot '+str(i+1))
                else:groups[lot].append(x)
            for g,lines in groups.items():self.offer(r,origin,lines,part=k+(' '+g if g else ''))
    def saved(self):
        for i,p in enumerate((h.root()/'marketplace_review').glob('*.json')):
            if i>=10000:
                self.stats['truncated_records']+=1;break
            try:
                if p.is_symlink() or p.stat().st_size>12000000:raise ValueError('size')
                self.record(json.loads(p.read_text('utf8')),'review_store')
            except Exception as e:self.issue('review_store',e)
        for folder in ('marketplace_primary','source_runs'):
            for p in sorted((h.root()/folder).glob('*.json')):
                try:
                    if p.is_symlink() or p.stat().st_size>24000000:raise ValueError('size')
                    rep=json.loads(p.read_text('utf8'))
                    src=h.source_of(p.stem)
                    if h.source_of(rep.get('source') or src)!=src:continue
                    for key in ('items','candidates','material_review_candidates','items_requiring_deadline_confirmation'):
                        for x in rep.get(key) or []:
                            if isinstance(x,dict) and h.source_of(x.get('source') or src)==src:
                                self.record(dict(x,source=src,external_id=h.row_id(src,x)),folder)
                    self.stats['reports']+=1
                except Exception as e:self.issue(folder,e)
        try:
            for src,n,t,kind,r in intake.rows():
                if isinstance(r,dict):self.record(dict(r,source=src,external_id=n),'intake')
        except Exception as e:self.issue('intake',e)
        try:
            import sqlite3
            from contextlib import closing
            p=h.store()
            if p.is_file() and not p.is_symlink():
                with closing(sqlite3.connect(p.resolve().as_uri()+'?mode=ro',uri=True,timeout=3)) as con:
                    for s,n,b in con.execute('SELECT src,num,data FROM offers WHERE data IS NOT NULL ORDER BY seen DESC LIMIT 25001'):
                        self.stats['index_rows']+=1
                        if self.stats['index_rows']>25000:raise OverflowError('index_limit')
                        r=json.loads(b)
                        if isinstance(r,dict):self.record(dict(r,source=s,external_id=n),'index')
        except Exception as e:self.issue('index',e)
    def database(self):
        from app.db.session import SyncSessionLocal
        from app.models.database import Tender as T,Document as D,Lot as L,TenderItem as I
        from sqlalchemy import select,text,or_,func
        since=cv.utc().replace(tzinfo=None)-timedelta(days=90)
        columns=[T.is_active,T.source,T.external_id,T.title,T.source_url,T.submission_deadline]
        eligible=or_(T.is_active.is_(True),T.updated_at>=since,T.submission_deadline>=since)
        jobs={
            'tenders':select(*columns,T.description,T.raw_payload).where(eligible).order_by(T.updated_at.desc()),
            'items':select(*columns,L.id.label('lot'),I.name,I.product_type,I.alloy,I.temper,
                I.thickness_mm,I.width_mm,I.length_mm,I.quantity,I.unit,I.mass_kg,I.raw_text).select_from(T).join(L,L.tender_id==T.id)
                .join(I,I.lot_id==L.id).where(eligible).order_by(L.id,I.position_number),
            'documents':select(*columns,D.id.label('doc'),func.substr(D.extracted_text,1,1500001).label('body'))
                .select_from(T).join(D,D.tender_id==T.id).where(eligible,D.extracted_text.contains('1500')).order_by(D.created_at.desc())}
        for job,query in jobs.items():
            try:
                with SyncSessionLocal() as db:
                    if db.get_bind().dialect.name=='postgresql':
                        db.execute(text('SET TRANSACTION READ ONLY'))
                        db.execute(text("SET LOCAL statement_timeout='35s'"))
                    cap={'items':100000,'documents':3000,'tenders':12000}[job]
                    bucket=[];last=None;prev=None
                    result=db.execute(query.limit(cap+1).execution_options(yield_per=20))
                    for i,row in enumerate(result.mappings()):
                        if i==cap:raise OverflowError(job)
                        self.stats['db_'+job]+=1;r=dict(row)
                        if job=='items':
                            if last!=r['lot'] and prev:
                                self.offer(prev,'database_items',bucket,part=str(last));bucket=[]
                            if not r.get('name'):r['name']=r.get('raw_text')
                            last=r['lot'];prev=r;bucket.append(r)
                        elif job=='tenders':
                            raw=r.pop('raw_payload',None)
                            self.record({**(raw if isinstance(raw,dict) else {}),**r},'database')
                        else:
                            if len(r['body'])>1500000:self.stats['truncated_docs']+=1
                            for sec,part in sections(r['body'][:1500000]):
                                rows,header=for_text(part)
                                self.offer(r,'document',rows,header,part=str(r['doc'])+'#'+str(sec))
                    if bucket:self.offer(prev,'database_items',bucket,part=str(last))
            except Exception as e:self.issue('db_'+job,e)

def public_rows90(body):
    # Parse quantities only when tied to the same line. Never read contact data.
    body=re.sub(r'(\d)\s+([хx*×])\s*(?=\d)',r'\1\2',body)
    pattern=r'(?<![\d.,хx*×/+])(\d{1,8}(?:[.,]\d+)?)\s*(кг|kg|шт(?:ук(?:а|и)?)?|листа|листов|листы|лист|pcs|тонн(?:а|ы)?|тн|т)(?![\w/])'
    for raw in re.split(r'[\n;]+',body):
        line=' '.join(raw.split())
        if not line or len(line)>1700 or not SHEET.search(line):continue
        line=re.sub(r'^\d{1,3}[.)]?\s+(?=лист\b|алюминиев)', '',line,flags=re.I)
        if len(re.findall(r'\d+(?:[,.]\d+)?\s*[хx×*]\s*\d+\s*[хx×*]\s*\d+',line))>1:continue
        rawvals=list(re.finditer(pattern,line,re.I))
        if len(rawvals)!=1:continue
        q,u=rawvals[0].groups()
        if re.search(r'(?:тел\.|@|(?:^|\D)(?:\+7|8)[\s(-]*\d{3}[ ()-]*\d{3}[ -]*\d{2}[ -]*\d{2})',line,re.I):continue
        yield dict(name=line,quantity=q,unit=u)
def inspect_board(src,rec,listing=False):
    key=src,rec['number']
    if not listing:board_checked.add(key)
    r=dict(source=src,source_url=rec['url'],external_id=rec['number'],published90=rec['published'],
           title='Заявка на доске',closed90=rec['closed'],listing90=listing)
    for sec,txt in enumerate((rec['text'],rec.get('comment',''))):
        if not txt:continue
        for block,part in enumerate(re.split(r'(?im)^\s*лот\s*(?:№|#|N)?\s*\d+\b',txt)):
            rows,head=for_text(part)
            rowcheck(r,'live_board_text',rows,head,'block '+str(block))
            if not sec:
                rowcheck(r,'live_board',list(public_rows90(part)),head,'block '+str(block))
    if key in findings90 or key in combined90:
        emit('BOARD',source=src,number=rec['number'],published=rec['published'],url=rec['url'],
             state=base_state90(r),evidence=findings90.get(key,(0,None))[1],match=combined90.get(key,(0,None))[1])
def run90(site):
    rep=fetch_report(site)
    if not isinstance(rep,dict):raise ValueError('report_missing')
    if h.source_of(rep.get('source') or site)!=site:raise ValueError('source_changed')
    count=0
    for field in ('items','candidates','material_review_candidates','items_requiring_deadline_confirmation','raw90'):
        for row in rep.get(field) or []:
            if not isinstance(row,dict) or h.source_of(row.get('source') or site)!=site:continue
            n=h.row_id(site,row) or str(row.get('external_id') or row.get('number') or '')
            if not n:continue
            origin='live_listing' if field=='raw90' else 'live_'+field
            scanner.record(dict(row,source=site,external_id=n),origin)
            count+=1
    code=cv.code(rep.get('status') or 'unconfirmed')
    failures=[cv.code(x.get('reason') or x.get('error_type')) if isinstance(x,dict) else cv.code(x) for x in (rep.get('errors') or [])[:5]]
    bad=bool(failures or rep.get('limitations') or rep.get('cached') or rep.get('requests')==0
       or rep.get('backlog_pending') or rep.get('remaining_candidates') or rep.get('material_review_candidates')
       or any(x.get('partial_positions') for x in (rep.get('items') or []) if isinstance(x,dict))
       or code not in {'checked','checked_slice','ok','completed','public_candidates_found','no_matches_in_checked_filters',
          'no_new_candidates','no_matches_in_checked_pages','public_candidates_require_documents','candidates_found','public_review'})
    outcome(site,code,failure=bad,queries=rep.get('queries',len(rep.get('searches') or [])),rows=rep.get('rows_checked'),
         cards=rep.get('cards_checked'),evidence_sets=count,details=rep.get('details'),errors=failures)
    return True
@cv.exclusive_task('primary-discovery',argument='site')
def primary(site):return run90(site)
@cv.exclusive_task('monitor',argument='source_key')
def monitor(source_key):return run90(source_key)
@cv.exclusive_task('marketplace',None)
def b2b_locked(site):return monitor(site)
def summary90():
    print('\nАМг2М • 2×1500 мм • сверка четырёх длин и количеств в одной заявке')
    for (s,n),(rank,info) in sorted(combined90.items(),key=lambda pair:pair[1][0],reverse=True):
        emit('REFERENCE',source=s,number=n,sections=view.views.get((s,n),[]),**info)
        if info['paired'] or info['dimensions']:
            print('СВЕРКА |',s,n,'| совпало пар',len(info['paired']),'/ 4 |',info['paired'],'| из них с маркой в строке',info['graded_pairs'],
                  '|',info['origin'],'|',info['state'],'|',view90((s,n)))
    four=[s+':'+n for (s,n),(_,z) in combined90.items() if len(z['paired'])==4]
    strong=[s+':'+n for (s,n),(_,z) in combined90.items() if len(z['graded_pairs'])==4]
    if not four:print('В проверенной части совпадение всех четырёх пар не найдено.')
    else:print('Все четыре пары есть у',', '.join(four),'• проверьте марку, срок и оригинал спецификации')
    print('\nЛИСТЫ ВСЕХ СПЛАВОВ • одна строка для примера по каждой карточке')
    labels=dict(sheets20='от 20 шт.',weight500='от 500 кг',review_weight='уточнить количество')
    t=Counter()
    active_seen=0
    for (s,n),(_,z) in sorted(findings90.items()):
        if z['origin'].startswith('live') and z['state']=='future_deadline':active_seen+=1
        key=s,n
        t[z['basis']]+=1
        category=('доска' if s in B_NAMES else 'свежий запрос' if z['origin'].startswith('live') else 'сохранено')
        emit('SHEET',source=s,number=n,sections=view.views.get(key,[]),**z)
        print('ЛИСТ |',s,n,'|',category,'|',z['position'],'|',z['pieces'] if z['pieces'] is not None else '—','шт. |',
              z['kg'] if z['kg'] is not None else '—','кг |',labels[z['basis']],'|',z['state'],'|',
              z['deadline'] or z['published'] or 'срок неизвестен','|',view90(key),'|',z['board_url'] or '')
    print('Срок подачи не выводится из даты размещения. Статус no_confirmed_deadline означает, что актуальность нужно проверить.')
    print('Свежий опрос • найдено со сроком в будущем',active_seen,'| совпадение по объёму ещё не означает одобрения.')
    print('ИТОГ | 4 пары',len(four),'| из них с АМг2М в каждой строке',len(strong),'| карточек по листам вместе с историей',len(findings90),
          '| на дашборде',sum(bool(view.views.get(k)) for k in findings90),'| источников с ограничениями или ошибками',len(problems90))
    emit('END',mode=mode,reference=four,strong=strong,at_msk=fmt(cv.utc()),by_basis=dict(t),
         sources_reported=len(runs90),issues=problems90,incomplete_views=view.failed_views,local_errors=scanner.errors,
         coverage='bounded_slices_only',analysis_submitted=0,application_changed=False)
def launch90():
    global mode,view,scanner
    mode=sys.argv[1] if len(sys.argv)>1 else 'all'
    if mode not in ('local','all','boards'):raise SystemExit('mode')
    order=list(dict.fromkeys((*detailed,*cv.PRIMARY,*tn.SPEC,*sorted(CATALOG))))
    sources=[s for s in order if s in CATALOG and s not in h.EXCLUDED]
    emit('START',mode=mode,at_msk=fmt(cv.utc()),catalog_size=len(CATALOG),planned=len(sources) if mode=='all' else 0,
         boards=[] if mode=='local' else list(B_NAMES),excluded=sorted(set(CATALOG)&h.EXCLUDED),ref=REF,
         access='public_only',approval=False)
    scanner=Local90()
    view=snapshot('DASHBOARD')
    if mode!='boards':
        scanner.saved()
        scanner.database()
        emit('STORED',counts=dict(scanner.stats),errors=scanner.errors)
    if mode!='local':
        print('Проверяю открытые доски заявок Е-Металл и Metal100.',flush=True)
        boards90()
    if mode=='all':
        for i,site in enumerate(sources,1):
            print('[%d/%d]'%(i,len(sources)),site,safe(CATALOG[site][0],100),flush=True)
            try:
                fn=b2b_locked if site=='b2b_center' else monitor if site in special else primary
                if fn(site) is not True:outcome(site,'busy',failure=True)
            except (Exception,cv.SiteLimit) as e:outcome(site,code90(e),failure=True)
    view=snapshot('DASHBOARD_END')
    print('\nОХВАТ • на части площадок доступна только выдача или открытая часть спецификации')
    for s in B_NAMES:
        if s in runs90:print(B_NAMES[s],'|',runs90[s],'| отобрано карточек с учётом закрытых',sum(k[0]==s for k in findings90))
    summary90()
    if mode!='local' and not any(v in ('public_slice','public_page_only') for k,v in runs90.items() if k in B_NAMES):
        raise SystemExit('Доски не удалось проверить. Подробности в SHEETS90_SOURCE.')
    if mode=='all' and (not sources or all(s in problems90 for s in sources)):raise SystemExit('Не подтверждён ни один штатный источник без ограничений.')
    if view.failed_views or scanner.errors:raise SystemExit('Проверка неполна. См. журнал.')
if __name__=='__main__':launch90()

PY90
