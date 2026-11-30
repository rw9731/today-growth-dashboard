"""出排期看板（每周一页，每天在这周的页面里更新），更新 schedules.json。

用法（在仓库根目录）：
  python3 tools/schedule_data.py --sheet <分日文件> --date D --out-dir /tmp/sched
  python3 tools/schedule_build.py --data-dir /tmp/sched --date T [--progress /tmp/sched/progress.json] [--agency /tmp/sched/agency.json]

写 schedule/<T 所在周的周一>/index.html（Reina 11/23 定：排期每周一个链接，每天更新这一页），更新 schedules.json（每周一条：date 是周一，updated 是看板日 T）；这周是最新一周时同时写 schedule/index.html。
上周的页面在新一周的周一到周三用 tools/schedule_rev_refresh.py 只刷新「本周排期素材回收」。
排期内容只从 tools/schedule_plan.json 读，use case 名字从 tools/ucs.json 读，页面骨架是 tools/schedule_template.html。
标了 schedule-source=manual 的页面（11/4 那版）不覆盖，要覆盖加 --force。
"""
import argparse, datetime as dt, html, json, os, re, sys
from collections import defaultdict

from schedule_data import STABLE, flow, total_warn
from schedule_entries import is_deferred, planned_entries
from schedule_recovery import weekly_recovery, xingtu_items, kol_items, exec_map, cut_week, cut_entries, cut_items, made_counts

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WEEK = '一二三四五六日'
SUB_KEYS = [('接娃和班级群', 'PS03'), ('消息排清单', '微信'), ('孩子的具体问题', '孩子')]

NAV_CSS = """html,body{margin:0}
[hidden]{display:none!important}
.sx-nav{display:flex;flex-wrap:wrap;align-items:center;gap:6px 8px;padding:8px 12px;margin-bottom:12px;border:1px solid var(--grid);border-radius:12px;background:var(--panel);font-size:13px;min-width:0}
.sx-nav [hidden]{display:none}
.sx-back{color:var(--ink);text-decoration:none;font-weight:600;white-space:nowrap;padding-right:8px;margin-right:2px;border-right:1px solid var(--grid)}
.sx-back:hover{color:var(--link)}
.sx-lab{font-weight:600;min-width:34px}
.sx-chips{display:flex;flex-wrap:wrap;gap:6px;min-width:0}
.sx-chip{display:inline-flex;align-items:center;gap:6px;padding:5px 12px;border-radius:999px;border:1px solid var(--grid);color:var(--ink);text-decoration:none;font-variant-numeric:tabular-nums;white-space:nowrap}
.sx-chip:hover{border-color:var(--mute)}
.sx-chip[aria-current="page"]{background:var(--ink);border-color:var(--ink);color:var(--bg);font-weight:600}
.sx-chip .new{font-size:11px;font-weight:600;color:var(--good)}
.sx-chip[aria-current="page"] .new{color:inherit;opacity:.7}
.sx-nav select{font:inherit;color:var(--ink);background:var(--panel);border:1px solid var(--grid);border-radius:999px;padding:5px 10px;max-width:100%}
.prog{color:var(--sub);font-size:12px;margin:4px 0 0;max-width:112ch}
.prog summary{cursor:pointer}"""

NAV_HTML = """<nav class="sx-nav" aria-label="素材看板和往期排期">
<a class="sx-back" href="{rel}">← 素材看板</a>
<span class="sx-lab">排期</span>
<a class="sx-back" href="{rel}output/">素材产出</a>
<a class="sx-back" href="{rel}roadmap/">点亮路线图</a>
<span class="sx-chips" id="sx-chips"><a class="sx-chip" aria-current="page" href="{rel}schedule/{date}/">{label}</a></span>
<select id="sx-more" aria-label="更早的排期" hidden></select>
</nav>"""

NAV_JS = """<script>
(async()=>{{
  const REL='{rel}',CUR='{date}';
  let list=[];
  try{{list=await(await fetch(REL+'schedules.json',{{cache:'no-store'}})).json()}}catch(e){{return}}
  if(!Array.isArray(list)||!list.length)return;
  list.sort((a,b)=>a.date<b.date?1:-1);
  const hrefOf=r=>REL+'schedule/'+r.date+'/';
  const shown=list.slice(0,7);
  if(!shown.some(r=>r.date===CUR)){{const c=list.find(r=>r.date===CUR);if(c)shown.push(c)}}
  document.getElementById('sx-chips').replaceChildren(...shown.map(r=>{{
    const a=document.createElement('a');a.className='sx-chip';a.href=hrefOf(r);a.textContent=r.label;
    if(r.date===CUR)a.setAttribute('aria-current','page');
    if(r===list[0]){{const s=document.createElement('span');s.className='new';s.textContent='最新';a.appendChild(s)}}
    return a;
  }}));
  const rest=list.filter(r=>!shown.includes(r));
  if(rest.length){{
    const sel=document.getElementById('sx-more');
    const head=document.createElement('option');head.value='';head.textContent='更早 '+rest.length+' 周';
    sel.replaceChildren(head,...rest.map(r=>{{const o=document.createElement('option');o.value=hrefOf(r);o.textContent=r.label;return o}}));
    sel.hidden=false;
    sel.addEventListener('change',()=>{{if(sel.value)location.href=sel.value}});
  }}
}})();
</script>"""


def date(s):
    return dt.date.fromisoformat(s)


def md(d):
    return f'{d.month}/{d.day}'


def full_range(a, b):
    return f'{md(a)}–{md(b)}'


def short_range(a, b):
    return f'{md(a)}–{b.day}' if a.month == b.month else full_range(a, b)


def label(d):
    return f'{md(d)} 周{WEEK[d.weekday()]}'


def monday(d):
    return d - dt.timedelta(days=d.weekday())


def week_label(d):
    m = monday(d)
    return full_range(m, m + dt.timedelta(days=6))


def dec(s):
    """spend.json 的桶：¥10 为单位；无逗号 = 只有第一桶，值后面补一个 0。"""
    out = []
    for x in s.split(';'):
        if x == '':
            out.append([0, 0, 0, 0])
        elif ',' not in x:
            out.append([int(x + '0') * 10, 0, 0, 0])
        else:
            out.append([int(v) * 10 for v in x.split(',')])
    return out


def spend_row(R):
    return dict(c7=R[0], rate=R[1], cpr=R[2], a=R[3], n=[int(x) for x in R[4].split(',')], s=dec(R[5]),
                r3=R[6] if len(R) > 6 else None, c3=R[7] if len(R) > 7 else None, a3=R[8] if len(R) > 8 else None)


