"""将本周排期、产出底表与分日投放记录关联，按生产素材统计回收。"""

from collections import defaultdict
import json
import os
from datetime import date, timedelta
import re

from output_build import KX, norm
import compute

ROW_IN_NAME = re.compile(r'(?<![A-Za-z0-9])([AB])(\d{2,3})[-_]0?\d(?!\d)')


def type_label(name, ids, facts, plan_t=''):
    """回收明细的类型列（Reina 11/23）：AI / 达人剪辑 / 达人原片 / 星广 / 星图 / 自建号。
    先按投放来源和素材 ID 认星广、星图、自建号，再看名字；认不出时用排期行的 AI / 二创。"""
    kinds = [compute.kind_of((facts.get(mid) or {}).get('src', ''), '', name, mid) for mid in ids]
    for k in kinds:
        for key in ('星图', '星广', '自建号'):
            if key in k:
                return key
    ai_name = re.search(r'(?:^|[_-])AI(?:[_-]|素材|重拍)|AI素材|AI重拍|照真人', name)
    for k in kinds:
        if k.startswith('AI'):
            # 投放数据_分日的「来源」是我们日更任务按名字填的，名字里没有 today koc/kol 就默认写 AIGC（11/24 涵涵不憨-只剪辑-A402 被算成 AI，Reina 11/30 指出）：
            # 名字里没写 AI，而排期行是二创、或名字写了「只剪辑」，按达人剪辑算
            if not ai_name and (plan_t == '二创' or '只剪辑' in name):
                return '达人剪辑'
            return 'AI'
        if k.startswith(('KOC', 'KOL')):
            return '达人原片' if k.endswith('原片') else '达人剪辑'
    if re.search(r'(?:^|[_-])AI(?:[_-]|素材|重拍)|AI素材|AI重拍|照真人', name):
        return 'AI'
    if re.search(r'(?i)koc|kol|达人|二创|真人', name):
        return '达人剪辑'
    return {'AI': 'AI', '二创': '达人剪辑'}.get(plan_t, '未标')


def xingtu_items(hist, week, end):
    """星图达人原生视频（Reina 11/23）：不在唯西排期行里，按 tools/xingtu.json 的素材 ID 从逐日历史里补进回收，
    首花在这一周的才算；类型写「星图达人原生」，ext=True 不计入「已放出 / 本周已排」。"""
    out = []
    H = (hist or {}).get('U', hist or {})
    for u, rows in H.items():
        for ids, name, *rest in rows:
            hit = [i for i in ids if i in compute.XT]
            first = rest[1] if len(rest) > 1 else ''
            if not hit or not first or not week <= first <= end:
                continue
            cost, act, ret, c1 = (rest[2:6] + [0, 0, 0, 0])[:4]
            out.append(dict(id=hit[0], ids=sorted(ids), ref='', u=u, name=name, ext=True,
                            typ='星图达人原生 · ' + compute.XT[hit[0]][0].replace('星图', ''),
                            due='', produced='', released=first, first=first,
                            cents=round(cost * 100), ret_cents=round(c1 * 100), act=act or 0, ret=ret or 0, up=None))
    return out


KOL_EXCLUDE = re.compile(r'精剪|首剪|二创|扩量|[AB]精\d|[_-][AB]\d{2,3}[-_]|换开头|重配|剪辑|照真人|AI素材|AI重拍|_原片_')


def kol_source(src, name, ids):
    """达人原生素材的来源标签（Reina 11/27：单独一块看达人素材质量）。只要达人本人拍、本人账号发、授权来投的片子：
    星图（悦普 / 唯西付费达人，按 tools/xingtu.json）、知定堂星广、唯西星广、没对上任务的星广，以及没剪过的 KOC / KOL 原片。
    唯西拿原片做的精剪、二创、换开头、重配都不算（名字里带这些字样的排除），它们留在上面的本周素材回收里。"""
    if KOL_EXCLUDE.search(name or ''):
        return ''
    for mid in ids:
        if mid in compute.XT:
            return compute.XT[mid][0]
    k = compute.kind_of(src, '', name, ids[0] if ids else None, kl=False)
    if '自建号' in k:
        return ''
    if k in ('知定堂星广', '唯西星广'):
        return k
    if k == '星广':
        return '星广（没对上代理）'
    if k in ('KOC · 原片', 'KOL · 原片'):
        return '达人原片 · ' + k[:3]
    return ''


