bash <<'BASH'
set -euo pipefail
umask 077
cd /home/stdadmin/LLM-assistant/tender-ai-platform-v6.2
f=install-tender-sources-v83.py
[[ -f "$f" ]] || { echo "Не найден $PWD/$f"; exit 1; }
log=$(mktemp "$PWD/sheets20-$(date +%Y%m%d-%H%M%S)-XXXXXX.log")
echo "Лог $log"

python3 -B - "$f" <<'PY' | docker compose exec -T app python -B -u - 2>&1 | tee "$log"
import runpy,sys
v=runpy.run_path(sys.argv[1])
print(v['V83_VERIFY'])
print(v['V83_AUDIT'].split('if __name__')[0])
print(r'''
def match(title,rows,header=''):
    if sc.subject_block(title) or subject_reason(title): return
    best=None
    for i,r in enumerate(rows,1):
        if not isinstance(r,dict): continue
        p=h.raw_position(r,i)
        n=piece_count(p)
        if not n or n<20 or minimum_pieces(p)!=20 or not metal(sc.position_text(p)): continue
        ok=volume_status(p)
        level={True:'POSITION_OK',False:'BELOW_THRESHOLD',None:'VOLUME_UNKNOWN'}[ok]
        if not best or RANK[level]>RANK[best['level']]:
            best=dict(level=level,qty=int(n),name=clean(p['product_name'],120),
                      grade=clean(p['alloy'],35),kg=mass_kg(p))
    return best

a=Audit()
a.snapshot()
a.saved()
a.database()
labels={'suitable':'Подходящие','manual':'Выбранные вручную','review':'Требуют уточнения'}
counts=Counter()
passed=shown=0
print('СВЕРКА ЛИСТОВ ОТ 20 ШТ.',fmt(cv.utc()),'МСК')
for k,(_,x) in sorted(a.hit.items()):
    sections=a.views.get(k,[])
    where=', '.join(labels[s] for s in sections) or ('Не проверено' if a.failed_views else 'Нет на дашборде')
    rule={'POSITION_OK':'Объём подходит','BELOW_THRESHOLD':'Масса менее 500 кг','VOLUME_UNKNOWN':'Проверить массу'}[x['level']]
    counts[where]+=1
    if x['level']=='POSITION_OK':
        passed+=1
        shown+=bool(sections)
    print(*k,'|',where,'|',rule,'|',x['qty'],'шт. |',x['name'],x['grade'],
          '|',x['title'],'|',x['deadline_msk'] or 'Срок неизвестен','|',x['origin'])
print('ИТОГО карточек',len(a.hit),'| На дашборде',sum(bool(a.views.get(k)) for k in a.hit))
print('Прошли по объёму',passed,'| Из них на дашборде',shown,'| Вне дашборда',passed-shown if not a.failed_views else 'не проверено')
for label,n in counts.items(): print(label,n)
if a.errors or a.failed_views or a.stats['truncated_records'] or a.stats['truncated_docs']:
    print('НЕПОЛНАЯ СВЕРКА',a.failed_views,a.errors,dict(a.stats))
    raise SystemExit(2)
''')
PY
BASH