def load_spend(S):
    """表里 PS03 一行放合计，三部分只写进执行细节。"""
    dec_run = lambda t: [[int(v) for v in day.split(',')] for day in t.split(';')]
    dec_ret = lambda t: [[int(v) for v in day.split(',')] if day else [0] * 8 for day in t.split(';')]
    U = {u: spend_row(R) for u, R in S['U'].items()}
    for u, x in U.items():
        if u in S.get('run', {}):
            x['k'] = dec_run(S['run'][u])
        if u in S.get('ret', {}):
            x['rt'] = dec_ret(S['ret'][u])
    parts = {k: U.pop(k, None) for _, k in SUB_KEYS}
    if S.get('merged', {}).get('PS03'):
        U['PS03'] = spend_row(S['merged']['PS03'])
        if S.get('run_merged', {}).get('PS03'):
            U['PS03']['k'] = dec_run(S['run_merged']['PS03'])
        if S.get('ret_merged', {}).get('PS03'):
            U['PS03']['rt'] = dec_ret(S['ret_merged']['PS03'])
    total = dict(c7=S['t7'], rate=S['rate'], cpr=S['cpr'], r3=S.get('rate3'), c3=S.get('cpr3'), a3=S.get('act3'), n=[int(x) for x in S['T']['n'].split(',')], s=dec(S['T']['s']))
    if S['T'].get('k'):
        total['k'] = dec_run(S['T']['k'])
    if S['T'].get('ret'):
        total['rt'] = dec_ret(S['T']['ret'])
    return U, total, parts


def ps03_note(parts, suffix):
    bits = [f"{n} ¥{parts[k]['c7'] / 10000:.1f}万、{parts[k]['rate']}%、¥{parts[k]['cpr']}" for n, k in SUB_KEYS if parts.get(k)]
    if not bits:
        return {}
    return {'PS03': '；'.join(bits) + (('。' + suffix) if suffix else '')}


def view_entries(plan, U, days, D, T):
    """这一天页面上的排期条目。
    已上线的从数据算（当周、当天第一次花钱）；已交没花钱的挪到今天，排期写定之后上线的条数扣掉；
    过了日子还没交的不再算进后面的供给，看进度那一行。"""
    mon = T - dt.timedelta(days=T.weekday())
    sun = mon + dt.timedelta(days=6)
    asof = date(plan['asof'])
    out, pending = [], defaultdict(list)
    for u, x in U.items():
        for d, n in zip(days, x['n']):
            if n and mon <= d <= D:
                out.append(dict(uc=u, d=md(d), g='', t='', n=n, s='live', src='', link='', to='', w=1))
    for e in plan['E']:
        if is_deferred(e):
            continue
        d = date(e['d'])
        if d < T:
            if e['s'] == 'done' and d >= mon:
                pending[e['uc']].append(e)
            continue
        if d <= T + dt.timedelta(days=4):
            out.append({**e, 'd': md(d), 'w': int(d <= sun)})
    for u, es in pending.items():
        went_live = sum(n for d, n in zip(days, U[u]['n']) if asof <= d <= D) if u in U else 0
        for e in sorted(es, key=lambda x: x['d']):
            k = min(e['n'], went_live)
            went_live -= k
            if e['n'] > k:
                out.append({**e, 'n': e['n'] - k, 'd': md(T), 'w': 1})
    return out


def batch_view(R, groups):
    """看板用的批次数：PS03 合成一行，再加全盘。[条数, 跑起来, 第二天合计消耗]"""
    raw = R.get('batch', {})
    keys = [k for _, k in SUB_KEYS]
    def add(into, src):
        for d, v in src.items():
            x = into.setdefault(d, [0, 0, 0])
            for i in range(3):
                x[i] += v[i]
    B = {u: dict(v) for u, v in raw.items() if u not in keys}
    B['PS03'] = {}
    B['__all'] = {}
    for k in keys:
        add(B['PS03'], raw.get(k, {}))
    for v in raw.values():
        add(B['__all'], v)
    return B


def material_urls(links, i, name, now=None):
    """这条投出去的视频（唯西日报的永久链接优先，没有才用巨量的签名链接），和它的原帖。二创、扩量的 link 是根素材的原帖，不是它自己。"""
    now = now or dt.datetime.now().timestamp()
    x = links.get(i, {})
    orig = '' if x.get('type') == '预览' else x.get('link', '')
    video = x.get('video') or (x.get('link') if x.get('type') == '预览' else '') or (x.get('jl') if int(x.get('jl_exp', 0) or 0) > now + 3600 else '') or ''
    if not video and orig and not re.search('二创|扩量|照真人|改动', name):
        video, orig = orig, ''
    return [video, orig if orig != video else '']


def batch_detail(R):
    """点开柱子看的每批素材：PS03 合成一行，配上片子链接。"""
    raw = R.get('batch_items', {})
    keys = [k for _, k in SUB_KEYS]
    links = json.load(open(os.path.join(ROOT, 'tools', 'links.json'), encoding='utf-8'))
    out = {u: dict(v) for u, v in raw.items() if u not in keys}
    out['PS03'] = {}
    for k in keys:
        for d, v in raw.get(k, {}).items():
            x = out['PS03'].setdefault(d, dict(c0=0, a0=0, r0=0, at=0, rt=0, items=[]))
            for f in ('c0', 'a0', 'r0', 'at', 'rt'):
                x[f] += v.get(f, 0)
            x['items'] += v['items']
    for u in out:
        for v in out[u].values():
            v['items'] = [it[1:] + material_urls(links, it[0], it[1]) for it in sorted(v['items'], key=lambda it: -it[4])]
    return out


def hist_view(R, D):
    """点 use case 名字弹出的历史素材：配上视频、原帖链接和细分场景（Reina 11/9）。
    行：[名, 类型, 首花, 总消耗, 激活, 次留, 消耗到前天, 近 7 天, 视频, 原帖, 场景, 序列]。
    场景取 notes/scene-map.json（同一条素材任一版本打过就算）：编号 ≥1；0 待看片；-1 库里没有；None 还没打。"""
    links = json.load(open(os.path.join(ROOT, 'tools', 'links.json'), encoding='utf-8'))
    p = os.path.join(ROOT, 'notes', 'scene-map.json')
    SM = json.load(open(p, encoding='utf-8')) if os.path.exists(p) else {}
    SC = json.load(open(os.path.join(ROOT, 'tools', 'scenes.json'), encoding='utf-8'))
    H = R.get('hist', {})
    if 'U' not in H:  # 旧格式
        H = dict(U=H, base=[])
    _nm = lambda n: re.sub(r'\.(mp4|mov)$', '', str(n).strip().lower())
    try:  # 没投放视频链接时，用唯西日报的视频，再不行用飞书排期里成片那格（同 with_links，Reina 11/23：回收展开里的素材都要能点开）
        out_by_name = {_nm(o['name']): o for o in json.load(open(os.path.join(ROOT, 'notes', 'output-items.json'), encoding='utf-8')).values()}
    except FileNotFoundError:
        out_by_name = {}
    out = {}
    for u, items in H['U'].items():
        rows = []
        for ids, name, *rest in items:
            stats, ser = rest[:7], (rest[7] if len(rest) > 7 else None)
            video, orig = '', ''
            for i in ids:
                v, o = material_urls(links, i, name)
                video, orig = video or v, orig or o
                if video and orig:
                    break
            if not video:
                k = re.sub(r'\s*\(\d+\)$', '', _nm(name))
                o = out_by_name.get(k) or next((v for n, v in out_by_name.items() if len(k) >= 20 and (n.startswith(k) or k.startswith(n))), {})
                video = o.get('video') or o.get('link') or o.get('cell') or ''
            tags = [SM[i] for i in ids if i in SM]
            ok = [t for t in tags if t.get('st') == 'ok' and t.get('s')]
            sc = ok[0]['s'] if ok else (-1 if any(t.get('st') == 'none' for t in tags) else 0 if tags else None)
            rows.append([name] + stats + [video, orig, sc, ser])
        out[u] = rows
    scenes = {u: [[s['n'], s['t']] for s in SC[u]['scenes']] for u in SC if SC[u].get('scenes')}
    return dict(U=out, base=H.get('base', []), SC=scenes, start=R.get('hist_from', ''), d=md(D), d1=md(D - dt.timedelta(days=1)))


