#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Проверка отраслевых заявок СТД на сервере с запущенным сервисом Compose app.

Запуск из любого каталога с Python 3.10 или выше. Все модули проверки встроены.
Проверка только читает данные. Отчёт записывается в закрытый журнал на сервере.
"""
import argparse
import contextlib
import threading
# СТД. Сверка открытых отраслевых заявок без публикации и установки.
import hashlib,json,re,subprocess,sys,shutil,os,unicodedata,fcntl,tempfile
from datetime import datetime
from zoneinfo import ZoneInfo
from pathlib import Path
from urllib.parse import urlsplit
from collections import Counter
COLLECT=r'''import sys, re, unicodedata, signal, time, json, hashlib, contextlib
from collections import Counter
from datetime import datetime,timedelta
from decimal import Decimal, InvalidOperation
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo
from app.scoring import product_scope as scope, selection_policy as policy
MSK=ZoneInfo('Europe/Moscow')
today=datetime.now(MSK).date()
class SiteLimit(BaseException):pass
@contextlib.contextmanager
def budget(n):
    def stop(a,b):raise SiteLimit()
    old=signal.signal(signal.SIGALRM,stop)
    signal.alarm(n)
    try:yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM,old)
def clean(s,n=600):return ' '.join(unicodedata.normalize('NFKC',str(s or '')[:n]).split())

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

import httpx,sys
from urllib.parse import urljoin,parse_qs
from bs4 import BeautifulSoup
EM='https://e-metall.ru/zajavki/'
M100='https://metal100.ru/orders?city=all'
B_NAMES={'e_metall':'Е-Металл','metal100':'Metal100'}
def allowed90(u):
    m=urlsplit(u)
    if u==EM or u==M100 or extra_allowed(u):return True
    if m.scheme!='https' or m.fragment or m.username or m.password:return False
    if m.netloc=='metal100.ru' and m.path=='/orders':
        qs=parse_qs(m.query,keep_blank_values=True)
        return set(qs)=={'city','page'} and qs['city']==['all'] and len(qs['page'])==1 and bool(re.fullmatch('[0-9]{1,8}',qs['page'][0]))
    return bool(re.fullmatch(r'(?:[a-z0-9-]+\.)?metal100\.ru',m.netloc) and not m.query and re.fullmatch(r'/orders/[0-9]{3,12}/?',m.path))
def html90(u):
    if not allowed90(u):raise ValueError('unapproved_url')
    with httpx.stream('GET',u,timeout=httpx.Timeout(18,connect=8),verify=True,follow_redirects=False,
                      trust_env=False,headers={'User-Agent':'STD-AluminiumBuyers/1.0','Accept':'text/html','Accept-Language':'ru'}) as response:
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
    if isinstance(e,SiteLimit):return 'time_limit'
    if isinstance(e,ValueError) and re.fullmatch('[a-z_0-9]{3,60}',str(e)):return str(e)
    return type(e).__name__
def text90(node):
    for br in node.select('br'):br.replace_with('\n')
    for t in node.select('p,tr,div,li,h1,h2,h3,h4,dt,dd'):t.insert_after('\n')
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
        if 'metal100.ru' not in urlsplit(u).netloc or not allowed90(u):continue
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
    return dict(number=n,url=url,published=date[1],text=rows,closed=closed90(body.split('Заказчик')[0]),
                comment=comment[-1] if len(comment)>1 else '')
def boards90(get=html90,pause=time.sleep,max_pages=32,max_cards=32):
    try:
        with budget(45):
            records=em90(get(EM))
            for r in records:inspect_board('e_metall',r)
            outcome('e_metall','public_page_only',records=len(records),pages=1)
    except (Exception,SiteLimit) as e:outcome('e_metall',code90(e),failure=True)
    errors=[];seen=set();pages=set();candidates={};verified=0;stop=False
    try:
        with budget(300):
            url=M100
            for i in range(max_pages):
                if not url:break
                if url in pages:errors.append('page_repeated');break
                if i:pause(1.35)
                try:rec,url2=list90(get(url))
                except Exception as exc:
                    code=code90(exc);errors.append(code)
                    if re.search('access|http_40[13]|http_429|timeout|Connect',code):
                        stop=True
                    break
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
            for i,(n,u) in enumerate(detail.items()):
                if stop:break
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
                    if code in ('order_identity_mismatch','date_conflict'):board_checked.add(('metal100',n))
                    emit('BOARD_ERROR',source='metal100',number=n,reason=code)
                    if re.search('access|http_40[13]|http_429|timeout|Connect|http_30',code):stop=True;break
    except (Exception,SiteLimit) as e:errors.append(code90(e))
    for n,r in candidates.items():
        if ('metal100',n) not in board_checked:
            try:inspect_board('metal100',r,listing=True)
            except Exception as e:errors.append(code90(e))
    outcome('metal100','public_slice' if pages else 'unavailable',failure=not pages or stop or bool(errors),
            pages=len(pages),records=len(seen),relevant=len(candidates),verified_cards=verified,errors=dict(Counter(errors)))

B_NAMES.update(supl='Supl.biz',metalweb='Metalweb',metallb2b='MetallB2B',rspm='РСПМ',mcena='МЦена')
SUP='https://supl.biz/orders/alyuminij-rubric6233/'
SHEETSUP='https://supl.biz/orders/list-rubric6246/'
MW='https://www.metalweb.ru/section/323/announcements/buy'
MB='https://metallb2b.ru/zayavki'
RS='https://www.rspm.ru/ru/bboard/'
MC='https://www.mcena.ru/zakaz/freelist'
FEEDS={'supl':(SUP,SHEETSUP),'mcena':(MC,)+tuple(MC+'?p='+str(i) for i in range(2,8)),'metalweb':(MW,),'metallb2b':(MB,),'rspm':(RS,)}
DETAIL={
    'supl':re.compile(r'https://supl\.biz/orders/[a-z0-9_-]{1,220}-(\d{4,12})/?'),
    'metalweb':re.compile(r'https://(?:[a-z0-9-]+\.)?metalweb\.ru/(?:geo/\d+/)?section/\d+/announcement/(\d{2,12})/?'),
    'metallb2b':re.compile(r'https://metallb2b\.ru/zayavka/(?:[a-z0-9_-]{1,220}-)?(mb2b-[a-f0-9]{8})/?'),
    'rspm':re.compile(r'https://www\.rspm\.ru/ru/bboard/detailed/\?id=(\d{3,12})')
}
def extra_allowed(u):
    return any(u in v for v in FEEDS.values()) or any(p.fullmatch(u) for p in DETAIL.values())
def href(src,a,base):
    u=urljoin(base,a.get('href') or '').split('#')[0]
    m=DETAIL[src].fullmatch(u)
    if m:return m[1].upper(),u
    return None,None
MONTHS='янв фев мар апр май июн июл авг сен окт ноя дек'.split()
def dt(s):
    if not s:return None
    m=re.search(r'\b(\d\d?)[.\-](\d\d?)[.\-](20\d\d)\b',s)
    if m:day,month,year=map(int,m.groups())
    else:
        m=re.search(r'\b(20\d\d)-(\d\d)-(\d\d)\b',s)
        if m:year,month,day=map(int,m.groups())
        else:
            m=re.search(r'\b(\d{1,2})\s+([а-яё]{3,9})[.,]?\s+(20\d\d)\b',s,re.I)
            if not m:return None
            month=MONTHS.index(m[2].lower().replace('мая','май')[:3])+1
            day,year=int(m[1]),int(m[3])
    return datetime(year,month,day).date()
def daystr(s):
    d=dt(s)
    if not d:raise ValueError('unconfirmed_publication')
    return d.isoformat()
def closed(s):
    return closed90(s) or bool(re.search(r'поставщик выбран|заказ (?:закрыт|заверш[её]н|отмен[её]н|снят)|при[её]м предложений заверш[её]н|(?:заявка |объявление )?(?:неактуальн\w*|снят[оа] с публикации)|в архиве|закупка (?:закрыта|отменена)|заявка исполнена',s,re.I))
def rec(n,u,body,date=None,**more):
    return dict(number=n,url=u,text=body[:90000],published=date,closed=closed(body),**more)
def sup_parts(body):
    return re.split(r'\bзаказ\s*№\s*(\d{4,12})\b',body,flags=re.I)
def sup_body(part):
    part=re.split(r'Поставка в город|Информация о компании|Рубрики|Откликнуться на заказ|Контакты заказчика',part,1,flags=re.I)[0]
    if closed(part):return None,None
    if not re.search(r'Открыт к предложениям|Заказ опубликован',part,re.I):raise ValueError('unknown_status')
    d=daystr(part)
    part=re.sub(r'^.*?(?:20\d\d,?\s*\d{1,2}:\d\d|Отметить заказ как просмотренный)', '',part,count=1,flags=re.S)
    return re.sub(r'Отметить заказ как просмотренный','',part).strip(),d
def supl_list(doc,url):
    links=dict(filter(lambda x:x[0],(href('supl',a,url) for a in doc.select('a[href]'))))
    parts=sup_parts(text90(doc))
    if len(parts)<3:raise ValueError('orders_not_visible')
    rows=[];issues=[]
    for n,part in zip(parts[1::2],parts[2::2]):
        try:body,d=sup_body(part)
        except ValueError:issues.append('status_or_date_unreadable');continue
        if not body:rows.append(dict(number=n,url=url,text='',published=None,closed=True));continue
        if n not in links:issues.append('order_link_missing')
        rows.append(rec(n,links.get(n,url),body,d,no_link=n not in links))
    return rows,issues
def mcena(doc,url):
    body=doc.get_text(' ',strip=True)
    if 'заявок в свободной форме' not in body.lower():raise ValueError('list_header_changed')
    rows={};issues=[]
    for tr in doc.select('tr'):
        cells=tr.find_all('td',recursive=False)
        if len(cells)<5:continue
        date=cells[0].get_text(' ',strip=True)
        if not re.fullmatch(r'\d\d-\d\d-20\d\d',date):continue
        product=text90(cells[4])
        if not product:continue
        # No public id. Derive a stable, local key. Do not save the person/contact columns.
        desc=re.split(r'@|Эл\.\s*почта|Телефон|E-?mail|WhatsApp|\+7\s*\(?\d',product,1,flags=re.I)[0]
        n='MC-'+hashlib.sha256((date+clean(desc,1200)).encode()).hexdigest()[:14]
        rows[n]=rec(n,url,desc,daystr(date))
    if not rows:raise ValueError('requests_table_not_recognized')
    return list(rows.values()),issues
def rp_list(doc,url):
    rows={};mapped=0;errors=[]
    for tr in doc.select('tr'):
        cells=tr.find_all('td',recursive=False)
        if not 3<=len(cells)<=10:continue
        vals=[c.get_text(' ',strip=True).casefold() for c in cells]
        if set(vals)&{'куплю','продам','прочее'}:mapped+=1
        if 'куплю' not in vals:continue
        ok=False
        for a in tr.select('a[href]'):
            n,u=href('rspm',a,url)
            title=a.get_text(' ',strip=True)
            if n and title:rows[n]=rec(n,u,title);ok=True
        if not ok:errors.append('missing_link')
    if not mapped:raise ValueError('direction_missing')
    return list(rows.values()),errors
def mw_list(doc,url):
    if not re.search('Куплю алюминиевый прокат',doc.get_text(' ',strip=True),re.I):raise ValueError('wrong_catalog')
    rows={}
    for a in doc.select('a[href]'):
        n,u=href('metalweb',a,url)
        title=a.get_text(' ',strip=True)
        if n and title:rows.setdefault(n,rec(n,u,title))
    if not rows:raise ValueError('advert_links_missing')
    return list(rows.values()),[]
def mb_list(doc,url):
    links={}
    for a in doc.select('a[href]'):
        n,u=href('metallb2b',a,url)
        if not n:continue
        links[n]=u
        a.insert_before('\n@MB'+n+'@\n')
    s=text90(doc)
    p=re.split('Актуальные заявки',s,1,flags=re.I)
    if len(p)!=2:raise ValueError('active_list_missing')
    body=re.split(r'При[её]м предложений заверш[её]н|Архив заявок',p[1],1,flags=re.I)[0]
    segments=re.split(r'@MB(MB2B-[A-F0-9]{8})@',body)
    if len(segments)<3 and not re.match(r'\s*0\b',body):raise ValueError('no_visible_active_list')
    rows=[];issues=[]
    for n,item in zip(segments[1::2],segments[2::2]):
        if n not in item.upper() or not re.search('Принимаются предложения',item,re.I):
            issues.append('unconfirmed_id_or_status');continue
        part=re.split('Город / регион',item,1,flags=re.I)[0]
        rows.append(rec(n,links[n],part))
    return rows,issues
def details(src,r,doc):
    n=r['number'];u=r['url']
    if not DETAIL[src].fullmatch(u) or DETAIL[src].fullmatch(u)[1].upper()!=n:raise ValueError('wrong_card')
    h=doc.find('h1')
    title=h.get_text(' ',strip=True) if h else ''
    body=text90(doc)
    if not title:raise ValueError('no_card_heading')
    if src=='supl':
        parts=sup_parts(body)
        if len(parts)<3 or parts[1]!=n:raise ValueError('wrong_order')
        desc,date=sup_body(parts[2])
        if not desc:return dict(r,closed=True)
        if date!=r['published']:raise ValueError('publication_conflict')
        return rec(n,u,desc.replace(title,'',1).strip() or title,date,title=title)
    if src=='metallb2b':
        if not re.search(r'Заявка\s+'+re.escape(n)+r'\b',body,re.I):raise ValueError('wrong_request')
        if closed(body.split('Спецификация')[0]):return dict(r,closed=True)
        if 'принимаются предложения' not in body.lower():raise ValueError('no_active_status')
        if clean(title) not in clean(r['text']):raise ValueError('title_changed')
        return dict(r,title=title,text=r['text'].replace(title,'',1))
    if clean(r['text']).lower()!=clean(title).lower():raise ValueError('title_changed')
    if src=='metalweb':
        pub=re.search(r'Дата публикации\s*:\s*(\d\d\.\d\d\.20\d\d)',body,re.I)
        if not pub or not re.search('Куплю.+?Опубликовано',body,re.I|re.S):raise ValueError('no_purchase_date')
        txt=re.split(r'\bМатериал\b|\bОпубликовано\b',body.split(title,1)[-1],1)[0]
        return rec(n,u,txt.strip() or title,daystr(pub[1]),title=title)
    if not re.search(r'Категория\s*:\s*Куплю',body,re.I):raise ValueError('not_buying')
    x=re.search(r'Добавлено\s*:\s*([^\n]+)',body,re.I)
    if not x:raise ValueError('no_posted_date')
    txt=re.split(r'Вид продукции|Категория|Регион|Организация',body.split(title,1)[-1],1,flags=re.I)[0]
    return rec(n,u,txt.strip() or title,daystr(x[1]),title=title)

SALE=re.compile(r'\b(?:прода(?:м|ж[аеуи]|жи|ют|ю|ем|ём|ется|ётся|дим)|продадим|распродам|продам|предложим|осуществляем поставки|реализу(?:ю|ем|ется)|реализаци\w+|распрода\w+|предлага(?:ю|ем|ется)|изготовим|производим|поставляем|прайс[- ]?лист|в наличии на складе|остатки со склада|на продажу|sale|selling)\b',re.I)
JUNK=re.compile(r'\b(?:лом(?:а|у|ом)?|металлолом\w*|неликвид\w*|отход\w*|вторсырь\w*|обрез(?:ь|ки|ков)|брак\w*|стружк\w*|б[ /]у|окн[аоуе]|оконн\w*|двер\w*|монтаж\w*|демонтаж\w*|ремонт\w*|прайс|сбор цен|мониторинг цен|запрос ценовой информации)\b',re.I)
BUY=re.compile(r'\b(?:куплю|покупа(?:ю|ем)|купим|требу\w+|закуп(?:к\w*|аем|аю|им)|интересу\w+|потребност\w*|прошу|просим|ищу|ищем|нуж\w*|необходи\w*|приобре\w*)\b',re.I)
AL=re.compile(r'\b(?:алюмин\w*|alumin\w+|дюрал\w+|en\s*aw|ам[гц]\s*\d*\w*|ад\s*\d+\w*|д16\w*|в95\w*|авиаль|гост\s*(?:21631|18482|18475|8617|17232|21488|13726)|(?:сплав|марка)\s*\d{4})\b',re.I)
GR=re.compile(r'(?<![\w.,])(?:[аa][мm](?:г|g|ц)\s*(?:\d(?:[.,]\d)?)?[а-яa-z0-9]{0,4}|ад\s*\d{1,2}[а-я0-9]{0,4}|д(?:1|16|19)[а-я0-9]{0,4}|в95[а-я0-9]{0,4}|ак[46][а-я0-9]{0,4}|(?:en\s*aw[- ]*)?(?:1050|1050a|1060|1100|1200|1235|2024|3003|3105|5005|5052|5083|5086|5454|5754|6060|6061|6063|6082|7075|8011)(?:[- ]?[hнтtоo]\d{0,4})?)(?!\w)',re.I)
DIMS=re.compile(r'(?<![\d,\.])\d{1,5}(?:[.,]\d{1,3})?(?:\s*(?:мм)?\s*[xх×*]\s*\d{1,5}(?:[.,]\d{1,3})?){1,3}(?!\d)',re.I)
def possible90(text):
    return bool(AL.search(text) or GRADE.search(text) or GR.search(DIMS.sub(' ',text)) or TRI.search(text))
def metal_form(s):
    n=scope.norm(s)
    if scope.STEEL.search(n) or scope.OTHER.search(n) or scope.subject_block(n) or SALE.search(n) or JUNK.search(n):return
    m=scope.FORM.search(n)
    if not m:return
    if not possible90(n) or policy.material_status({'name':s}) is not True:return
    return m[0]
QUN=r'(?:кг|kg|килограмм(?:а|ов)?|тн?|тонн(?:а|ы)?|шт(?:ук(?:а|и)?)?|лист(?:ов|а|ы)?|pcs?|sheets?)'
QN=r'(?:\d{1,3}(?:[ \u00a0]\d{3})+|\d{1,9})(?:[.,]\d{1,4})?'
QPOST=re.compile(r'(?<![\w.,/+×*-])('+QN+r')\s*('+QUN+r')(?![\w/²³])',re.I)
QPRE=re.compile(r'(?<!\w)(кг|kg|шт|тн|тонн|pcs)\.?\s*[:=]?\s*('+QN+r')(?![\w/×*]|[.,]\d)',re.I)
def quantities(line):
    s=DIMS.sub(' ',line).replace('—',' ').replace('–',' ')
    s=re.sub(r'(?<=\s)-(?=\d)',' ',s)
    s=re.sub(r'\b(?:ГОСТ|ОСТ|ТУ)\s*[\d.-]+',' ',s,flags=re.I)
    s=re.sub(r'^\s*\d{1,3}[.)]?\s+(?=(?:лист\b|труба\b|профиль\b|пруток\b|лента\b|рулон\b|алюминиев))','',s,flags=re.I)
    s=re.sub(r'(?<=\w)-(?=\d+\s*(?:шт|кг))',' ',s,flags=re.I)
    pairs=[(m[1],m[2]) for m in QPOST.finditer(s)]
    s=QPOST.sub(' ',s)
    pairs.extend((m[2],m[1]) for m in QPRE.finditer(s))
    kg=[];pcs=[]
    for q,u in pairs:
        val=Decimal(q.replace(' ','').replace('\xa0','').replace(',','.'))
        if val<=0:return None,None,True
        if re.match('кг|kg|кило',u,re.I):kg.append(val)
        elif u.lower().startswith('т'):kg.append(val*1000)
        elif val==int(val):pcs.append(int(val))
        else:return None,None,True
    if len(kg)>1 or len(pcs)>1:return None,None,True
    if re.search(r'(?:\b(?:итого|суммарно|общ(?:ий|его|им)|всего|за\s+1|цена|стоимость|до|от|примерн\w*|ориентир\w*)\b|[\d]\s*[/–—-]\s*\d|\bна\s+(?:один|одну|1)\b)',s,re.I) and pairs:
        return None,None,True
    return (float(kg[0]) if kg else None),(pcs[0] if pcs else None),False
_SHEET_FORM83 = re.compile(
    r'\b(?:лист(?:а|ов|ы|у|ом|ам|ами|ах|овой|ового|овом|овым|овую|овая|овые|овых)?|sheets?)\b', re.I)

def sheet_product83(position):
    """Require a sheet as the product, not a unit label or 'made from sheet'."""
    from app.scoring.product_scope import FORM, norm
    name = next((position.get(k) for k in ('name_product','product_name','name','title') if position.get(k)), '')
    typed = norm(position.get('product_type'))
    def form(value):
        value = re.split(r'\b(?:для|изготовлен\w*|из)\b', norm(value), maxsplit=1)[0]
        m = FORM.search(value)
        sheet = _SHEET_FORM83.search(value)
        if sheet and (not m or sheet.start() <= m.start() or m[0] in ('прокат','металлопрокат')):
            return 'sheet'
        if m and m[0] not in ('прокат','металлопрокат'):return 'other'
        return None
    forms = (form(name), form(typed))
    return 'sheet' in forms and 'other' not in forms


def evaluate(line,loose=False):
    line=clean(line,3000)
    if not line:return
    form=metal_form(line)
    if not form:return
    dims=DIMS.findall(line)
    grd=sorted(set(clean(g,22).upper() for g in GR.findall(DIMS.sub(' ',line))))
    if GRADE.search(line):grd=['АМГ2М'] if len(grd)<=1 else grd
    pos={'name':line}
    sheet=sheet_product83(pos)
    # No raw company, email, phone or user supplied text on the dashboard.
    forms={'лист':'Лист','лент':'Лента','фольг':'Фольга','рулон':'Рулон','труб':'Труба','прут':'Пруток','плит':'Плита','профил':'Профиль','шин':'Шина','полос':'Полоса','угол':'Уголок','швеллер':'Швеллер','круг':'Круг','чушк':'Чушка','слит':'Слиток','штрипс':'Штрипс','катанк':'Катанка'}
    label='Лист' if sheet else next((v for k,v in forms.items() if form.startswith(k)),'Алюминий')
    label+=' '+(' / '.join(grd[:4]) or 'Al')
    if sheet and len(dims)==1 and re.search(r'(?i)\bшт\.?\s*'+re.escape(dims[0]),line):
        thickness=re.search(r'(?i)\bлист(?:\s+алюминиевый)?\s+(\d{1,2}(?:[,.]\d{1,3})?)\s+\d+\s*шт',line)
        if thickness and len(re.findall('[xх×*]',dims[0],re.I))==1:dims=[thickness[1]+'×'+dims[0]]
    if dims:label+=' '+', '.join(re.sub(r'\s*(?:мм)?\s*[xх*×]\s*','×',d,flags=re.I) for d in dims[:3])
    # Keep the diameter and running metres distinct. Neither implies weight.
    single=re.search(r'\b(?:круг\w*|пруток\w*)\s+(?:алюминиев\w*\s+)?(?:[dдøф]\s*)?(\d{1,3}(?:[.,]\d+)?)\s+(\d{1,6}(?:[.,]\d+)?)\s*(м/п|м\.?\s*п\.?|пог\.?\s*м|м|кг|шт)\b',line,re.I)
    measure=line
    if single and not dims:
        label+=' Ø'+single[1]
        if single[3].lower() not in ('шт','кг'):label+=' · '+single[2]+' пог. м'
        measure=line[:single.start(1)]+line[single.start(2):]
    kg,pcs,amb=quantities(measure)
    # Several sizes/grades or several product types cannot share an order total.
    other_forms={k for k in forms if re.search(r'\b'+k,scope.norm(line)) and k!='лист'}
    if 'швеллер' in other_forms:other_forms.discard('профил')
    if len(dims)>1 or len(grd)>1 or len(other_forms)>1 or (sheet and other_forms) or loose or re.search(r'\d[.,]?\d*/\d',line):
        amb=True
    if amb:kg=pcs=None
    if pcs:pos.update(quantity=pcs,unit='шт')
    if kg:pos['mass_kg']=kg
    basis='verify'
    if amb:basis='split'
    elif sheet and pcs is not None and pcs<20:basis='under'
    elif kg is not None:
        basis='mass' if kg>=500 else ('light' if pcs is None and sheet else 'under')
    elif pcs is not None:basis='count' if pcs>=(20 if sheet else 200) else 'under'
    if not sheet and pcs and re.search(r'\d\s*лист',line,re.I):basis='split';pcs=None
    return dict(label=label.strip(),kg=kg,pcs=pcs,basis=basis)
def positions(r):
    body=r['text'];title=r.get('title','')
    hits=[];pairs=[];ignored=0
    for i,part in enumerate([body,r.get('comment','')]):
        if not part:continue
        for block in re.split(r'(?im)^\s*лот\s*(?:№|#|N)?\s*\d+\b',part):
            rows,head=for_text(block);found=match90(title,rows,head)
            if found and found['paired']:pairs.append(found)
            if i and hits:continue
            for row in re.split(r'\n|;|(?<=\.)\s+(?=\d{1,2}[.)]\s*[А-Яа-я])',block):
                if not row.strip():continue
                if len(row)>3000:ignored+=1;continue
                result=evaluate(row,loose=i==1)
                if result:hits.append(result)
    if not hits and title:
        x=evaluate(title,loose=True)
        if x:hits.append(x)
    if not hits and possible90(body) and not scope.STEEL.search(scope.norm(body)) and not scope.OTHER.search(scope.norm(body)):
        if AL.search(body) and (scope.FORM.search(scope.norm(body)) or DIMS.search(body)) and not scope.subject_block(body) and not JUNK.search(body):
            hits.append(dict(label='Алюминий · сверить форму и сплав',kg=None,pcs=None,basis='split'))
    # Counts for strips/blanks cut from a few full sheets cannot qualify as full sheets.
    comment=scope.norm(r.get('comment') or '')
    if not comment and len(body)<1900:comment=scope.norm(body)
    cut=bool(re.search(r'\b(?:нарез\w*|порез\w*|раскро\w*|резк\w*|разрез\w*)\b',comment))
    parts=bool(re.search(r'\b(?:полос(?:а|ы|ок|у|ами)?|детал\w*|заготов\w*|карт(?:ы|а|у|ами)?|фрагмент\w*)\b',comment))
    full=bool(re.search(r'\b(?:полн\w+|цел\w+|стандартн\w+)\s+лист\w*',comment))
    if (cut and (parts or full)) or (parts and full):
        for row in hits:
            if row['label'].startswith('Лист ') and row['pcs'] and row['kg'] is None:
                row['basis']='cut'
    proved={p['label'] for p in hits if p['basis'] not in ('verify','split')}
    hits=[p for p in hits if p['basis'] not in ('verify','split') or p['label'] not in proved]
    best=max(pairs,key=lambda m:(len(m['paired']),len(m['graded_pairs'])),default=None)
    return hits,best,ignored

stats={};cards={};board_checked=set();drops={s:Counter() for s in B_NAMES}
def emit(tag,**kwargs):
    if tag=='BOARD_ERROR':print('! '+kwargs['source']+' '+str(kwargs['number'])+' '+kwargs['reason'],file=sys.stderr)
def outcome(src,state,failure=False,**kw):
    stats[src]=dict(name=B_NAMES[src],state=state,partial=failure,**kw)
    print(B_NAMES[src]+' • '+state+' • записей '+str(kw.get('records',0))+' • ошибок '+str(kw.get('errors',{}) or 0),file=sys.stderr,flush=True)
def exclude(src,r):
    text=r.get('title','')+'\n'+r['text']+'\n'+r.get('comment','')
    if r.get('closed') or closed(text):return 'closed'
    if SALE.search(text):return 'sale'
    if src=='metalweb' and not BUY.search(text) and re.search(r'остатк|в наличии|со склада|распродаж',text,re.I):return 'sale'
    if not possible90(text) and src!='metalweb':return 'other'
    if JUNK.search(text) and not (src in ('metal100','e_metall') and any(metal_form(x) for x in r['text'].splitlines())):return 'excluded'
    if src=='mcena' and not BUY.search(text):return 'no_buy_signal'
    return None
def inspect_board(src,r,listing=False):
    key=src,r['number']
    if not listing:board_checked.add(key)
    why=exclude(src,r)
    if why:drops[src][why]+=1;return
    pub=dt(r['published'])
    if pub and pub>today:drops[src]['future_date']+=1;return
    pos,ref,skipped=positions(r)
    if skipped:drops[src]['oversize_row']+=skipped
    if not pos and not ref:drops[src]['unconfirmed_product']+=1;return
    old=pub and (today-pub).days>30
    if old and (today-pub).days>90 and not ref:drops[src]['older_90']+=1;return
    if old:status='archive'
    elif listing:status='listing'
    elif pub is None:status='undated'
    elif any(x['basis'] in ('mass','count') for x in pos):status='volume'
    elif any(x['basis']!='under' for x in pos) or ref:status='review'
    else:status='under'
    if len(pos)>120:drops[src]['position_limit']+=1
    cards[key]=dict(src=src,id=r['number'],url=r['url'],published=pub.isoformat() if pub else '',state=status,
                    summary=pos[:120],reference=ref,listing_only=listing)
def extras(get=html90,pause=time.sleep):
    parse={'supl':supl_list,'metalweb':mw_list,'mcena':mcena,'rspm':rp_list,'metallb2b':mb_list}
    for src,feeds in FEEDS.items():
        err=[];seen={};ok=0;pages=0;attempts=0;blocked=False
        try:
            with budget(125):
                for url in feeds:
                    if pages:pause(1.5)
                    try:
                        items,issues=parse[src](get(url),url)
                        if src=='mcena' and items and all(row['number'] in seen for row in items):
                            err.append('page_repeated');break
                        pages+=1
                        err.extend(issues)
                        for r in items:
                            n=r['number']
                            if n in seen and seen[n]['closed']!=r['closed']:
                                err.append('status_conflict');seen[n]=dict(r,closed=True)
                            else:seen[n]=r
                    except Exception as e:
                        err.append(code90(e))
                        if re.search(r'access|http_40[13]|http_429',err[-1]):blocked=True;break
                for n,r in seen.items():
                    try:
                        reason=exclude(src,r)
                        if reason:drops[src][reason]+=1;continue
                        if src=='mcena':inspect_board(src,r);continue
                        if r.get('no_link') or attempts>=12 or blocked:
                            if attempts==12 and 'limit' not in err:err.append('limit')
                            inspect_board(src,r,True);continue
                        pause(1.5);attempts+=1
                        try:
                            detail=details(src,r,get(r['url']))
                        except Exception as e:
                            code=code90(e);err.append(code)
                            if re.search('access|http_40[13]|http_429|timeout|Connect',code):blocked=True
                            if code not in ('title_changed','not_buying','wrong_order','wrong_request','wrong_card','publication_conflict','no_active_status'):
                                inspect_board(src,r,True)
                            continue
                        inspect_board(src,detail);ok+=1
                    except Exception as e:err.append(code90(e))
        except (Exception,SiteLimit) as e:err.append(code90(e))
        outcome(src,'public_slice' if pages else 'unavailable',failure=bool(err) or len(feeds)!=pages,
                records=len(seen),pages=pages,verified_cards=ok,errors=dict(Counter(err)))
def run():
    try:
        live=(policy.minimum_pieces({'name':'лист алюминиевый АМг2М'})==20 and policy.MIN_WEIGHT_KG==500 and policy.MIN_PIECES==200)
    except Exception:live=False
    if not live:print('Пороги рабочей версии отличаются или не распознаны. Проверка использует правила СТД 20 листов, 500 кг, 200 шт. другой продукции.',file=sys.stderr)
    try:boards90()
    except (Exception,SiteLimit) as e:
        for src in ('e_metall','metal100'):
            if src not in stats:outcome(src,code90(e),failure=True)
    extras()
    for src,s in stats.items():
        s['skips']=dict(drops[src])
        if drops[src]['oversize_row'] or drops[src]['position_limit'] or drops[src]['future_date']:s['partial']=True
    print('RESULT93 '+json.dumps(dict(stats=stats,items=list(cards.values()),when=datetime.now(MSK).isoformat(timespec='seconds')),ensure_ascii=False))
if __name__=='__main__':run()
'''
BOARD=r'''import sys, os, re, json, importlib.util, hashlib, signal, contextlib, io
from pathlib import Path
from urllib.parse import urlsplit, urljoin
from datetime import datetime
from zoneinfo import ZoneInfo
import httpx
from bs4 import BeautifulSoup
ROUTES={'suitable':'/tenders/dashboard','manual':'/tenders/manual-analysis','review':'/tenders/review'}
PAGE='/static/aluminium-boards-v91.html'
SOURCES={'Metal100':'metal100','Е-Металл':'e_metall','Supl.biz':'supl','МЦена':'mcena','Metalweb':'metalweb','MetallB2B':'metallb2b','РСПМ':'rspm'}
SECTIONS={'Прошли по объёму':'volume','Требуют уточнения':'review','Дата не указана':'undated','Карточка не подтверждена':'listing','Ниже порога':'under','Публикации старше 30 дней':'archive','Нет в последней выборке':'prior'}
SYN={**{k.lower():v for k,v in SOURCES.items()},**{v:v for v in SOURCES.values()},
     'e-metall':'e_metall','emetall':'e_metall','e_metall_ru':'e_metall','supl_biz':'supl','metal_100':'metal100','m_cena':'mcena'}
class Limit(BaseException):pass
@contextlib.contextmanager
def budget(sec):
    def stop(*a):raise Limit()
    old=signal.signal(signal.SIGALRM,stop);signal.alarm(sec)
    try:yield
    finally:signal.alarm(0);signal.signal(signal.SIGALRM,old)
def why(e):
    if isinstance(e,Limit):return 'timeout'
    if isinstance(e,ValueError) and re.fullmatch('[a-z_0-9]{2,36}',str(e)):return str(e)
    return type(e).__name__
def port():
    try:
        args=Path('/proc/1/cmdline').read_bytes().decode(errors='replace').replace('\0',' ')
        m=re.search(r'--port(?:=|\s+)(\d{1,5})\b',args)
        p=int(m[1] if m else os.environ.get('UVICORN_PORT') or PORT_HINT or 8000)
        return p if 1<=p<=65535 else 8000
    except Exception:return 8000
def mainrows(rows):
    if not isinstance(rows,list):raise ValueError('unexpected_api_rows')
    out=[]
    for r in rows:
        if not isinstance(r,dict):raise ValueError('unexpected_api_item')
        s=SYN.get(str(r.get('source','')).casefold())
        if not s:continue
        n=str(r.get('external_id') or r.get('id') or '')
        if not re.fullmatch('[a-zA-Z0-9_.:-]{1,100}',n):raise ValueError('invalid_dashboard_id')
        out.append([s,n])
    return out
def fallback(k):
    if k=='suitable':
        from app.reports.active_tenders import get_tender_dashboard
        return get_tender_dashboard()
    if k=='review':
        from app.reports.review_dashboard import get_review_dashboard
        return get_review_dashboard()['tenders']
    from app.reports.manual_analysis import selected_rows
    return selected_rows()
def check_index(data):
    d=BeautifulSoup(data.decode('utf8'),'html.parser')
    if not d.select_one('#panel-dashboard'):raise ValueError('unexpected_home')
    link=any(urljoin('http://app/',a['href'])=='http://app'+PAGE for a in d.select('a[href]'))
    return {'link':link,'routes':all(url in str(d) for url in ROUTES.values())}
def compact(s):return ' '.join(s.split())
def parsepage(data):
    if not data.startswith(b'<!doctype html><!--STD-AL91-->'):raise ValueError('unexpected_page')
    d=BeautifulSoup(data.decode('utf8'),'html.parser')
    stamp=re.search(r'Данные на\s+(\d\d\.\d\d\.\d{4} \d\d:\d\d)',d.get_text(' ',strip=True))
    if not stamp or not d.select('details'):raise ValueError('unknown_layout')
    rows=[];ids=set()
    for section in d.select('details'):
        head=section.find('summary')
        if not head:raise ValueError('unknown_section')
        pair=head.get_text(' ',strip=True).rsplit(' · ',1)
        state=SECTIONS.get(pair[0])
        if not state or len(pair)!=2:raise ValueError('unknown_section')
        articles=section.find_all('article')
        if str(len(articles))!=pair[1]:raise ValueError('article_count')
        for a in articles:
            link=a.find('a',href=True)
            if not link:raise ValueError('missing_link')
            title=link.get_text(' ',strip=True)
            m=re.fullmatch(r'(.+?)\s*·\s*(?:№|Метка)\s*([a-zA-Z0-9-]{1,55})\s*↗',title)
            if not m or m[1] not in SOURCES:raise ValueError('invalid_source_or_id')
            key=(SOURCES[m[1]],m[2])
            if key in ids:raise ValueError('duplicate_card')
            ids.add(key)
            body=[compact(p.get_text(' ',strip=True)) for p in a.select('p')]
            rows.append([*key,state,hashlib.sha256('\n'.join(body).encode()).hexdigest()])
    if len(d.select('article'))!=len(rows):raise ValueError('unknown_cards')
    return {'time':stamp[1],'rows':rows,'hash':hashlib.sha256(data).hexdigest()}
def read_http(client,path):
    with client.stream('GET',path,headers={'Cache-Control':'no-cache'}) as response:
        if response.status_code!=200:raise ValueError('http_'+str(response.status_code))
        buf=bytearray()
        for chunk in response.iter_bytes():
            buf.extend(chunk)
            if len(buf)>24*1024*1024:raise ValueError('payload_limit')
        return bytes(buf)
def getfile(name):
    root=Path(importlib.util.find_spec('app').origin).parent/'static'
    path=root/name
    if path.is_symlink() or not path.is_file():raise ValueError('no_file')
    if path.stat().st_size>24*1024*1024:raise ValueError('file_limit')
    return path.read_bytes()
def run():
    p=port()
    out={'port':p,'api':{},'files':{},'http':{},'fallback':{},'errors':{}}
    with httpx.Client(base_url='http://127.0.0.1:'+str(p),trust_env=False,timeout=httpx.Timeout(26,connect=3),follow_redirects=False) as client:
        for name,path,parser in [('index','/',check_index),('board',PAGE,parsepage)]:
            for layer in ['files','http']:
                try:
                    with budget(12):
                        data=getfile('index.html' if path=='/' else path.split('/')[-1]) if layer=='files' else read_http(client,path)
                        out[layer][name]=parser(data)
                except (Exception,Limit) as exc:out['errors'][layer+'.'+name]=why(exc)
        for k,path in ROUTES.items():
            try:
                with budget(29):
                    payload=json.loads(read_http(client,path))
                    out['api'][k]=mainrows(payload['tenders'])
            except (Exception,Limit) as exc:
                out['errors']['api.'+k]=why(exc)
                try:
                    with budget(22),contextlib.redirect_stdout(io.StringIO()),contextlib.redirect_stderr(io.StringIO()):
                        out['fallback'][k]=mainrows(fallback(k))
                except (Exception,Limit) as e:out['errors']['fallback.'+k]=why(e)
    out['time']=datetime.now(ZoneInfo('Europe/Moscow')).strftime('%d.%m.%Y %H:%M')
    print('UI93 '+json.dumps(out,ensure_ascii=False))
if __name__=='__main__':run()
'''
if hashlib.sha256((COLLECT+BOARD).encode()).hexdigest()!='38530025455727b8108b598d5ee16392f8c414768ef83337e660a708fb41550c':
    raise SystemExit('Код проверки повреждён при копировании.')
HOME=Path.home()
BASE=HOME/'.local/share/std-boards-v91'
MSK=ZoneInfo('Europe/Moscow')
V91HASH='b87be7d9e59c2a35cd490c4dd6c12167a4ac314b1fb68dfc4ddbedd8b7a84cd1'
NAMES={'metal100':'Metal100','e_metall':'Е-Металл','supl':'Supl.biz','mcena':'МЦена','metalweb':'Metalweb','metallb2b':'MetallB2B','rspm':'РСПМ'}
DOMAINS=dict(metal100='metal100.ru',e_metall='e-metall.ru',supl='supl.biz',mcena='www.mcena.ru',metalweb='metalweb.ru',metallb2b='metallb2b.ru',rspm='www.rspm.ru')
SECTIONS={'suitable':'Подходящие','manual':'Выбранные вручную','review':'Требуют уточнения'}
STATES={'volume':'Прошли по объёму','review':'Требуют уточнения','undated':'Дата не указана','listing':'Карточка не подтверждена','under':'Ниже порога','archive':'Публикации старше 30 дней','prior':'Нет в последней выборке'}
REASON=dict(cut='возможен раскрой, проверить количество полных листов',light='менее 500 кг, уточнить количество листов',mass='от 500 кг',count='порог по количеству пройден',split='сверить позиции',verify='уточнить объём',under='ниже порога')
def plain(x,n=250):
    return ' '.join(''.join(ch if unicodedata.category(ch) not in ('Cc','Cf') else ' ' for ch in str(x)).split())[:n]
def when(s):return datetime.fromisoformat(s).astimezone(MSK).strftime('%d.%m.%Y %H:%M')
def keep_url(src,x):
    try:
        u=urlsplit(x);dom=DOMAINS[src]
        if u.scheme=='https' and (u.netloc==dom or src in ('metal100','metalweb') and re.fullmatch('[a-z0-9-]+[.]'+re.escape(dom),u.netloc)) and not u.fragment:
            if u.query and not re.fullmatch(r'(?:id|p)=\d+',u.query):return ''
            return plain(x,400)
    except Exception:pass
    return ''
def rows91(data):
    if not isinstance(data,dict) or not isinstance(data.get('items'),list):raise ValueError('bad_report')
    when(data['when'])
    rows={}
    for x in data['items']:
        key=x['src'],x['id']
        if key[0] not in NAMES or not re.fullmatch('[a-zA-Z0-9-]{1,55}',key[1]) or x['state'] not in STATES or key in rows:raise ValueError('bad_key')
        list(lines(x))
        rows[key]=x
    return rows
def lines(x):
    for t in x['summary']:
        values=[plain(t['label'])]
        if t['kg']:values.append(format(t['kg'],'.10g')+' кг')
        if t['pcs']:values.append(str(int(t['pcs']))+' шт.')
        values.append(REASON[t['basis']])
        yield ' · '.join(values)
    m=x.get('reference')
    if m:yield 'Совпадают размер и количество по длинам '+', '.join(str(int(x)) for x in m['paired'])+' мм. АМг2М указан в строках '+str(len(m['graded_pairs']))+' из 4.'
def fingerprint(x):return hashlib.sha256('\n'.join(lines(x)).encode()).hexdigest()
def saved(name):
    path=BASE/name
    if not path.is_file():
        print('v91',name,'• файл отсутствует');return {},None
    try:
        if path.is_symlink() or path.stat().st_size>32*1024*1024:raise ValueError()
        d=json.loads(path.read_bytes())
        rows=rows91(d)
        print('v91',name,'•',when(d['when']),'МСК • в выборке',sum(x['state']!='prior' for x in rows.values()),'• сохранено ранее',sum(x['state']=='prior' for x in rows.values()))
        return rows,when(d['when'])
    except Exception as e:
        print('v91',name,'• не удалось прочитать',type(e).__name__);return {},None
def installed():
    script=BASE/'aluminium-boards-v91.sh'
    state='не найден в профиле текущего пользователя'
    try:
        if script.is_file() and not script.is_symlink():
            state='файл другой версии'
            if script.stat().st_size<1000000 and hashlib.sha256(script.read_bytes()).hexdigest()==V91HASH:state='контрольная сумма совпала'
    except Exception:state='нет доступа к файлу'
    print('Сборщик v91 •',state)
    try:
        p=subprocess.run(['crontab','-l'],capture_output=True,env=dict(os.environ,LC_ALL='C'),timeout=7)
        if p.returncode and not p.stderr.strip().startswith(b'no crontab for '):raise ValueError()
        count=sum(1 for s in p.stdout.decode(errors='replace').splitlines() if not s.lstrip().startswith('#') and 'STD_AL_BUYERS_V91' in s and str(script) in s)
        print('Записей v91 в расписании пользователя',count,'• работа службы cron не проверяется')
    except Exception:print('Проверить расписание пользователя не удалось')
def hint():
    try:
        p=subprocess.run(['docker','compose','ps','--format','json','app'],capture_output=True,timeout=12,check=True)
        raw=p.stdout.decode().strip()
        data=json.loads(raw) if raw.startswith('[') else [json.loads(x) for x in raw.splitlines()]
        ports={int(o['TargetPort']) for r in data if r.get('Service')=='app' for o in (r.get('Publishers') or []) if o.get('TargetPort') and o.get('Protocol','tcp')=='tcp'}
        if len(ports)==1:return ports.pop()
    except Exception:pass
    return 8000
def inside(code, marker, seconds):
    # The container runs Python only. It receives its complete module via stdin.
    cmd = ['docker','compose','exec','-T','app','python','-B','-u','-']
    try:
        with subprocess.Popen(cmd,stdin=subprocess.PIPE,stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE) as proc:
            # Stream progress while communicate drains the JSON response.
            stream = proc.stderr
            proc.stderr = None
            def relay():
                with stream:
                    for raw in stream:
                        line=plain(raw.decode('utf-8','replace'),400)
                        if line:
                            print(line,file=sys.stderr,flush=True)
            thread=threading.Thread(target=relay,daemon=True)
            thread.start()
            try:
                out,_=proc.communicate(code.encode('utf-8'),timeout=seconds)
            except BaseException:
                proc.kill()
                proc.communicate()
                raise
            finally:
                thread.join(timeout=3)
            if proc.returncode:
                print('Проверка',marker,'• код возврата Docker',proc.returncode)
                return None
        rows=[s[len(marker)+1:] for s in out.decode('utf-8','replace').splitlines()
              if s.startswith(marker+' ')]
        if len(rows)!=1:
            raise ValueError('missing_result')
        return json.loads(rows[0])
    except subprocess.TimeoutExpired:
        print('Проверка',marker,'• время ожидания истекло')
    except Exception as exc:
        print('Проверка',marker,'•',type(exc).__name__)
    return None


def classify(ui):
    # Priority matches loadTenders() before browser filters.
    keys={};fallback={}
    for group in SECTIONS:
        for pair in ui.get('api',{}).get(group,[]):keys.setdefault(tuple(pair),group)
        for pair in ui.get('fallback',{}).get(group,[]):fallback.setdefault(tuple(pair),group)
    return keys,fallback
def page_cards(page):
    return {(s,n):(state,fp) for s,n,state,fp in (page or {}).get('rows',[])}
def audit(fresh,stats,cur,old,stamp,ui):
    http=ui.get('http',{});files=ui.get('files',{})
    idx=http.get('index',{});link=idx.get('link')
    board=http.get('board');fileboard=files.get('board')
    visible=page_cards(board);local=page_cards(fileboard)
    main,models=classify(ui)
    errors=ui.get('errors',{})
    api_full=all(k in ui.get('api',{}) for k in SECTIONS)
    main_ready=api_full and idx.get('routes') is True
    board_ready=board is not None and link is True
    def yes(value):return 'да' if value is True else 'нет' if value is False else 'не проверено'
    print('\n2. Публикация в приложении •',ui.get('time','время неизвестно'),'МСК')
    print('Проверка из контейнера app • локальный порт',ui.get('port','—'))
    print('Ссылка «Заявки на алюминий» на главной •',yes(link),'• в файле интерфейса',yes(files.get('index',{}).get('link')))
    print('Страница /static/aluminium-boards-v91.html •',('HTTP 200, данные на '+board['time']+' МСК') if board else errors.get('http.board','не проверена'))
    if not board and fileboard:print('Страница есть только в проверенной файловой копии. HTTP-публикация не подтверждена.')
    if board and link is False:print('Страница доступна по прямому адресу. Ссылки на дашборде нет.')
    if not board and errors.get('http.board')=='http_404':print('На сервере приложения нет страницы v91 по ожидаемому адресу.')
    if board and fileboard and board['hash']!=fileboard['hash']:print('Ответ приложения отличается от файла в контейнере.')
    if board and stamp and board['time']!=stamp:print('Время страницы отличается от сохранённого отчёта v91.')
    if board and stamp:
        diff=sum(1 for k,x in cur.items() if visible.get(k)!=(x['state'],fingerprint(x)))
        print('Сверка current.json с HTTP • отсутствуют или отличаются',diff,'• только на странице',len(visible.keys()-cur.keys()))
    for k,label in SECTIONS.items():
        print(label,'•',('HTTP 200, строк семи площадок '+str(len(ui['api'][k]))) if k in ui.get('api',{}) else errors.get('api.'+k,'не проверено'))
    if not main_ready:print('Полная загрузка основных разделов не подтверждена. Доступные ответы и данные функций отмечаются отдельно.')
    if not api_full and errors:
        print('Ограничения',plain(errors,800))
    print('\n3. Итоги нового поиска по каждой площадке')
    print('Проверены публичные выборки. Подтверждение срока и документов в эту проверку не входит.')
    def summary(keys):
        known=[k for k in keys if k in visible and visible[k][0]!='prior']
        regular=sum(k in main for k in keys)
        parts=[str(len(keys))+' найдено',str(sum(fresh[k]['state']=='volume' for k in keys))+' по объёму',
               str(sum(fresh[k]['state'] in ('review','listing','undated') for k in keys))+' уточнить',
               str(sum(fresh[k]['state']=='under' for k in keys))+' ниже порога',str(sum(fresh[k]['state']=='archive' for k in keys))+' архив']
        parts.append(('на отдельной странице '+str(len(known)) if board is not None else 'страница не опубликована' if errors.get('http.board')=='http_404' else 'страница не проверена'))
        parts.append('в основных разделах '+str(regular) if main_ready else 'основные разделы не подтверждены')
        return ' • '.join(parts)
    for src,label in NAMES.items():
        s=stats.get(src,{})
        status='нет данных' if not s.get('pages') else 'частично' if s.get('partial') else 'выборка проверена'
        ks=[k for k in fresh if k[0]==src]
        print(label,'•',status,'• страниц',s.get('pages',0),'• просмотрено',s.get('records',0))
        if ks or s.get('pages'):print(' ',summary(ks))
        if s.get('partial') or not s.get('pages'):print('  Ограничение •',plain(s.get('errors') or s.get('state') or 'нет результата опроса'))
    def layer(k,x):
        if k in visible:
            state,fp=visible[k]
            tag='история' if state=='prior' else STATES[state]
            if x and fp!=fingerprint(x):tag+=' (текст отличается)'
            if not board_ready:tag+=' (видна напрямую, ссылка не подтверждена)'
            return tag
        if board is not None:return 'нет'
        if k in local:return 'только файл • '+STATES[local[k][0]]+' • HTTP не подтверждён'
        if errors.get('http.board')=='http_404':return 'страница не опубликована'
        return 'не проверено'
    def core(k):
        if k in main:return SECTIONS[main[k]]+('' if main_ready else ' (только ответ API)')
        if k in models:return SECTIONS[models[k]]+' (только внутренняя выборка)'
        return 'нет' if main_ready else 'не проверено'
    print('\n4. Карточки и позиции')
    print('Номер сверяется в пределах площадки. МЦена использует локальную метку. Проверка до фильтров браузера.')
    def show(k,x,origin):
        src,n=k
        print('\n'+NAMES[src]+' · '+n+' • '+origin)
        if x:
            print(' ',plain(x.get('published') or 'без даты'),'•',STATES[x['state']])
            for v in lines(x):print('  ',v)
            url=keep_url(src,x.get('url'))
            if url:print(' ',url)
        print('  Страница заявок •',layer(k,x),'| Основной дашборд •',core(k))
    order=list(STATES)
    for k,x in sorted(fresh.items(),key=lambda t:(order.index(t[1]['state']),t[0])):
        show(k,x,'новый опрос')
    if not fresh:print('Нет карточек в новом опросе. Учитывайте недоступные площадки и частичные ответы выше.')
    other=(set(cur)|set(old)|set(visible)|set(local)|set(main)|set(models))-set(fresh)
    prior_count=0;printed=0
    for k in sorted(other):
        x=cur.get(k) or old.get(k)
        if x and x.get('state')=='prior' and k not in main and k not in models and visible.get(k,('prior',))[0]=='prior':
            prior_count+=1;continue
        if not printed:print('\nВне нового опроса • сохранённые результаты и строки интерфейса')
        show(k,x,'сохранено v91' if k in cur else 'разовый поиск v91' if k in old else 'только интерфейс')
        printed+=1
    if prior_count:print('Предыдущих записей только в истории',prior_count)
    print('\nИТОГ •',summary(list(fresh)) if any(s.get('pages') for s in stats.values()) or fresh else 'новый поиск не подтверждён')
    def short(keys):
        return ', '.join(NAMES[s]+' '+n for s,n in sorted(keys)) or 'нет'
    if fresh:
        qualified={k for k,x in fresh.items() if x['state']=='volume'}
        print('Номера, прошедшие по объёму •',short(qualified))
        if board is not None:
            current_keys={k for k,r in visible.items() if r[0]!='prior'}
            print('Из них есть на отдельной странице вне истории •',short(qualified & current_keys))
            print('Из них отсутствуют на странице или остались в истории •',short(qualified-current_keys))
        if main_ready:
            for k,label in SECTIONS.items():
                print(label+' из нового опроса •',short({key for key in fresh if main.get(key)==k}))
            print('Прошли по объёму и отсутствуют во всех трёх разделах •',short(qualified-main.keys()))
    if board is not None:
        print('Отдельная страница HTTP • без истории',sum(state!='prior' for state,_ in visible.values()),'• в истории',sum(state=='prior' for state,_ in visible.values()))
    if main_ready:print('Всего на основном дашборде с семи площадок',len(main),'• из них подходящих',sum(g=='suitable' for g in main.values()))
    if fresh:
        refs=[NAMES[k[0]]+' '+k[1] for k,x in fresh.items() if len((x.get('reference') or {}).get('paired',[]))==4]
        print('Все 4 размера и количества •',', '.join(refs) if refs else 'в текущей выборке не найдены')
    complete=sum(bool(s.get('pages')) and not s.get('partial') for s in stats.values())
    print('AUDIT93_END • выборок без ошибок',complete,'из 7 • отдельная страница со ссылкой',yes(board_ready if board is not None or errors.get('http.board')=='http_404' else None),'• основные разделы', 'проверены' if main_ready else 'проверка неполна')
def run():
    print('СТД v93 • только чтение •',datetime.now(MSK).strftime('%d.%m.%Y %H:%M'),'МСК')
    print('1. Состояние v91 и новый поиск без установки')
    installed()
    if not shutil.which('docker'):print('Команда docker не найдена. Возможна только сверка сохранённых данных.')
    runfile=BASE/'run.lock'
    guard=None
    if runfile.is_file() and not runfile.is_symlink():
        try:
            guard=runfile.open('rb');fcntl.flock(guard,fcntl.LOCK_SH|fcntl.LOCK_NB)
            fcntl.flock(guard,fcntl.LOCK_UN);guard.close();guard=None
        except OSError:print('Сборщик занят или недоступен его файл блокировки. В этот раз читаем только существующие результаты.');guard=False
    fresh={};stats={}
    if guard is not False and shutil.which('docker'):
        print('Опрос семи площадок начат. Обычно занимает несколько минут.')
        data=inside(COLLECT,'RESULT93',1020)
        if data:
            try:
                fresh=rows91(data);stats=data['stats']
                print('Срез нового поиска •',when(data['when']),'МСК')
            except Exception as e:print('Некорректный результат опроса •',type(e).__name__);fresh={};stats={}
    cur,stamp=saved('current.json');old,_=saved('once.json')
    ui=inside('PORT_HINT='+str(hint())+'\n'+BOARD,'UI93',230) if shutil.which('docker') else None
    if guard:guard.close()
    audit(fresh,stats,cur,old,stamp,ui or {})
    if not ui or not stats or not any(s.get('pages') for s in stats.values()):raise SystemExit(2)

class LogOutput:
    """Copy console diagnostics to one private UTF-8 log."""
    def __init__(self, terminal, log):
        self.terminal = terminal
        self.log = log

    def write(self, message):
        with OUTPUT_LOCK:
            self.log.write(message)
            self.log.flush()
            self.terminal.write(message)
            self.terminal.flush()
        return len(message)

    def flush(self):
        with OUTPUT_LOCK:
            self.log.flush()
            self.terminal.flush()


OUTPUT_LOCK = threading.Lock()


def default_project():
    relative = Path('LLM-assistant') / 'tender-ai-platform-v6.2'
    candidates = (HOME / relative, Path('/home/stdadmin') / relative)
    for path in candidates:
        if path.is_dir():
            return path
    path = Path.cwd()
    if path.name == relative.name:
        return path
    return candidates[0]


def main():
    parser = argparse.ArgumentParser(
        description='СТД v93. Поиск на семи открытых площадках и сверка с дашбордом. '
                    'Без установки, перезапуска и изменения расписания.')
    parser.add_argument('--project', type=Path, default=default_project(),
                        help='Каталог действующего проекта Docker Compose')
    parser.add_argument('--self-test', action='store_true',
                        help='Проверить встроенные модули без Docker, сети и записи файлов')
    args = parser.parse_args()
    for name, code in [('public_search', COLLECT), ('dashboard', BOARD)]:
        compile(code, name, 'exec')
    if args.self_test:
        print('SELFTEST93_OK • целостность и синтаксис модулей • площадок',len(NAMES))
        return 0
    os.umask(0o077)
    project = args.project.expanduser().resolve()
    if not project.is_dir():
        parser.error('Каталог проекта не найден '+str(project)+'. Укажите путь параметром --project.')
    os.chdir(project)
    for handle in (sys.stdout, sys.stderr):
        if hasattr(handle,'reconfigure'):
            handle.reconfigure(encoding='utf-8', errors='replace', line_buffering=True)
    prefix = 'boards-audit-v93-'+datetime.now(MSK).strftime('%Y%m%d-%H%M%S')+'-'
    try:
        fd, name = tempfile.mkstemp(prefix=prefix,suffix='.log',dir=project)
    except PermissionError:
        fd, name = tempfile.mkstemp(prefix=prefix,suffix='.log',dir=HOME)
    with os.fdopen(fd,'w',encoding='utf-8') as log:
        with contextlib.redirect_stdout(LogOutput(sys.stdout,log)), \
             contextlib.redirect_stderr(LogOutput(sys.stderr,log)):
            print('Лог', name)
            try:
                run()
            except KeyboardInterrupt:
                print('Проверка прервана пользователем.')
                return 130
            except Exception as exc:
                print('Проверка не завершена •',type(exc).__name__,plain(exc,160))
                return 1
            finally:
                print('Лог', name)
    return 0


if __name__ == '__main__':
    sys.exit(main())