def exec_map(agency_dir):
    """星图执行表里每个达人的 use case 和报价（Reina 11/27：星图在执行表里都有方向，投放数据里常是「待对应」；回收要加达人价格）。
    读排期任务存的 agency_read.js 结果：悦普执行表 5cypAT.json（name、uc、price）。唯西付费达人执行表 L1c0HC 有了也一样读（存成 L1c0HC.json，字段同名）。"""
    out = {}
    here = os.path.dirname(os.path.abspath(__file__))
    for f, fallback in (('5cypAT.json', None), ('L1c0HC.json', os.path.join(here, 'paid_exec.json'))):
        d = None
        for path in (os.path.join(agency_dir or '', f), fallback):
            try:
                d = json.load(open(path, encoding='utf-8'))
                break
            except (OSError, ValueError, TypeError):
                continue
        if not d:
            continue
        for r in d.get('rows', []):
            name = (r.get('name') or '').strip()
            if not name:
                continue
            m = re.search(r'[A-Z]{2}\d{2}', re.sub(r'^P5', 'PS', (r.get('uc') or '').upper().replace('Ｐ', 'P')))
            price = re.sub(r'[^\d.]', '', r.get('price') or '')
            md = re.search(r'(\d{1,2})\s*月\s*(\d{1,2})', r.get('d') or '')
            out[name] = dict(uc=m.group(0) if m else '', price=round(float(price)) if price else None,
                             pub=f'{d.get("year", 2026)}-{int(md[1]):02d}-{int(md[2]):02d}' if md else '')
    return out


def kol_items(hist, facts, week, end, execs=None):
    """本周首花的达人原生素材，按 use case 归，给排期看板「本周达人素材回收」用。
    消耗、激活、次留按本周算（review_facts 里有的用它，没有的用逐日历史的累计）。"""
    facts = facts or {}
    H = (hist or {}).get('U', hist or {})
    out = []
    seen = set()
    for u, rows in H.items():
        for ids, name, *rest in rows:
            seen.update(ids)
            first = rest[1] if len(rest) > 1 else ''
            xt0 = next((compute.XT[i] for i in ids if i in compute.XT), None)
            pub0 = ((execs or {}).get(xt0[1].strip(), {}).get('pub') if xt0 and len(xt0) > 1 else '') or ''
            # 星图：发布日或首次消耗任一在本周就算（Reina 11/27）；星广只看首次消耗
            if not (first and week <= first <= end) and not (xt0 and week <= pub0 <= end):
                continue
            src = next((facts[i]['src'] for i in ids if i in facts), '')
            tag = kol_source(src, name, ids)
            if not tag:
                continue
            xt = next((compute.XT[i] for i in ids if i in compute.XT), None)
            who = xt[1] if xt and len(xt) > 1 else ''
            ex = (execs or {}).get(who.strip(), {}) if who else {}
            uc = ex.get('uc') if u in ('待对应', '未标', '', '无') and ex.get('uc') else u  # 星图按执行表的方向归（投放数据里还是待对应的）
            up = min((compute.up_day(i) for i in ids if compute.up_day(i)), default='')
            pub = ex.get('pub') or up  # 发布日（Reina 11/27）：星图用执行表的发布档期，没有就用视频上传到巨量的日期；星广用上传日
            douyin = f'https://www.douyin.com/video/{xt[2]}' if xt and len(xt) > 2 and xt[2] else ''  # 星图链到达人抖音原帖，巨量签名链接 2 天就失效
            recs = [facts[i] for i in ids if i in facts]
            if recs:
                cents, ret_cents = sum(f['cents'] for f in recs), sum(f['ret_cents'] for f in recs)
                act, ret = sum(f['act'] for f in recs), sum(f['ret'] for f in recs)
                released = min(f['released'] for f in recs)
            else:
                cost, act, ret, c1 = (rest[2:6] + [0, 0, 0, 0])[:4]
                cents, ret_cents, released = round(cost * 100), round(c1 * 100), first
            out.append(dict(id=ids[0], ids=sorted(ids), ref='', u=uc, name=name, typ=tag, due='', produced='', who=who, price=ex.get('price'), douyin=douyin, pub=pub,
                            released=released, first=first, cents=cents, ret_cents=ret_cents, act=act or 0, ret=ret or 0, up=None))
    # 本周发布、还没花过钱的星图（逐日历史里没有）：按执行表的发布档期补进来，标「还没投」
    for mid, v in compute.XT.items():
        if mid in seen or len(v) < 2:
            continue
        ex = (execs or {}).get(v[1].strip(), {})
        if not ex.get('pub') or not week <= ex['pub'] <= end:
            continue
        out.append(dict(id=mid, ids=[mid], ref='', u=ex.get('uc') or '待对应', name=f'{v[1]}（本周发布，还没投放）', typ=v[0], due='', produced='',
                        who=v[1], price=ex.get('price'), douyin=f'https://www.douyin.com/video/{v[2]}' if len(v) > 2 and v[2] else '', pub=ex['pub'],
                        released=ex['pub'], first='', cents=0, ret_cents=0, act=0, ret=0, up=None, nodata=True))
    out.sort(key=lambda x: (-x['cents'], x['first'] or '9', x['id']))
    return out