def why_rows(why, notes, B, names, total, days):
    """回收那一节的表：前天首花这批，每批一行，从 notes/batches.json 取。"""
    if not why:
        return why
    day = why['day']
    i = len(days) - 1
    run = sum(total['k'][i]) if total.get('k') else 0
    avg = sum(total['s'][i]) / run if run else 0
    rows = []
    for k, e in notes.items():
        u, d = k.split('|')
        v = B.get(u, {}).get(d)
        if d != day or not v or v[0] < 3:
            continue
        per = v[2] / v[0]
        rows.append(dict(label=f"{names.get(u, '')} {u}".strip(), color='green' if per >= avg else 'red', n=v[0], k=v[1], per=round(per), why='\n'.join(x for x in (e.get('good'), e.get('bad')) if x), next=e.get('next', '')))
    if rows:
        rows.sort(key=lambda r: (r['color'] != 'red', -r['n']))
        why = {**why, 'rows': rows}
    why.setdefault('rows', [])
    return why


def load_batch_notes():
    """每批的内容和操作分析。notes/batches.json，键是「UC|MM-DD」，全盘当天的操作写在「__day|MM-DD」。"""
    p = os.path.join(ROOT, 'notes', 'batches.json')
    return json.load(open(p, encoding='utf-8')) if os.path.exists(p) else {}


def batch_line(B, groups, D, total, days):
    """页面顶部一句：前天首花的这批，第二天（昨天）每条花了多少，和当天大盘平均每条比。"""
    day = (D - dt.timedelta(days=1)).strftime('%m-%d')
    i = len(days) - 1
    run = sum(total['k'][i]) if total.get('k') else 0
    avg = sum(total['s'][i]) / run if run else 0
    listed = {u for g in groups for u in g[1]}
    rows = []
    for gi, g in enumerate(groups):
        us = list(g[1]) + ([u for u in B if u not in listed and not u.startswith('__')] if gi == len(groups) - 1 else [])
        pick = lambda j: sum(B.get(u, {}).get(day, [0, 0, 0])[j] for u in us)
        n = pick(0)
        if not n:
            continue
        rows.append(dict(g=g[0], n=n, k=pick(1), per=round(pick(2) / n), x=round(pick(2) / n / avg, 1) if avg else None))
    return dict(day=day, avg=round(avg), rows=rows) if rows else None


RETENTION_REVIEW = {'act': 500, 'gap': 1.5, 'cost': 3}


def roadmap_lighting(D):
    """使用路线图生成的首次点亮周，供排期的两档分组使用。"""
    path = os.path.join(ROOT, 'roadmap', 'index.html')
    with open(path, encoding='utf-8') as f:
        embedded = re.search(r'<script id="roadmap-lighting" type="application/json">([^<]+)</script>', f.read())
    if not embedded:
        print('WARNING 路线图未发布点亮结果')
        return {'date': None, 'weeks': {}}
    lighting = json.loads(embedded[1])
    if date(lighting['date']) > D:
        # 补旧日时使用报告日已经结束的周，避免带入后续的消耗。
        lighting['weeks'] = {u: w for u, w in lighting['weeks'].items() if date(w) + dt.timedelta(days=6) <= D}
        lighting['date'] = D.isoformat()
    return lighting


def rule_rows(RU, U, E, GL, W, T):
    """每个 use case 的交界点和条数建议。条数建议的阈值是初值，Reina 11/4 定先跑 1–2 周。
    """
    days = [T + dt.timedelta(days=i) for i in range(len(W))]
    X = {}
    for u, x in RU.items():
        if u not in U:
            continue
        launches = {'AI': defaultdict(int), '二创': defaultdict(int)}
        for e in E:
            if e['uc'] == u and e['d'] in W and e['s'] in ('done', 'todo', 'add'):
                m, d = e['d'].split('/')
                when = dt.date(T.year, int(m), int(d))
                # 已交的今天算首花，待交的交付第二天算首花：产出到首花 48% 当天、32% 隔天（首花 10/28 起）
                launches['AI' if e['t'] == 'AI' else '二创'][T if e['s'] == 'done' else max(T, when + dt.timedelta(days=1))] += e['n']
        f = flow(x, GL['yt'], GL['t0'], launches, days)
        mult = x['y'] / GL['y'] if GL['y'] else 0
        mx = x['yx'] / GL['y'] if GL['y'] else 0
        dens = x['np'] / x['sh'] if x['sh'] else 0
        if x['n'] < 5:
            tag = '不判'
        elif mult >= 1.3 and mx >= .8:
            tag = '加'
        elif mult >= .8 and (mx < .6 or x['top'] >= .6):
            tag = '靠一条'
        elif mult < .6 and dens >= 1:
            tag = '减'
        else:
            tag = '持平'
        X[u] = dict(mult=round(mult, 1), mx=round(mx, 1), n=x['n'], hit=x['hit'], tag=tag, R=x['R'], top=x['top'], dens=round(dens, 1), nr=x['rate'], nc=x['cpr'], **f)
    return X


def load_why(T):
    """前天首花这批红、绿的内容分析（tools/schedule_why.py 列清单，看完片写 notes/schedule-T.json），没有就不显示。"""
    p = os.path.join(ROOT, 'notes', f'schedule-{T.isoformat()}.json')
    if not os.path.exists(p):
        return None
    why = json.load(open(p, encoding='utf-8'))
    return why


def with_links(rev):
    """回收表的素材配上能打开的片子链接。"""
    links = json.load(open(os.path.join(ROOT, 'tools', 'links.json'), encoding='utf-8'))
    _nm = lambda n: re.sub(r'\.(mp4|mov)$', '', str(n).strip().lower())
    try:
        out_by_name = {_nm(o['name']): o for o in json.load(open(os.path.join(ROOT, 'notes', 'output-items.json'), encoding='utf-8')).values()}
    except FileNotFoundError:
        out_by_name = {}
    for x in rev.get('items', []):
        videos = (material_urls(links, mid, x['name'])[0] for mid in x['ids'])
        o = out_by_name.get(_nm(x['name']), {})
        # 没投放视频链接时，用唯西日报的视频，再不行用飞书排期里成片那格（Reina 11/20：消耗最高素材要能点开看片）
        x['url'] = x.get('douyin') or next((url for url in videos if url), '') or o.get('video') or o.get('link') or o.get('cell') or ''
    for x in rev.get('bad', []):
        x['url'] = material_urls(links, x['id'], x.get('name', ''))[0]
        if x.get('base'):
            x['base']['url'] = material_urls(links, x['base']['id'], x['base'].get('name', ''))[0]
    return rev


def uc_names(plan):
    ucs = json.load(open(os.path.join(ROOT, 'tools', 'ucs.json'), encoding='utf-8'))
    names = {u: v['short'] for u, v in ucs.items() if isinstance(v, dict) and v.get('short')}
    names.update(plan.get('UC_extra', {}))
    return names


def short_sub(text):
    """plan 的 sub 是一大句，右边面板只留 B 组后面每天要做多少。"""
    m = re.search(r'每天要做约 ?\d+ ?条(，是[^，。]*?倍)?', text or '')
    return f'<span class="k">B 组速度</span><span>{html.escape(m.group(0))}</span>' if m else ''


def progress_html(prog, T, wt=None, week_by_group=None, confirmed=None):
    """「今天要看」里的 A、B 组本周交付进度。
    Reina 11/12：分母用这周产能（plan 的 week_total，A 175、B 120），右边写「本周已交 / 产能」，和条的长度一致；
    到昨天该交多少、差多少写在下面那行。竖线按一周 7 天均摊产能（Reina 11/20），到昨天该交 = 产能 × 已过天数 / 7。plan 的 week 对不上（wt 为空）时退回用飞书排期的总条数。"""
    if not prog or not prog.get('line'):
        return ''
    g = prog.get('groups', {})
    wt = wt or {}
    sun = T + dt.timedelta(days=6 - T.weekday())
    left = (sun - T).days + 1  # Reina 11/18：周六日也排，剩下的天数算到周日
    rows = ''
    for k in ('A', 'B'):
        x = g.get(k)
        if not x or not x.get('week') or not x['week']['due']:
            continue
        wd, wg = x['week']['due'], x['week']['got']
        if prog.get('since', '') < monday(T).isoformat():
            # 周一的 progress.json 核对的是上周（T-1 所在周）。Reina 11/30：别把上周进度混进这周页面，
            # 这里只画这周：已交按 0 算（这周的交付明天才开始核对），上周的结果留在上周页面。
            cap = wt.get(k) or (week_by_group or {}).get(k, 0)
            if not cap:
                continue
            booked = week_by_group.get(k, 0) if week_by_group is not None else cap
            diff = f'，比产能多 {booked - cap}' if booked > cap else f'，比产能少 {cap - booked}' if booked < cap else ''
            bits = ['这周的交付明天开始核对：到昨天该交 0，已交 0',
                    f'<span data-plan-progress="{k}">本周已排 {booked}{diff}</span>',
                    f'按 {cap} 算，{left} 天（含周末）每天约 {-(-cap // left)} 条']
            rows += (f'<span class="k">{k} 组<small class="k-sub">（AI / 真人二创）</small></span><div class="pg"><div class="o-cell">'
                     f'<span class="o-track" title="本周产能 {cap} 条，这周的交付明天开始核对"><span class="o-fill" style="width:0%"></span><i class="o-pace" style="left:0%"></i></span>'
                     f'<span class="o-pct"><b>0</b>/{cap}<em class="o-over">没落下</em></span></div>'
                     f'<small>{" · ".join(bits)}</small></div>')
            continue
        cap = wt.get(k) or wd
        # Reina 11/20：竖线按一周 7 天均摊产能，到昨天（周一到 T-1）该交 cap × 天数 / 7
        done_days = T.weekday()
        pace = round(cap * done_days / 7)
        gap = pace - wg
        state = f'<em class="o-late">落后 {gap}</em>' if gap > 0 else '<em class="o-over">没落下</em>'
        t = x.get('today') or {}
        bits = [f'按 7 天均摊，到昨天该交 {pace}，已交 {wg}']
        booked = week_by_group.get(k, 0) if week_by_group is not None else wd
        if wt.get(k):
            report = (confirmed or {}).get(k)
            if report:
                plan_note = f'确认排产 {max(booked, sum(report.values()))}，表内已排 {booked}'
            else:
                diff = f'，比产能多 {booked - cap}' if booked > cap else f'，比产能少 {cap - booked}' if booked < cap else ''
                plan_note = f'本周已排 {booked}{diff}'
            bits.append(f'<span data-plan-progress="{k}">{plan_note}</span>')
        if t.get('due'):
            tl = t['due'] - t['got']
            bits.append(f'今天还差 {tl}' if tl > 0 else '今天的交齐了')
        if left and cap > wg:
            bits.append(f'按 {cap} 算，剩下 {left} 天（含周末）每天约 {-(-(cap - wg) // left)} 条')
        tip = f'本周产能 {cap} 条，已交 {wg} 条（含提前交的）；竖线是按一周 7 天均摊到昨天该交的 {pace} 条（{done_days}/7）'
        rows += (f'<span class="k">{k} 组<small class="k-sub">（AI / 真人二创）</small></span><div class="pg"><div class="o-cell">'
                 f'<span class="o-track" title="{html.escape(tip)}"><span class="o-fill" style="width:{min(100, wg / cap * 100):.1f}%"></span><i class="o-pace" style="left:{min(100, pace / cap * 100):.1f}%"></i></span>'
                 f'<span class="o-pct"><b>{wg}</b>/{cap}{state}</span></div>'
                 f'<small>{" · ".join(bits)}</small></div>')
    return rows


def cut_progress_html(rows, T, cut_cap=None):
    """原片精剪进度（Reina 11/23：达人 / 星广剪辑的总数要在第一屏）。已交 = 精剪 tab 成片格填了的条数（每行不超过条数）；
    到昨天该交 = 交付日在今天以前的行的条数。精剪不占唯西每周排期产能，单列两行。"""
    out = ''
    for g in ('A', 'B'):
        rs = [r for r in rows if r['g'] == g]
        cap = sum(int(r['n']) for r in rs)
        if not cap:  # 这周还没排精剪也留这一行（Reina 11/30：格式定了以后每周都一样，不因为没数据就少一块）
            out += (f'<span class="k">{g} 组精剪</span><div class="pg"><div class="o-cell">'
                    f'<span class="o-track"><span class="o-fill" style="width:0%"></span></span>'
                    f'<span class="o-pct"><b>0</b>/0</span></div>'
                    f'<small>{g} 组原片精剪 tab 这周还没有交付日在本周的行' + (f' · 本周精剪产能 {(cut_cap or {}).get(g)}' if (cut_cap or {}).get(g) else '') + ' · 不占每周排期产能</small></div>')
            continue
        got = sum(min(int(r['n']), len(r.get('films', []))) for r in rs)
        pace = sum(int(r['n']) for r in rs if r['d'] < T.isoformat())
        gap = pace - got
        state = f'<em class="o-late">落后 {gap}</em>' if gap > 0 else '<em class="o-over">没落下</em>'
        typ = defaultdict(int)
        for r in rs:
            typ[r['typ']] += int(r['n'])
        days = sorted(r['d'] for r in rs)
        cc = (cut_cap or {}).get(g)
        bits = ['、'.join(f'{k} {v}' for k, v in sorted(typ.items(), key=lambda kv: -kv[1])),
                f'交付日 {md(date(days[0]))}–{md(date(days[-1]))}', f'到昨天该交 {pace}，已交 {got}'] + ([f'本周精剪产能 {cc}，tab 里排了 {cap}'] if cc else []) + ['不占每周排期产能']
        tip = f'{g} 组原片精剪 tab 本周 {len(rs)} 行 {cap} 条，成片格已填 {got} 条'
        out += (f'<span class="k">{g} 组精剪</span><div class="pg"><div class="o-cell">'
                f'<span class="o-track" title="{html.escape(tip)}"><span class="o-fill" style="width:{min(100, got / cap * 100):.1f}%"></span><i class="o-pace" style="left:{min(100, pace / cap * 100):.1f}%"></i></span>'
                f'<span class="o-pct"><b>{got}</b>/{cap}{state}</span></div>'
                f'<small>{" · ".join(bits)}</small></div>')
    return out