def cut_week(path, week, end):
    """原片精剪（Reina 11/23「放一起」）：两组「原片精剪排期」tab 的行，按交付日落在这一周的算进本周素材回收。
    notes/cut-items.json 由浏览器读两个 tab 写入（g、id、row、d 交付日、typ 达人原片/星广、uc、who 博主、n 条数、films 成片名）。"""
    try:
        src = json.load(open(path, encoding='utf-8'))
    except FileNotFoundError:
        return [], {}
    rows = [r for r in src.get('rows', []) if week <= r.get('d', '') <= end and int(r.get('n') or 0) > 0]
    return rows, src.get('tabs', {})


def cut_entries(rows):
    return [dict(g=r['g'], uc=r['uc'], d=r['d'], t='精剪', n=int(r['n']), id=r['id'], ref=f"{r['g']}:{r['id']}:{r['uc']}",
                 src=f"{r['g']} 组原片精剪 {r['id']}：{r['typ']}·{r['who']}", sc='原片精剪：' + r['typ']) for r in rows]


def cut_items(rows, facts, T):
    """精剪成片按名字（去 .mp4、符号）关联投放素材 ID；按成片所在行算，不按名字里写的编号（B 组有几行名字抄错了编号）。"""
    if not facts:
        return []
    by_name = defaultdict(set)
    for mid, fact in facts.items():
        for name in fact['names']:
            by_name[norm(name)].add(mid)
    claims = defaultdict(list)
    for r in rows:
        for name in r.get('films', []):
            for mid in by_name.get(norm(name), ()):
                claims[mid].append((r['id'], name))
    linked = defaultdict(list)
    for mid, keys in claims.items():
        if len(set(keys)) == 1:
            linked[keys[0]].append(mid)
    by_id = {r['id']: r for r in rows}
    out = []
    for (rid, name), ids in linked.items():
        r = by_id[rid]
        ids = sorted(ids)
        records = [facts[mid] for mid in ids]
        verdicts = [f['up'] for f in records if f['up'] is not None]
        out.append(dict(
            id=ids[0], ids=ids, ref=f"{r['g']}:{rid}:{r['uc']}", u=r['uc'], name=re.sub(r'\.(mp4|mov)$', '', name), cut=True,
            typ='原片精剪 · ' + r['typ'], due=r['d'], produced='', released=min(f['released'] for f in records),
            first=min((f['first'] for f in records if f['first']), default=''),
            cents=sum(f['cents'] for f in records), ret_cents=sum(f['ret_cents'] for f in records),
            act=sum(f['act'] for f in records), ret=sum(f['ret'] for f in records), up=any(verdicts) if verdicts else None))
    got = {(rid, name) for (rid, name) in linked}
    for r in rows:  # 精剪不用审，交了就算上传（Reina 11/26），投放数据里还没有的也算放出
        for name in r.get('films', []):
            if (r['id'], name) in got:
                continue
            out.append(dict(
                id='', ids=[], ref=f"{r['g']}:{r['id']}:{r['uc']}", u=r['uc'], name=re.sub(r'\.(mp4|mov)$', '', name), cut=True,
                typ='原片精剪 · ' + r['typ'], due=r['d'], produced='', released=r['d'], first='', cents=0, ret_cents=0, act=0, ret=0, up=None, nodata=True))
    return out


def plan_ref(entry):
    match = re.search(r'([AB])\s*组(?:扩量)?第\s*(\d+)\s*行', entry.get('src', ''))
    if match and match[1] == entry.get('g'):
        return f'{match[1]}:{int(match[2])}:{entry["uc"]}'
    return ''