def agency_week(plan, T):
    """外部和 A 组额外产量取 capacity_by_week。这周的条目里没写的键，逐个沿用最近一周写过的（Reina 11/30：
    A 组这周只给了 A 组的数，知定堂、芦鸣、悦普没给，不能因为这周有条目就把它们算成 0）。"""
    cbw = plan.get('capacity_by_week', {})
    w = monday(T).isoformat()
    weeks = sorted((x for x in cbw if x <= w), reverse=True)
    pick = lambda key: next((cbw[x][key] for x in weeks if isinstance(cbw[x], dict) and isinstance(cbw[x].get(key), (int, float))), 0)
    return {'知定堂星广': pick('星广（知定堂）'), '芦鸣星广': pick('星广（芦鸣，新）'), '唯西星广': pick('唯西A组星广'),
            '悦普星图': pick('抖音星图达人'), '唯西星图': pick('唯西A组星图')}


def supply_html(week_by_group, rows, ext=None):
    """第一屏的本周素材供给总数（Reina 11/23）：唯西排期 + 原片精剪，和「本周素材回收」的合计一致。"""
    wx = {g: week_by_group.get(g, 0) for g in ('A', 'B')}
    cut = defaultdict(int)
    typ = defaultdict(int)
    for r in rows:
        cut[r['g']] += int(r['n'])
        typ[r['typ']] += int(r['n'])
    cut.setdefault('A', 0)
    cut.setdefault('B', 0)
    ext = {k: v for k, v in (ext or {}).items() if v}  # 外部 agency 这周产量（Reina 11/23：悦普星图、知定堂和芦鸣星广也算进总数），取 capacity_by_week
    total = sum(wx.values()) + sum(cut.values()) + sum(ext.values())
    # 精剪按两个维度各拆一次（Reina 11/27：两行混在一起像不 MECE）：谁剪（A/B 组）和剪什么（星广原片/达人原片），每行各自加起来等于总数
    t = ' · '.join(f'{k}原片 {v}' if not k.endswith('原片') else f'{k} {v}' for k, v in sorted(typ.items(), key=lambda kv: -kv[1]))
    card = lambda k, n, sub, cls='': (f'<div class="sup-card{cls}"><div class="cap-k">{k}</div><div class="cap-big"><b>{n}</b> 条</div>'
                                      f'<div class="cap-sub">{sub}</div></div>')
    return ('<div class="supply">'
            + card('本周素材供给', total, '唯西 AI / 真人二创 + 原片精剪' + (' + 星广 + 抖音星图' if ext else ''), ' sup-tot')
            + '<span class="sup-op">=</span>'
            + card('唯西 AI / 真人二创', sum(wx.values()), f'A 组 {wx["A"]} · B 组 {wx["B"]}')
            + '<span class="sup-op">+</span>'
            + card('原片精剪', sum(cut.values()), f'谁剪：A 组 {cut["A"]} · B 组 {cut["B"]}<br>剪什么：{t or "这周精剪 tab 还没排"}')
            + ''.join('<span class="sup-op">+</span>' + card(title, sum(v for _, v in parts), ' · '.join(f'{k} {v}' for k, v in parts))
                      for title, parts in (('星广', [(k[:-2], v) for k, v in ext.items() if k.endswith('星广')]),
                                           ('抖音星图', [(k[:-2], v) for k, v in ext.items() if k.endswith('星图')])) if parts)
            + '</div>')

def cap_html(plan, T, weekly_plan):
    """「本周排期余量」（Reina 11/18）：A、B 组这周还能排多少，大数字放在最上面；下面每天只列已排条数看匀不匀（Reina 11/18：只管每周总量，哪天早做晚做都行，不标每天超、空）。
    产能按 plan 的 cap_day：周一到周五一套、周六周日一套（周六日每组每天约 20 条，AI 和二创 1:1）。
    已排取本周有效排期，和主表及路线图用同一批条目。"""
    cd = plan.get('cap_day')
    if not cd:
        return ''
    mon = T - dt.timedelta(days=T.weekday())
    week = [mon + dt.timedelta(days=i) for i in range(7)]
    got = defaultdict(int)
    for e in weekly_plan:
        if e.get('g') in cd and e.get('t') in ('AI', '二创'):
            got[(e['g'], e['t'], date(e['d']))] += int(e.get('n') or 0)
    cap = lambda g, t, d: cd[g]['we' if d.weekday() >= 5 else 'wd'].get(t, 0)
    # 某一周临时加的产能（Reina 11/18：11/16 这周 A、B 组各加 20 条做「美好生活」新方向），记在 plan 的 cap_extra {周一: {组: {AI/二创: 条数}}}
    ext = plan.get('cap_extra', {}).get(mon.isoformat(), {})
    confirmed = plan.get('capacity_confirmed', {}).get(mon.isoformat(), {})
    xc = lambda g, t: int(ext.get(g, {}).get(t, 0))
    wd_names = '一二三四五六日'
    cards = ''
    for g in ('A', 'B'):
        if g not in cd:
            continue
        sg = {t: sum(got[(g, t, d)] for d in week) for t in ('AI', '二创')}
        sc = {t: sum(cap(g, t, d) for d in week) + xc(g, t) for t in ('AI', '二创')}
        tg, tc = sum(sg.values()), sum(sc.values())
        report = confirmed.get(g)
        occupied = max(tg, sum(report.values())) if report else tg
        left = tc - occupied
        if report:
            parts = '、'.join(f'{html.escape(t)} {n} 条' for t, n in report.items())
            summary = f'确认排产 {occupied} / 本周产能 {tc}，表内已排 {tg} 条。{parts}。'
        else:
            parts = '，'.join(f'{t} 还能排 {sc[t] - sg[t]}' if sc[t] >= sg[t] else f'{t} 超了 {sg[t] - sc[t]}' for t in ('AI', '二创'))
            summary = f'已排 {tg} / 本周产能 {tc}，{parts}'
        big = f'<b>{left}</b> 条' if left >= 0 else f'<b class="over">超 {-left}</b> 条'
        cards += (f'<div class="cap-card" data-cap-group="{g}"><div class="cap-k">{g} 组本周还能排</div><div class="cap-big">{big}</div>'
                  f'<div class="cap-bar"><span style="width:{min(100, occupied / tc * 100):.1f}%"></span></div>'
                  f'<div class="cap-sub">{summary}</div></div>')
    head = ''.join(f'<th data-cap-day class="{"c-today" if d == T else ("c-past" if d < T else "")}">{md(d)}<br>周{wd_names[d.weekday()]}</th>' for d in week)
    rows = ''
    for g in ('A', 'B'):
        if g not in cd:
            continue
        for t in ('AI', '二创', '合计'):
            ts = ('AI', '二创') if t == '合计' else (t,)
            cells = ''.join(f'<td data-cap-day class="{"c-today" if d == T else ("c-past" if d < T else "")}"><b>{sum(got[(g, x, d)] for x in ts)}</b></td>' for d in week)
            n = sum(got[(g, x, d)] for x in ts for d in week)
            c = sum(cap(g, x, d) for x in ts for d in week) + sum(xc(g, x) for x in ts)
            report = confirmed.get(g)
            used = max(n, sum(report.values())) if report and t == '合计' else n
            left = '—' if report and t != '合计' else str(c - used) if c >= used else '超 ' + str(used - c)
            rows += (f'<tr class="{"c-tot" if t == "合计" else ""}" data-cap-group="{g}" data-cap-kind="{t}"><th>{g} 组 {t}</th>{cells}'
                     f'<td class="c-sum"><b>{n}</b><small> / {c}</small></td><td class="c-left">{left}</td></tr>')
    note = html.escape(plan.get('cap_note', ''))
    return (f'<section class="cap"><h2>本周排期余量</h2><div class="cap-cards">{cards}</div>'
            f'<p class="rev-note">本周已排 <b data-cap-total>{sum(got.values())}</b> 条，剔除建议拿掉和顺延的条目。下表的每天条数用来看排得匀不匀。<span data-cap-note>{note}</span></p>'
            f'<div class="scroll"><table class="dt capt"><thead><tr><th></th>{head}<th>表内已排 / 产能</th><th>本周还能排</th></tr></thead><tbody>{rows}</tbody></table></div></section>')


def agency_html(ag, T):
    """「今天要看」里 A、B 组下面：外部 agency（悦普抖音星图达人、知定堂星广）对照每周目标的进度（Reina 11/12）。"""
    if not ag or not ag.get('list'):
        return ''
    e = html.escape
    out = ''
    for g in ag['list']:
        t = g['t'] or 0
        if not t:
            continue
        got, due = g['got'], g['due']
        late = g['late']
        state = f'<em class="o-late">晚了 {len(late)}</em>' if late else ('<em class="o-over">交齐</em>' if got >= t else '')
        today = [x for x in g['todo'] if x['d'] == T.isoformat()]
        bits = [f'排了 {g["sched"]} {g["unit"]}' if g['sched'] != t else '']
        if today:
            bits.append(f'今天档期 {len(today)} {g["unit"]}')
        if g.get('vid') is not None:
            bits.append(f'已交成片 {g["vid"]}')
        if g['t_stale']:
            bits.append('目标沿用上周')
        bits = [b for b in bits if b]
        pend = late + g['todo']
        items = ''.join('<li>' + e(f"{int(x['d'][5:7])}/{int(x['d'][8:])} {x['name'] or '没写账号'}（{x['uc']}）{x['st'] or '没写进度'}" + ('，晚了' if x in late else '')) + '</li>' for x in pend)
        more = f'<details class="lag"><summary>还没{e(g["verb"][-2:])}的 {len(pend)} 行</summary><ul>{items}</ul></details>' if pend else ''
        tip = e(f"本周目标 {t} {g['unit']}（{g['t_note']}），已{g['verb']} {got}；竖线是到昨天该{g['verb'][-2:]}的位置")
        out += (f'<span class="k">{e(g["name"])}</span><div class="pg"><div class="o-cell">'
                f'<span class="o-track" title="{tip}"><span class="o-fill" style="width:{min(100, got / t * 100):.1f}%"></span><i class="o-pace" style="left:{min(100, due / t * 100):.1f}%"></i></span>'
                f'<span class="o-pct"><b>{got}</b>/{t}{state}</span></div>'
                f'<small>{e(g["what"])}{" · " + e(" · ".join(bits)) if bits else ""}</small>{more}</div>')
    return out


def output_html(o):
    """本周实际产出：昨天、累计、预计、完成度。进度条上的竖线是按一周 7 天平摊到昨天该到的位置。"""
    if not o or not o.get('rows'):
        return ''
    e = html.escape
    D, mon = date(o['D']), date(o['mon'])
    pace = o['days'] / 7
    def row(name, sub, y, n, t, cls=''):
        pct = n / t if t else 0
        late = t and pct < pace - .1
        over = pct >= 1
        flag = '<em class="o-late">偏慢</em>' if late else ('<em class="o-over">超预计</em>' if over else '')
        fill = min(100, pct * 100)
        return (f'<tr class="{cls}"><th scope="row">{e(name)}' + (f'<small>{e(sub)}</small>' if sub else '') + '</th>'
                f'<td class="n">{y}</td><td class="n"><b>{n}</b></td><td class="n mu">{t}</td>'
                f'<td class="o-bar"><div class="o-cell"><span class="o-track" title="累计 {n} / 预计 {t}"><span class="o-fill" style="width:{fill:.1f}%"></span><i class="o-pace" style="left:{pace * 100:.1f}%"></i></span>'
                f'<span class="o-pct"><b>{pct:.0%}</b>{flag}</span></div></td></tr>')
    body = ''
    for r in o['rows']:
        sub = ' · '.join(f'{a} {b}' for a, b in r.get('split', []))
        if r['k'] == 'kol':
            sub += f" · 水上 {o.get('water', 0)}"
        body += row(r['name'], sub, r['y'], r['n'], r['t'])
    plan_note = 'AI、二创的预计是这周排期，星广、达人是素材产出日报的每周目标（达人：外部 50 + 唯西 15）。' if o.get('from_plan') else '预计是素材产出日报的每周目标，这周排期还没写进 plan。'
    miss = ('<p class="o-note o-miss">这几个 tab 今天没读到，数偏少：' + e('、'.join(o['missing'])) + '</p>') if o.get('missing') else ''
    return (f'<section class="out" aria-labelledby="out-h"><div class="o-head"><h2 id="out-h">本周实际产出</h2><span>数到 {md(D)}，第 {o["days"]} / 7 天，竖线是今天该到的位置</span>'
            f'<details class="o-more"><summary>口径</summary><p>竖线是一周 7 天平摊到昨天该到的位置，比它低 10 个点以上标偏慢。按实际产出日算：AI、二创看完成时间和文件名日期，星广看成片完成时间，达人看发布日期。{e(plan_note)}达人合作数的是发布的视频条数，水下原片要剪了再投，不等于投放素材；水上只算唯西和悦普，AnyMedia 还没标。自建号不算。</p></details></div>'
            '<div class="o-scroll"><table><thead><tr><th scope="col">类型</th><th scope="col" class="n">昨天</th><th scope="col" class="n">累计</th><th scope="col" class="n">预计</th><th scope="col">完成度</th></tr></thead>'
            f'<tbody>{body}</tbody></table></div>'
            f'{miss}</section>')