def weekly_recovery(entries, production, facts, T, D):
    monday = T - timedelta(days=T.weekday())
    week = monday.isoformat()
    data = dict(week=week, end=(monday + timedelta(days=6)).isoformat(),
                through=D.isoformat(), available=production is not None and facts is not None, items=[])
    if not data['available']:
        return data

    due = {plan_ref(e): e['d'] for e in entries if int(e.get('n') or 0) > 0}
    plan_t = {plan_ref(e): e.get('t', '') for e in entries if int(e.get('n') or 0) > 0}
    row_ref = {r.rsplit(':', 1)[0]: r for r in due if r}
    by_name = defaultdict(set)
    for mid, fact in facts.items():
        for name in fact['names']:
            by_name[norm(name)].add(mid)

    # 同一条成片可以在多个账户、平台或素材 ID 下投放。一个 ID 只归到唯一能核实的成片。
    assets = {}
    claims = defaultdict(list)
    approved = {}
    for key, film in production.items():
        group = film.get('g')
        uc = film.get('uc')
        ref = f'{group}:{film.get("row")}:{uc}'
        if film.get('tab') != KX.get(group):
            # 脚本表、二剪表交的成片按名字里写的排期行号（B145-01）归到排期行（Reina 11/26：美好生活放出数对不上）
            m = ROW_IN_NAME.search(film.get('name', ''))
            ref = row_ref.get(f'{m[1]}:{int(m[2])}') if m and m[1] == group else None
            if ref and uc and not ref.endswith(':' + uc) and ref.rsplit(':', 1)[1] not in film.get('name', ''):
                ref = None  # 名字里的行号对上了，use case 对不上的不算（B145-01 雪莉Shirley 是 WK01，不是 B 组第 145 行的美好生活）
        if (not ref or ref not in due or film.get('k') == 'X'
                or not week <= film.get('d', '') <= T.isoformat()):
            continue
        if film.get('ok'):
            approved.setdefault(norm(film['name']), (key, film, ref))  # 审核通过就算上传了（Reina 11/26）
        candidates = by_name[norm(film['name'])] | {film.get('mid')}
        for mid in candidates:
            fact = facts.get(mid)
            if fact and fact['released'] >= (date.fromisoformat(film['d']) - timedelta(days=3)).isoformat():  # 上传可能比表里登记的完成日早一两天
                claims[mid].append(key)
                assets[key] = (film, ref)

    linked = defaultdict(list)
    for mid, keys in claims.items():
        if len(keys) == 1:
            linked[keys[0]].append(mid)
    for key, ids in linked.items():
        film, ref = assets[key]
        ids = sorted(ids)
        records = [facts[mid] for mid in ids]
        first = min((fact['first'] for fact in records if fact['first']), default='')
        verdicts = [fact['up'] for fact in records if fact['up'] is not None]
        data['items'].append(dict(
            id=ids[0], ids=ids, ref=ref, u=ref.rsplit(':', 1)[1] or film['uc'], name=film['name'], typ=type_label(film['name'], ids, facts, plan_t.get(ref, '')),
            due=due[ref], produced=film['d'], released=min(fact['released'] for fact in records), first=first,
            cents=sum(fact['cents'] for fact in records), ret_cents=sum(fact['ret_cents'] for fact in records),
            act=sum(fact['act'] for fact in records), ret=sum(fact['ret'] for fact in records),
            up=any(verdicts) if verdicts else None,
        ))
    # 审核通过就算放出（Reina 11/26：审核通过了就是上传了，只是还没投出）。投放数据里还没有的，按成片日期记放出，没有消耗
    seen = {norm(x['name']) for x in data['items']} | {norm(assets[k][0]['name']) for k in linked}
    for nk, (key, film, ref) in approved.items():
        if nk in seen:
            continue
        seen.add(nk)
        data['items'].append(dict(
            id='', ids=[], ref=ref, u=ref.rsplit(':', 1)[1] or film['uc'], name=film['name'], typ=type_label(film['name'], [], facts, plan_t.get(ref, '')),
            due=due[ref], produced=film['d'], released=film['d'], first='', cents=0, ret_cents=0, act=0, ret=0, up=None, nodata=True))
    data['items'].sort(key=lambda x: (-x['cents'], x['released'], x['id']))
    return data



def made_counts(entries, production, cut_rows, week, T):
    """每个排期行实际交了几条、审核通过几条（Reina 11/26：回收表要能看到实际完成进度）。
    扩量表的成片按所在行号对；脚本表、二剪表的成片按名字里写的排期行号（B238-02、A353-01）对；
    精剪按两组精剪 tab 的成片格数，精剪不用等审，交了就算通过。只换前贴的不算。返回 {ref: [交了, 通过]}。"""
    refs = {}
    for e in entries:
        if int(e.get('n') or 0) > 0:
            r = plan_ref(e)
            if r:
                g, row, _ = r.split(':', 2)
                refs.setdefault(f'{g}:{row}', r)
    made = defaultdict(lambda: [0, 0])
    for film in (production or {}).values():
        if film.get('k') == 'X' or not week <= film.get('d', '') <= T:
            continue
        g = film.get('g')
        ref = None
        if film.get('tab') == KX.get(g):
            ref = refs.get(f'{g}:{film.get("row")}')
        else:
            m = ROW_IN_NAME.search(film.get('name', ''))
            if m and m[1] == g:
                ref = refs.get(f'{g}:{int(m[2])}')
                if ref and film.get('uc') and not ref.endswith(':' + film['uc']) and ref.rsplit(':', 1)[1] not in film.get('name', ''):  # 脚本表 UC 标错时以名字里的 UC 为准
                    ref = None
        if not ref:
            continue
        made[ref][0] += 1
        if film.get('ok'):
            made[ref][1] += 1
    for r in cut_rows or []:
        n = len(r.get('films') or [])
        if n:
            made[f"{r['g']}:{r['id']}:{r['uc']}"] = [n, n]
    return dict(made)