def render(tpl, P, fields, rel, T):
    blob = json.dumps(P, ensure_ascii=False, separators=(',', ':')).replace('</', '<\\/')
    rep = dict(fields)
    wk = monday(T).isoformat()
    rep.update(REL=rel, DATE=T.isoformat(), LABEL=label(T), WEEK=week_label(T), NAV_CSS=NAV_CSS, NAV=NAV_HTML.format(rel=rel, date=wk, label=week_label(T)),
               NAV_JS=NAV_JS.format(rel=rel, date=wk))
    live = rel == '../'
    rep['PLAN_MODULE'] = ' type="module"' if live else ''
    rep['PLAN_LOAD'] = (
        "const [liveWeek, liveLighting] = await Promise.all([\n"
        "  import('../tools/schedule_plan_live.js?v=3')\n"
        f"    .then(module => module.schedulePlan('{T.isoformat()}'))\n"
        "    .catch(() => { document.querySelector('[data-plan-status]').hidden = false; return null; }),\n"
        "  import('../tools/weekly_plan.js?v=2').then(module => module.loadRoadmapLighting()).catch(() => null),\n"
        "]);"
        if live else 'const liveWeek = null, liveLighting = null;'
    )
    out = tpl
    for k, v in rep.items():
        out = out.replace('{{' + k + '}}', str(v))
    out = out.replace('__P__', blob)
    out = move_cap_cards(out)
    left = re.findall(r'\{\{[A-Z0-9_]+\}\}', out.replace(blob, ''))
    assert not left, f'没填的占位符 {left}'
    return out


def move_cap_cards(page):
    """Reina 11/20：A、B 组本周还能排的两张卡放到「素材团队执行进度」右边，余量那节只留每天条数表。"""
    i = page.find('<div class="cap-cards">')
    slot = '<div class="top-cap"></div>'
    if i < 0 or slot not in page:
        return page
    depth, j = 0, i
    for m in re.finditer(r'<(/?)div\b', page[i:]):
        depth += -1 if m.group(1) else 1
        if depth == 0:
            j = page.find('>', i + m.start()) + 1
            break
    cards = page[i:j]
    page = page[:i] + page[j:]
    page = page.replace(slot, '<div class="top-cap">' + cards + '</div>', 1)
    # 「本周排期余量」那节（每天条数表）11/20 Reina 说删掉，只留顶部两张卡
    return re.sub(r'<section class="cap">.*?</section>', '', page, count=1, flags=re.S)


def load_uccs(D):
    """日报算好的每个 use case 近 2 周冷启率和过冷启单条带量（compute.py 的 uc_cs2w），取看板日或之前最近一天的日报。"""
    for k in range(0, 4):
        day = (D - dt.timedelta(days=k)).isoformat() if hasattr(D, 'isoformat') else str(D)
        f = os.path.join(ROOT, day, 'index.html')
        if not os.path.exists(f):
            continue
        m = re.search(r'<script[^>]*id="resu[^"]*"[^>]*>(.*?)</script>', open(f, encoding='utf-8').read(), re.S)
        if m:
            v = json.loads(m.group(1)).get('uc_cs2w')
            if v:
                return v[0]
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--data-dir', required=True)
    ap.add_argument('--date', required=True, help='看板当天 T')
    ap.add_argument('--progress')
    ap.add_argument('--agency', help='agency_progress.py 的结果：悦普、知定堂的进度条')
    ap.add_argument('--output', help='schedule_output.py 的结果，页面上的「本周实际产出」')
    ap.add_argument('--root', default=ROOT, help='输出目录，测试时用')
    ap.add_argument('--force', action='store_true')
    a = ap.parse_args()
    T = date(a.date)
    plan = json.load(open(os.path.join(ROOT, 'tools', 'schedule_plan.json'), encoding='utf-8'))
    S = json.load(open(os.path.join(a.data_dir, 'spend.json'), encoding='utf-8'))
    R = json.load(open(os.path.join(a.data_dir, 'roi.json'), encoding='utf-8'))
    D = date(S['D'])
    if T <= D:
        sys.exit(f'T {T} 要晚于数据日 {D}')
    if T != D + dt.timedelta(days=1):
        print(f'WARNING 数据日 {D} 不是 T 的前一天')
    day_dir = os.path.join(a.root, 'schedule', monday(T).isoformat())
    page = os.path.join(day_dir, 'index.html')
    if os.path.exists(page) and 'name="schedule-source" content="manual"' in open(page, encoding='utf-8').read() and not a.force:
        sys.exit(f'{page} 是手工定稿的版本，不覆盖；确实要覆盖加 --force')

    U, total, parts = load_spend(S)
    RU = dict(R['U'])
    if R.get('merged', {}).get('PS03'):
        for _, k in SUB_KEYS:
            RU.pop(k, None)
        RU['PS03'] = R['merged']['PS03']
    GL = R['g']
    days = [D - dt.timedelta(days=13 - i) for i in range(14)]
    fut = [T + dt.timedelta(days=i) for i in range(5)]
    W = [md(d) for d in fut]
    E = view_entries(plan, U, days, D, T)
    # 执行细节只放这一周（周一到周日）的排期行（Reina 11/23：11/16 那周的页面里出现了 11/23 的行，前几天的又没了）
    mon_ = T - dt.timedelta(days=T.weekday())
    DET = [{**e, 'd': md(date(e['d'])), 'late': int(date(e['d']) < T)}
           for e in plan['E'] if not is_deferred(e) and int(e.get('n') or 0) > 0
           and mon_ <= date(e['d']) <= mon_ + dt.timedelta(days=6)]
    B = batch_view(R, plan['GROUPS'])
    X = rule_rows(RU, U, E, GL, W, T)
    WT = total_warn(X, GL['t0'])
    in_week = plan.get('week') == (T - dt.timedelta(days=T.weekday())).isoformat()
    weekly_plan = planned_entries(plan, plan['week']) if in_week else []
    week_counts = defaultdict(int)
    week_by_group = defaultdict(int)
    for e in weekly_plan:
        n = int(e.get('n') or 0)
        week_counts[e['uc']] += n
        week_by_group[e.get('g')] += n
    if not in_week:
        print(f"WARNING schedule_plan.json 的 week 是 {plan.get('week')}，这周的排期还没写进去：页面不显示产能条和结论，排期列是空的")
    lighting = roadmap_lighting(D)
    lit = {u: w for u, w in lighting['weeks'].items() if u not in plan.get('AS_EXPLORE', {})}  # Reina 11/30：路线图点亮过、但这周按探索算的（AS_EXPLORE）
    candidates = list(dict.fromkeys([u for g in plan['GROUPS'] for u in g[1]] + list(week_counts) + list(lit)))
    groups = [['已点亮', [u for u in candidates if u in lit]], ['探索', [u for u in candidates if u not in lit]]]
    listed = set(candidates) | set(plan.get('FOLD', []))
    unlisted = sorted(u for u, x in U.items() if u not in listed and x['c7'] > 0)
    if unlisted:
        print('WARNING 有消耗但不在 GROUPS 里：' + '、'.join(unlisted))
    names = uc_names(plan)
    bars = plan.get('bars', 14)
    production_path = os.path.join(ROOT, 'notes', 'output-items.json')
    production = None
    if os.path.exists(production_path):
        with open(production_path, encoding='utf-8') as source:
            production = json.load(source)
    review = weekly_recovery(weekly_plan, production, R.get('review_facts'), T, D)
    review['items'] += xingtu_items(R.get('hist'), review['week'], review['end'])
    cut_rows, _ = cut_week(os.path.join(ROOT, 'notes', 'cut-items.json'), review['week'], review['end'])  # 原片精剪放进本周素材回收（Reina 11/23）
    review['items'] += cut_items(cut_rows, R.get('review_facts'), T)
    kol = with_links(dict(week=review['week'], end=review['end'], through=review['through'], items=kol_items(R.get('hist'), R.get('review_facts'), review['week'], review['end'], exec_map(os.path.join(os.path.dirname(a.agency), 'agency') if a.agency else ''))))  # 本周达人素材回收（Reina 11/27）
    review['made'] = made_counts(weekly_plan, production, cut_rows, review['week'], T.isoformat())  # 实际完成进度（Reina 11/26）
    diagnostics = R.get('rev', {})
    review.update({k: diagnostics.get(k, default) for k, default in (('bad', []), ('nbad', 0), ('peak', []), ('npeak', 0))})
    P = dict(E=E, DET=DET, U=U, T=total, UC=names, GROUPS=groups, FOLD=plan.get('FOLD', []), PAUSED=plan.get('PAUSED', {}), MT=plan['MT'], MOVES=plan['MOVES'] if in_week else [], WEEK_PLAN=dict(week_counts),
             days=S['days'], X=X, GL=GL, NOTE=ps03_note(parts, plan.get('ps03_note', '')), START=14 - bars, futDays=W,
             futKey={md(d): d.strftime('%m-%d') for d in fut}, today=md(T), year=T.year, W3=f'{md(D - dt.timedelta(days=5))}–{md(D - dt.timedelta(days=3))}', WE=[md(d) for d in days + fut if d.weekday() >= 5],
             DIR=plan.get('DIR', []), AS_EXPLORE=plan.get('AS_EXPLORE', {}), WT=WT, B=B, BT=batch_line(B, groups, D, total, days), LIGHTING=lighting, RETENTION_REVIEW=RETENTION_REVIEW,
             WHY=why_rows(load_why(T), load_batch_notes(), B, names, total, days), BD=batch_detail(R), BN=load_batch_notes(), RT=R.get('rt'), REV=with_links(review), KOL=kol, CUT=cut_entries(cut_rows), WE_PLAN=[{k: e.get(k) for k in ('uc', 'd', 'g', 't', 'n', 'k', 'tpl', 'src', 'sc', 'how', 'tier', 'bt')} for e in weekly_plan], meters=plan.get('meters', []) if in_week else [], HIST=hist_view(R, D), UCCS=load_uccs(D))
    asof = date(plan['asof'])
    prog = json.load(open(a.progress, encoding='utf-8')) if a.progress else None
    if a.progress is None:
        print('WARNING 没给 --progress：页面顶部没有进度那一行')
    if a.output is None:
        print('WARNING 没给 --output：页面没有「本周实际产出」')
    fields = dict(
        SUB=short_sub(plan.get('sub', '')) if in_week and not (prog and any(v.get('week') for v in prog.get('groups', {}).values())) else '',
        PROG=progress_html(prog, T, plan.get('week_total') if in_week else None, week_by_group if in_week else None,
                           plan.get('capacity_confirmed', {}).get(plan['week']) if in_week else None) + cut_progress_html(cut_rows, T, {g: ((plan.get('capacity_by_week', {}).get(monday(T).isoformat(), {}) or {}).get(k) or {}).get('精剪') for g, k in (('A', '唯西A组信息流'), ('B', '唯西B组'))}) + agency_html(json.load(open(a.agency, encoding='utf-8')) if a.agency else None, T),
        CAP=cap_html(plan, T, weekly_plan) if in_week else '',
        SUPPLY=supply_html(week_by_group, cut_rows, agency_week(plan, T)) if in_week else '',
        OUTPUT=output_html(json.load(open(a.output, encoding='utf-8')) if a.output else None),
        D=md(D), RET=short_range(D - dt.timedelta(days=6), D - dt.timedelta(days=1)), T4=md(fut[-1]), TW=full_range(fut[0], fut[-1]),
        PREV=short_range(D - dt.timedelta(days=6), D - dt.timedelta(days=3)), LAST2=short_range(D - dt.timedelta(days=1), D),
        FIRST=short_range(max(D - dt.timedelta(days=7), STABLE), D - dt.timedelta(days=1)), GY=f"{GL['y']:,}",
        FOOT=plan.get('foot_note', ''), BACKTEST=plan.get('backtest', ''),
        MOVES_HEAD=plan.get('moves_head', '要改什么') if T == asof else f"{md(asof)} 提的改动，{plan.get('moves_head', '要改什么')}",
        MOVES_HIDE='' if P['MOVES'] else ' hidden')
    tpl = open(os.path.join(ROOT, 'tools', 'schedule_template.html'), encoding='utf-8').read()
    os.makedirs(day_dir, exist_ok=True)
    open(page, 'w', encoding='utf-8').write(render(tpl, P, fields, '../../', T))

    path = os.path.join(a.root, 'schedules.json')
    lst = json.load(open(path, encoding='utf-8')) if os.path.exists(path) else []
    wk = monday(T).isoformat()
    lst = [r for r in lst if r['date'] != wk]
    lst.append(dict(date=wk, label=week_label(T), updated=T.isoformat(), updated_label=label(T)))
    lst.sort(key=lambda r: r['date'], reverse=True)
    json.dump(lst, open(path, 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
    latest = lst[0]['date'] == wk
    if latest:
        open(os.path.join(a.root, 'schedule', 'index.html'), 'w', encoding='utf-8').write(render(tpl, P, fields, '../', T))
    red = [u for u, x in X.items() if x['warn'] and u in lit]
    print(json.dumps(dict(date=T.isoformat(), week=wk, page=os.path.relpath(page, a.root), D=D.isoformat(), latest=latest, in_week=in_week, all=WT, red={u: X[u]['warn'] for u in red},
                          schedules=[r['date'] for r in lst][:5]), ensure_ascii=False))


if __name__ == '__main__':
    main()
