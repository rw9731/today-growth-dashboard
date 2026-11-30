"""Daily 素材分析 numbers for one data day D.

Usage:
  python3 tools/compute.py --sheet <投放数据_分日 dump.json> --date YYYY-MM-DD --out results.json

<dump.json> is the Google Sheets get_values result for '投放数据_分日'!A1:AB
({"values": [[header...], [row...], ...]}). Columns are found by header name.

Windows (D = the report day, usually yesterday):
- spend columns use D itself;
- 次留率 / 次留成本 use activations on D-3..D-1 with their 次留. Since 11/4 the sheet holds 转化数 and
  深度转化数 (计费时间), both booked on the billing day; load_rows moves ret one day later so the code
  below can keep reading D's cohort from D+1. D's own activations are not complete yet.
- 连续 3 留率 / 成本 use activations on D-5..D-3: the「3日留存」column (AB, from 10/16) is booked
  on the activation day and needs about 3 days to settle, so D-2..D are left out. It is 巨量's
  retention_3d, which we report only when D1, D2 and D3 are all opened. It is not the exact-day
  D3 in the Daily Insight report.
"""
import argparse, glob, datetime as dt, json, os, re, sys
from collections import defaultdict

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import scripts_lib  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
TH = {'scale': 1000, 'min': 500, 'act': 30, 'drop': 200, 'top': 500, 'rank': 300, 'low': 0.8, 'high': 1.25,
      'judge_act': 50, 'stuck_n': 3, 'stuck_cost': 200}  # 判差和「判差还在花」的门槛（Reina 11/4 定）
L1_SHORT = {'AI 个人助理综述': 'AI 综述', '工作沟通与协作': '工作', '个人日程与事务助理': '日程', '学习与成长': '学习',
            '购物与生活服务': '购物', '健康与运动': '健康', '信息检索与追踪': '信息追踪', '出行与旅行': '出行',
            '财务与投资': '理财', '随身记事与个人资料管理': '记事'}
WEEK = '一二三四五六日'

# 库外 materials matched to a UC by what the video actually shows (Reina 10/28).
FUZZY = [('在微信里直接跟Today对话', 'PS03'), ('记住个人偏好推荐礼物', 'NT01'), ('工作要求梳理与执行步骤拆解', 'WK02')]


def lab(d):
    return f'{d.month}/{d.day}'


def num(s):
    s = str(s or '').replace('¥', '').replace(',', '').strip()
    try:
        return float(s)
    except ValueError:
        return 0.0


def pick_video(lk, now=None):
    """投放视频：唯西日报的永久链接优先；没有就用巨量的（签名链接，过期前 1 小时就不用）。"""
    import time
    if lk.get('video'):
        return lk['video']
    if lk.get('type') == '预览' and lk.get('link'):
        return lk['link']
    if lk.get('jl') and int(lk.get('jl_exp', 0)) > (now or time.time()) + 3600:
        return lk['jl']
    return ''


GAIFA_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'gaifa.json')
GAIFA = json.load(open(GAIFA_PATH)) if os.path.exists(GAIFA_PATH) else {}
ZJH_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'zijianhao.json')
ZJH = (json.load(open(ZJH_PATH)).get('ids') or {}) if os.path.exists(ZJH_PATH) else {}
ZJH_NAME = '唯西自建号'
# 星图达人视频（Reina 11/16）：表里来源写 AIGC 的代理星图视频，按 tools/xingtu.json 的素材ID 归「悦普星图」「唯西星图」
XT_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'xingtu.json')
XT = (json.load(open(XT_PATH)).get('ids') or {}) if os.path.exists(XT_PATH) else {}
try:
    STAR = json.load(open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'notes', 'star.json')))
except Exception:  # noqa: BLE001
    STAR = {}


# 3 留、7 留口径（Reina 11/27）：巨量把 3 日、7 日留存改成和 Daily Insight 一样的第 N 天当天回来，回刷到 11/16 前后激活的人；
# 之前激活的还是旧的连续留存（D1 到 DN 每天都打开），不和新口径混算。
RET_NEW = '2026-11-16'

KIND_GRPS = ['AI 素材', '星广', '星图', '真人剪辑', '真人二创']


def kind_grp(kind):
    """素材类型归 5 大类（Reina 11/27：「不要分那么细，就按 ai素材、星广、星图、真人剪辑、真人二创来」）。
    AI 素材 = AI 短剧各改法；星广 = 知定堂星广、唯西星广、唯西自建号（挂在星广任务里）、其他星广；星图 = 悦普星图、唯西星图；
    真人剪辑 = KOC/KOL 原片、只剪辑（没新写台词），客供也放这里；真人二创 = KOC/KOL 换开头、全片重配、二剪（未核对）。"""
    k = (kind or '').split(' · 扩量')[0]
    if k.startswith('AI 短剧'):
        return 'AI 素材'
    if '星图' in k:
        return '星图'
    if '星广' in k or k == ZJH_NAME:
        return '星广'
    if k.startswith(('KOC', 'KOL')):
        return '真人剪辑' if (k.endswith('原片') or k.endswith('只剪辑') or ' · ' not in k) else '真人二创'
    if k == '客供':
        return '真人剪辑'
    return '其他'


def kind_of(src, track, name, mid=None, kl=True):
    """素材类型 = 来源 · 改法（原片 / 只剪辑 / 换开头 / 全片重配 / AI 重拍）；唯西自建号单独一类。
    改法以 tools/gaifa.json（对过字幕的）为准；没对过的二剪写「二剪（未核对）」。kl=True 时名字里有「扩量」再加「· 扩量」。"""
    src, track, name = (src or '').strip(), (track or '').strip(), name or ''
    if (mid and mid in ZJH) or src in (ZJH_NAME, '自建号'):
        # 唯西自建号（Reina 11/9）：视频挂在星广任务里，来源会写星广，按 tools/zijianhao.json 的素材ID 单独算一类
        return ZJH_NAME
    if mid and mid in XT:
        return XT[mid][0]
    if src == '星广' and mid:
        # 星广按任务分两家（Reina 11/15）：知定堂星广的次留没回传，和唯西星广分开看
        t = (STAR.get(mid) or [None, None, None])[2] if len(STAR.get(mid) or []) > 2 else None
        if t == '7706501371755200522':
            return '知定堂星广'
        if t == '7702316618969333810':
            return '唯西星广'
    # 名字比「来源」列准（Reina 11/15：柯煊这类 B 组真人二创，表里来源写成 AIGC，被算成 AI 短剧）：
    # 名字里有 today koc / today kol（或 _koc_、_kol_、KOC非原生、KOL非原生）、又没写 AI素材 / AI重拍 / _AI_ / 照真人 的，按真人 KOC / KOL 算
    # （KOC非原生_全文重配 = 真人 KOC 画面重新配音，Reina 11/15 发发科技说那条）；写了 AI素材、AI重拍、照真人 的算 AI 短剧 · AI 重拍。
    mk = re.search(r'(?i)today\s*(koc|kol)|[_-](koc|kol)[_-]|[_-](koc|kol)非原生', name)
    # 照真人 = AI 照着真人素材重新生成（B 组「…_照真人-b组」、A 组「换…_sjl-…-照真人」），算 AI 短剧 · AI 重拍
    ai_mark = re.search(r'AI素材|AI重拍|[_-]AI[_-]|照真人', name)
    real = bool(mk and not ai_mark)
    if real:
        src = (mk.group(1) or mk.group(2) or mk.group(3)).upper()
    elif mk and ai_mark and src in ('KOC', 'KOL'):
        src = 'AIGC'
    if not real and (src == 'AIGC' or 'AI短剧' in track):
        base = 'AI 短剧'
        dft = 'AI 重拍' if ('照真人' in name or 'AI重拍' in name) else ('改法未核对' if '扩量' in name else '原片')
    elif src in ('KOC', 'KOL'):
        base = src
        dft = '二剪（未核对）' if ('二创' in track or '二创' in name or '扩量' in name or '非原生' in name) else '原片'
        # 名字里写了改法的先用名字的（「KOC非原生_只剪辑」「KOL非原生_全文重配」这类），对过字幕的以 gaifa.json 为准
        for key, val in (('全文重配', '全片重配'), ('全片重配', '全片重配'), ('只剪辑', '只剪辑'), ('换开头', '换开头')):
            if key in name:
                dft = val
                break
    else:
        base, dft = (src or '未标'), ''
    g = (GAIFA.get(mid) or {}).get('gaifa') if mid else None
    k = base + (' · ' + (g or dft) if (g or dft) else '')
    return k + (' · 扩量' if kl and '扩量' in name else '')


def up_day(i):
    """素材ID 里带的上传时间（右移 32 位是 unix 秒），按北京时间取日期。"""
    try:
        return (dt.datetime.utcfromtimestamp(int(i) >> 32) + dt.timedelta(hours=8)).date().isoformat()
    except (ValueError, OverflowError, OSError):
        return ''


def up_time(i):
    try:
        return (dt.datetime.utcfromtimestamp(int(i) >> 32) + dt.timedelta(hours=8)).strftime('%Y-%m-%d %H:%M')
    except (ValueError, OverflowError, OSError):
        return ''


def made_day(name):
    """素材名最后的日期当制作日（20261106 或 261106）；没有就空。"""
    m = re.findall(r'(?<!\d)(20\d{6}|2[5-9]\d{4})(?!\d)', name or '')
    if not m:
        return ''
    x = m[-1] if len(m[-1]) == 8 else '20' + m[-1]
    try:
        return dt.date(int(x[:4]), int(x[4:6]), int(x[6:])).isoformat()
    except ValueError:
        return ''


def base_name(n):
    n = re.sub(r'^推送视频_', '', n.strip())
    n = re.sub(r'\s*\(\d+\)$', '', n)
    n = re.sub(r'[_-]合规修改$', '', n)
    n = re.sub(r'_20\d{6}$', '', n)
    return n


def parent_of(n):
    b = base_name(n)
    i = b.rfind('_扩量')
    return b[:i].rstrip('_') if i > 0 else ''


def load_rows(path):
    vals = json.load(open(path))['values']
    head = vals[0]
    col = {h: i for i, h in enumerate(head)}
    need = {'date': '日期', 'platform': '平台', 'id': '素材ID', 'name': '素材名', 'cost': '消耗', 'act': '激活',
            'ret': '次留', 'l1': '一级分类', 'l2': '二级分类', 'uc': 'UC_ID'}
    miss = [v for v in need.values() if v not in col]
    if miss:
        sys.exit('missing columns: ' + ', '.join(miss))
    # 巨量报表常给新素材返回空素材名（11/13 起），用 notes/names.json（巨量工作台素材库、素材映射 B 列、星广清单补的名字）兜底（Reina 11/14）
    try:
        names = json.load(open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'notes', 'names.json')))
    except Exception:
        names = {}
    out = []
    for r in vals[1:]:
        if not r or not r[0]:
            continue
        g = lambda k: r[col[need[k]]] if col[need[k]] < len(r) else ''
        opt = lambda h: r[col[h]] if h in col and col[h] < len(r) else ''
        out.append({'date': g('date'), 'platform': g('platform'), 'id': g('id'), 'name': g('name').strip() or names.get(g('id'), ''),
                    'cost': num(g('cost')), 'act': num(g('act')), 'ret': num(g('ret')),
                    'l1': g('l1'), 'l2': g('l2'), 'uc': g('uc'), 'src': opt('来源'), 'track': opt('追踪类型'),
                    'r3': num(opt('3日留存')), 'has3': '3日留存' in col and opt('3日留存') != '', 'show': num(opt('展示')),
                    'r7': num(opt('7日留存')), 'has7': '7日留存' in col and opt('7日留存') != ''})
    # 待对应、未标的素材定好 use case（Reina 11/15：日报里不能再有「无 UC」），规则见 tools/uc_resolve.py
    try:
        import uc_resolve
        ucs = json.load(open(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'ucs.json')))
        uc_resolve.resolve_rows(out, ucs)
    except Exception as e:  # noqa: BLE001
        print('WARNING uc_resolve:', e, file=sys.stderr)
    # 次留没回传的星广任务（Reina 11/15 问星广次留率 1%）：知定堂星广任务的投放账户在巨量后台深度转化数就是 0，
    # 激活成本只有 ¥2 到 ¥4，激活和次留不是同一个口径。这些素材的激活不算进激活和次留率（消耗照算），
    # 素材类型单独叫「知定堂星广」，页面上次留写「—」。任务列表在 notes/noret_tasks.json，回传修好了就删掉。
    try:
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        noret = set(json.load(open(os.path.join(root, 'notes', 'noret_tasks.json'))).get('tasks', {}))
        star = json.load(open(os.path.join(root, 'notes', 'star.json')))
        bad = {k for k, v in star.items() if len(v) > 2 and v[2] in noret}
        for r in out:
            if r['id'] in bad:
                r['act_raw'], r['act'], r['ret'], r['r3'], r['r7'], r['noret'] = r['act'], 0.0, 0.0, 0.0, 0.0, True
    except Exception:  # noqa: BLE001
        pass
    return shift_ret(out)


def shift_ret(rows):
    """11/4 起表里激活 = 转化数（计费时间），次留 = 深度转化数（计费时间），都记在计费当天（Reina 定）。
    这里和 week.py 的算法都按「次留记在第二天」写的（D 天的 cohort 看 D+1 的 ret），
    所以读表时把 ret 统一往后挪一天，算出来的就是 D 天深度转化数 ÷ D 天转化数。
    最新一天的 ret 还没回传完，挪出去以后不用。"""
    if not rows:
        return rows
    last = max(r['date'] for r in rows)
    extra = []
    for r in rows:
        v, r['ret'] = r['ret'], 0
        nd = (dt.date.fromisoformat(r['date']) + dt.timedelta(days=1)).isoformat()
        if v and nd <= last:
            extra.append({**r, 'date': nd, 'cost': 0, 'act': 0, 'ret': v, 'r3': 0, 'has3': False, 'r7': 0, 'has7': False, 'show': 0})
    return sorted(rows + extra, key=lambda r: r['date'])


def map_uc(r, ucs):
    """和二、按 use case 的 7 天消耗一样：库外的按素材名模糊归到 use case。"""
    uc = r['uc']
    if uc == '库外':
        for key, u in FUZZY:
            if key in r['name'] and u in ucs:
                return u
    return uc


def uc_cohort_days(rows, ucs, days, key=None):
    """每个 use case 每天激活的人的次留（Reina 11/13，二的次留率悬浮折线和当天次留回补）。
    读表时 shift_ret 已把次留挪到第二天，所以 d 天激活的人的次留在 d+1 那行；d+1 还没有数的天不算。
    返回 ({(uc, d): [激活, 次留, 消耗]}，有次留的天)。全盘用 uc = '__all__'。"""
    last = max((r['date'] for r in rows if r['cost'] > 0 or r['act'] > 0), default='')
    nxt = {d: (dt.date.fromisoformat(d) + dt.timedelta(days=1)).isoformat() for d in days}
    back = {v: k for k, v in nxt.items()}
    st = defaultdict(lambda: [0.0, 0.0, 0.0])
    for r in rows:
        d = r['date']
        if d in nxt and (r['act'] or r['cost']):
            for u in ((key(r) if key else map_uc(r, ucs)), '__all__'):
                st[(u, d)][0] += r['act']; st[(u, d)][2] += r['cost']
        if r['ret'] and d in back:
            for u in ((key(r) if key else map_uc(r, ucs)), '__all__'):
                st[(u, back[d])][1] += r['ret']
    avail = {d for d in days if nxt[d] <= last}
    return st, avail


def rate_series(st, uc, days, avail):
    """[[M/D, 次留率或 None, 激活, 消耗]]，没回传完的天次留率写 None（消耗 Reina 11/14 加，悬浮框下面的柱状图）。"""
    out = []
    for d in days:
        a, rt, c = st.get((uc, d), [0, 0, 0])
        out.append([f'{int(d[5:7])}/{int(d[8:])}', (rt / a if a and d in avail else None), round(a), round(c, 2)])
    return out


# 八、核心 insight 和下一步：use case 分层（Reina 10/31 定的逻辑）
# T1 能放量 + 次留好 → 主攻，多做变式；T2 中等量 + 次留好 → 次优先，小步加量；
# T3 能放量但次留不达标 → 做变式压成本，次留率低的推产品承接；其余是观察。
# 每天按前 5 个报告日各算一遍分层，用来看今天的变化（进出 T1）和一直成立的（连续几天在同一层）。
PLAN_TH = {'big': 0.03, 'mid': 0.008, 'act': 60, 'days': 5}
NO_PLAN = ('待对应', '客供', '库外', '')
CH_NAME = {'ai': 'AI', 'ec': '二创', 'yp': '原片'}


def daily_ret_good(rate, rate_w):
    """日报按同一激活窗口的全盘次留率判好。"""
    return rate is not None and rate_w is not None and rate > rate_w


def daily_ret_word(rate, cpr, rate_w, cpr_w, th):
    if rate is None or rate_w is None:
        return None
    if daily_ret_good(rate, rate_w):
        return '次留好'
    if rate < th['low'] * rate_w or cpr is None:
        return '次留差'
    if cpr_w is not None and cpr > th['high'] * cpr_w:
        return '次留贵'
    return '次留一般'


def ret_good(rate, cpr, rate_w, cpr_w):
    """周报沿用周报的次留判定。"""
    if rate is None:
        return False
    if rate >= 0.30:
        return True
    return (cpr is not None and rate_w is not None and cpr_w is not None
            and rate >= rate_w and cpr <= cpr_w)


def bad_streak(allrows, Dd, th):
    """每条素材连续判差几天（Reina 11/4 定）。

    D 激活的人 D+1 才有次留，表 D+2 上午才看得到，所以 x 这天上午能看的是 x-4 到 x-2 激活的人。
    激活合计至少 judge_act 时，用日报的次留标签判断是否连续判差。
    报告日 D 的页面在 D+1 上午看，从 D+1 上午往回数。返回 {素材ID: {bad_n, bad_first, bad_after, bad_up}}。
    """
    one = dt.timedelta(days=1)
    cost, act, ret = defaultdict(float), defaultdict(float), defaultdict(float)
    tc, ta, tr = defaultdict(float), defaultdict(float), defaultdict(float)
    for r in allrows:
        d = dt.date.fromisoformat(r['date'])
        cost[r['id'], d] += r['cost']; act[r['id'], d] += r['act']; ret[r['id'], d] += r['ret']
        tc[d] += r['cost']; ta[d] += r['act']; tr[d] += r['ret']

    def is_bad(i, x):
        ds = [x - one * k for k in (4, 3, 2)]
        c = sum(cost[i, d] for d in ds); a = sum(act[i, d] for d in ds); rt = sum(ret[i, d + one] for d in ds)
        C = sum(tc[d] for d in ds); A = sum(ta[d] for d in ds); R = sum(tr[d + one] for d in ds)
        if a < th['judge_act'] or not A or not R:
            return False
        return daily_ret_word(rt / a, c / rt if rt else None, R / A, C / R, th) in ('次留差', '次留贵')

    out = {}
    for i in {r['id'] for r in allrows}:
        n, x = 0, Dd + one
        while n < 60 and is_bad(i, x):
            n += 1
            x -= one
        if not n:
            continue
        first = x + one  # 第一次判差那天上午
        after = sum(cost[i, first + one * k] for k in range((Dd - first).days + 1))
        on_first = cost[i, first]
        out[i] = {'bad_n': n, 'bad_first': first.isoformat(), 'bad_after': round(after, 2),
                  'bad_up': n >= 2 and cost[i, Dd] >= 500 and cost[i, Dd] >= 1.5 * on_first}
    return out


def chan_of(src, track, name):
    src, track, name = (src or '').strip(), (track or '').strip(), name or ''
    if src == 'AIGC' or 'AI短剧' in track:
        return 'ai'
    if src in ('KOC', 'KOL'):
        return 'ec' if ('二创' in track or '二创' in name or '扩量' in name) else 'yp'
    return ''


def tiers_for(allrows, ucs, Dd, th):
    """报告日 Dd 的 use case 分层：消耗看 Dd-3..Dd 四天，次留看 Dd-3..Dd-1 激活。数据不够返回 None。"""
    D = [(Dd - dt.timedelta(days=k)).isoformat() for k in (3, 2, 1, 0)]
    W = D[:3]
    NEXT = {D[i]: D[i + 1] for i in range(3)}
    R = [r for r in allrows if r['date'] in D]
    if not any(r['date'] == D[0] for r in R) or not any(r['date'] == D[3] for r in R):
        return None
    S = lambda rows, d, k: sum(r[k] for r in rows if r['date'] == d)

    def stats(rows):
        c = sum(S(rows, d, 'cost') for d in W)
        a = sum(S(rows, d, 'act') for d in W)
        rt = sum(S(rows, NEXT[d], 'ret') for d in W)
        ok = a >= th['act']
        return {'spend4': sum(r['cost'] for r in rows), 'cost_w': c, 'act_w': a,
                'rate': rt / a if ok else None, 'cpr': c / rt if ok and rt else None}

    g = stats(R)
    rate_w, cpr_w = g['rate'] or 0, g['cpr'] or 1e9
    tot4 = g['spend4'] or 1
    by_uc = defaultdict(list)
    for r in R:
        if r['uc'] in NO_PLAN or r['uc'] not in ucs or '旧编号' in ucs[r['uc']].get('short', ''):
            continue
        by_uc[r['uc']].append(r)
    out = {}
    for uc, rs in by_uc.items():
        s = stats(rs)
        if s['spend4'] <= 0:
            continue
        s.update({'uc': uc, 'short': ucs[uc]['short'], 'l1': ucs[uc]['l1'], 'share4': s['spend4'] / tot4,
                  'cost27': S(rs, D[3], 'cost'), 'n27': len({r['id'] for r in rs if r['date'] == D[3] and r['cost'] > 0})})
        s['ch'] = {c: stats([r for r in rs if chan_of(r['src'], r['track'], r['name']) == c]) for c in CH_NAME}
        rate, cpr = s['rate'], s['cpr']
        good = daily_ret_good(rate, rate_w)
        big = s['share4'] >= PLAN_TH['big']
        mid = s['share4'] >= PLAN_TH['mid'] and s['act_w'] >= PLAN_TH['act']
        s['tier'] = 'T1' if big and good else 'T3' if big else 'T2' if mid and good else 'T0'
        flag = ''
        if s['tier'] == 'T3' and rate is not None:
            if rate >= 0.95 * rate_w and cpr is not None and cpr <= 1.05 * cpr_w:
                flag = '差一点进 T1'
            elif rate < 0.9 * rate_w:
                flag = '次留率低'
            else:
                flag = '次留率未超过全盘'
        s['flag'] = flag
        out[uc] = s
    return {'uc': out, 'rate_w': rate_w, 'cpr_w': cpr_w, 'tot4': tot4, 'date': D[3]}


def build_plan(allrows, ucs, Dd, kt, th):
    n = PLAN_TH['days']
    hist = [tiers_for(allrows, ucs, Dd - dt.timedelta(days=k), th) for k in range(n - 1, -1, -1)]  # 最早到今天
    days = [h['date'] for h in hist if h]
    hist = [h for h in hist if h]
    cur = hist[-1]
    rows = []
    for uc, s in cur['uc'].items():
        seq = [h['uc'][uc]['tier'] if uc in h['uc'] else '' for h in hist]
        streak = 0
        for t in reversed(seq):
            if t == seq[-1]:
                streak += 1
            else:
                break
        prev = seq[-2] if len(seq) > 1 else ''
        s['hist'] = seq
        s['streak'] = streak
        s['prev'] = prev
        s['change'] = '' if not prev or prev == s['tier'] else prev + ' → ' + s['tier']
        if not prev and len(seq) > 1:
            s['change'] = '新出现'
        if len(hist) > 1 and uc in hist[-2]['uc']:
            p = hist[-2]['uc'][uc]
            s['d_rate'] = (s['rate'] - p['rate']) if s['rate'] is not None and p['rate'] is not None else None
            s['d_cpr'] = (s['cpr'] - p['cpr']) if s['cpr'] is not None and p['cpr'] is not None else None
        else:
            s['d_rate'] = s['d_cpr'] = None
        rows.append(s)
    # 前一天在层里、今天不见了的（四天消耗归零）
    gone = []
    if len(hist) > 1:
        for uc, p in hist[-2]['uc'].items():
            if uc not in cur['uc'] and p['tier'] != 'T0':
                gone.append({'uc': uc, 'short': p['short'], 'prev': p['tier']})
    order = {'T1': 0, 'T2': 1, 'T3': 2, 'T0': 3}
    rows.sort(key=lambda r: (order[r['tier']], -r['spend4']))
    meta = {'th': PLAN_TH, 'rate_w': cur['rate_w'], 'cpr_w': cur['cpr_w'], 'tot4': cur['tot4'], 'days': days, 'gone': gone,
            'ch_names': CH_NAME}

    # 剪辑手法：按改法合并（不分 KOC / KOL）
    agg = defaultdict(lambda: [0.0, 0.0, 0.0, 0.0, 0])
    agg3 = defaultdict(lambda: [0.0, 0.0, 0.0])
    for k in kt:
        ps = k['kind'].split(' · ')
        if ps[0] == 'AI 短剧':
            key = 'AI 短剧 · ' + (ps[1] if len(ps) > 1 else '原片')
        elif ps[0] in ('KOC', 'KOL'):
            key = '真人原片' if len(ps) > 1 and ps[1] == '原片' else (ps[1] if len(ps) > 1 else '')
        else:
            continue
        x = agg[key]
        x[0] += k['cost_w']; x[1] += k['act_w']; x[2] += (k['rate'] or 0) * k['act_w'] if k['rate'] is not None else 0
        x[3] += k['cost27']; x[4] += k['n27']
        y = agg3[key]; y[0] += k.get('cost3', 0); y[1] += k.get('act3', 0); y[2] += k.get('ret3', 0)
    method = []
    for key, (c, a, rt, c27, n_) in agg.items():
        ok = a >= th['act'] and rt
        c3, a3, r3 = agg3[key]
        ok3 = a3 >= th['act'] and r3
        method.append({'method': key, 'cost_w': c, 'act_w': a, 'rate': rt / a if ok else None, 'cpr': c / rt if ok else None,
                       'cost27': c27, 'n27': n_, 'act3': a3, 'rate3': r3 / a3 if ok3 else None, 'cpr3': c3 / r3 if ok3 else None})
    method.sort(key=lambda x: -x['cost_w'])
    return {'uc': rows, 'meta': meta, 'method': method}



def plat_split(allrows, Dd, n=5):
    """分端（Reina 11/16）：近 n 天每天 iOS 和安卓各自的消耗、激活、激活成本、次留率、次留成本、连续 3 留率。
    次留按计费时间口径：X 天激活的人的次留在 shift_ret 之后记在 X+1 天，所以用 X+1 天的 ret；最新一天还没回传，写 None。
    连续 3 留按激活日记、约 3 天才稳，只给 D-3 及更早、表里有 3日留存 的天。"""
    days = [(Dd - dt.timedelta(days=k)).isoformat() for k in range(n - 1, -1, -1)]
    last = Dd.isoformat()
    agg = defaultdict(lambda: defaultdict(float))
    has3 = set()
    for r in allrows:
        p = r['platform'] if r['platform'] in ('iOS', '安卓') else None
        if not p:
            continue
        a = agg[(r['date'], p)]
        a['cost'] += r['cost']; a['act'] += r['act']; a['ret'] += r['ret']; a['r3'] += r['r3']
        if r.get('has3') and r['act']:
            has3.add(r['date'])
    nxt = lambda d: (dt.date.fromisoformat(d) + dt.timedelta(days=1)).isoformat()
    lim3 = (Dd - dt.timedelta(days=3)).isoformat()
    out = []
    tot = {p: defaultdict(float) for p in ('iOS', '安卓')}
    for d in days:
        row = {'date': d}
        for p, k in (('iOS', 'ios'), ('安卓', 'and')):
            a, b = agg[(d, p)], agg[(nxt(d), p)]
            c, ac = a['cost'], a['act']
            ret = b['ret'] if d < last else None
            ok3 = d <= lim3 and d in has3
            row[k] = {'cost': c, 'act': ac, 'cpa': c / ac if ac else None,
                      'ret': ret, 'rate': (ret / ac if ac and ret is not None else None),
                      'cpr': (c / ret if ret else None),
                      'rate3': (a['r3'] / ac if ok3 and ac else None), 'cpr3': (c / a['r3'] if ok3 and a['r3'] else None)}
            t = tot[p]; t['cost'] += c; t['act'] += ac
            if ret is not None:
                t['c_r'] += c; t['a_r'] += ac; t['ret'] += ret
            if ok3:
                t['c3'] += c; t['a3'] += ac; t['r3'] += a['r3']
        allc = row['ios']['cost'] + row['and']['cost']
        row['ios_share'] = row['ios']['cost'] / allc if allc else None
        out.append(row)
    sm = {'date': 'sum'}
    for p, k in (('iOS', 'ios'), ('安卓', 'and')):
        t = tot[p]
        sm[k] = {'cost': t['cost'], 'act': t['act'], 'cpa': t['cost'] / t['act'] if t['act'] else None,
                 'ret': t['ret'], 'rate': t['ret'] / t['a_r'] if t['a_r'] else None, 'cpr': t['c_r'] / t['ret'] if t['ret'] else None,
                 'rate3': t['r3'] / t['a3'] if t['a3'] else None, 'cpr3': t['c3'] / t['r3'] if t['r3'] else None}
    allc = sm['ios']['cost'] + sm['and']['cost']
    sm['ios_share'] = sm['ios']['cost'] / allc if allc else None
    return out + [sm]


def plat_uc(allrows, days, ucs=None, min_cost=3000):
    """分端看 use case（Reina 11/16）：days 这几天激活的人，按 use case × 端算消耗、激活、次留率、次留成本。
    次留按计费时间口径（shift_ret 之后 X 天激活的人的次留在 X+1 天）；days 里最新一天的次留没回传就不算进次留。"""
    last = max(r['date'] for r in allrows)
    nxt = lambda d: (dt.date.fromisoformat(d) + dt.timedelta(days=1)).isoformat()
    dset = set(days); rset = {d for d in days if nxt(d) <= last}
    rset_next = {nxt(d) for d in rset}
    g = defaultdict(lambda: defaultdict(float))
    for r in allrows:
        p = {'iOS': 'ios', '安卓': 'and'}.get(r['platform'])
        if not p:
            continue
        k = r['uc'] or '—'
        if r['date'] in dset:
            g[(k, p)]['cost'] += r['cost']; g[(k, p)]['act'] += r['act']
        if r['date'] in rset:
            g[(k, p)]['c_r'] += r['cost']; g[(k, p)]['a_r'] += r['act']
        if r['date'] in rset_next:
            g[(k, p)]['ret'] += r['ret']
    keys = {k for k, _ in g}
    out = []
    for k in keys:
        row = {'uc': k, 'short': ((ucs or {}).get(k) or {}).get('short', ''), 'l1': ((ucs or {}).get(k) or {}).get('l1', '')}
        for p in ('ios', 'and'):
            a = g[(k, p)]
            row[p] = {'cost': a['cost'], 'act': a['act'], 'cpa': a['cost'] / a['act'] if a['act'] else None,
                      'rate': a['ret'] / a['a_r'] if a['a_r'] >= 30 else None, 'cpr': a['c_r'] / a['ret'] if a['ret'] and a['a_r'] >= 30 else None,
                      'a_r': a['a_r']}
        row['cost'] = row['ios']['cost'] + row['and']['cost']
        row['ios_share'] = row['ios']['cost'] / row['cost'] if row['cost'] else None
        if row['cost'] >= min_cost:
            out.append(row)
    out.sort(key=lambda x: -x['cost'])
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--sheet', required=True)
    ap.add_argument('--date', required=True)
    ap.add_argument('--out', required=True)
    ap.add_argument('--linklib', help="get_values dump of '素材链接库'!A1:D (optional preview links)")
    ap.add_argument('--uploads', help='up_js.py 读出来的巨量当天上传清单（默认 notes/uploads-D.json），用来补上没花钱的新素材')
    ap.add_argument('--acct', help='acct_save.py 存的素材 × 账户汇总（默认 notes/acct-D.json），用来算投放账户数和账户跑起来率')
    a = ap.parse_args()

    Dd = dt.date.fromisoformat(a.date)
    days = [Dd - dt.timedelta(days=k) for k in (3, 2, 1, 0)]
    D = [d.isoformat() for d in days]
    W = D[:3]
    NEXT = {D[i]: D[i + 1] for i in range(3)}
    days3 = [Dd - dt.timedelta(days=k) for k in (5, 4, 3)]
    W3 = [d.isoformat() for d in days3]
    # 7 留（Reina 11/27 加）：D-9..D-7 激活的人，第 7 天 D 才过完，T 早上表里才有
    days7 = [Dd - dt.timedelta(days=k) for k in (9, 8, 7)]
    W7 = [d.isoformat() for d in days7]
    monday = (Dd - dt.timedelta(days=Dd.weekday())).isoformat()
    th = dict(TH, week=monday, retention_rule='market_rate')

    ucs = json.load(open(os.path.join(HERE, 'ucs.json')))
    links = json.load(open(os.path.join(HERE, 'links.json')))
    if a.linklib:
        for r in json.load(open(a.linklib))['values'][1:]:
            if len(r) > 1 and r[0] and r[1].startswith('http'):
                e = links.setdefault(r[0], {})
                e.setdefault('video', r[1])
    allrows = load_rows(a.sheet)
    have = {r['date'] for r in allrows}
    if D[3] not in have:
        sys.exit(f'NO_DATA {D[3]}: sheet ends at {max(have)}')

    first, names = {}, {}
    for r in allrows:
        if r['cost'] > 0 and r['date'] <= D[3] and (r['id'] not in first or r['date'] < first[r['id']]):
            first[r['id']] = r['date']
        if r['name']:
            names[r['id']] = r['name']
    R = [r for r in allrows if r['date'] in D]
    R3 = [r for r in allrows if r['date'] in W3]
    R7 = [r for r in allrows if r['date'] in W7]
    for r in R + R3 + R7:
        r['fuzzy'] = False
        if r['uc'] == '库外':
            for key, uc in FUZZY:
                if key in r['name'] and uc in ucs:
                    r['uc'], r['l1'], r['l2'], r['fuzzy'] = uc, ucs[uc]['l1'], ucs[uc]['l2'], True
                    break
    unknown = sorted({r['uc'] for r in R if r['uc'] not in ucs})
    have3 = {d for d in W3 if any(r['has3'] for r in R3 if r['date'] == d)}

    def w3(rows):
        """连续 3 留：D-5..D-3 激活的人，消耗 / 激活 / 3日留存都按激活日。三天里有没出数的天就不算。"""
        rows = [r for r in rows if r['date'] in have3]
        c, a_, r3 = sum(r['cost'] for r in rows), sum(r['act'] for r in rows), sum(r['r3'] for r in rows)
        ok = len(have3) == 3 and a_ >= th['act']
        return {'cost3': c, 'act3': a_, 'ret3': r3, 'rate3': r3 / a_ if ok else None, 'cpr3': c / r3 if ok and r3 else None}

    have7 = {d for d in W7 if any(r.get('has7') for r in R7 if r['date'] == d)} if W7[0] >= RET_NEW else set()

    def w7(rows):
        """7 留：D-9..D-7 激活的人（按激活日记）。11/16 前激活的是旧的连续留存口径，不算。"""
        rows = [r for r in rows if r['date'] in have7]
        c, a_, r7 = sum(r['cost'] for r in rows), sum(r['act'] for r in rows), sum(r.get('r7', 0) for r in rows)
        ok = len(have7) == 3 and a_ >= th['act']
        return {'cost7': c, 'act7': a_, 'ret7': r7, 'l7_rate': r7 / a_ if ok else None, 'l7_cpr': c / r7 if ok and r7 else None}

    def group3(key):
        g, g7 = defaultdict(list), defaultdict(list)
        for r in R3:
            g[key(r)].append(r)
        for r in R7:
            g7[key(r)].append(r)
        return {k: {**(w3(g[k]) if k in g else NO3_3), **(w7(g7[k]) if k in g7 else NO7)} for k in set(g) | set(g7)}
    NO3_3 = {'cost3': 0, 'act3': 0, 'ret3': 0, 'rate3': None, 'cpr3': None}
    NO7 = {'cost7': 0, 'act7': 0, 'ret7': 0, 'l7_rate': None, 'l7_cpr': None}
    NO3 = {**NO3_3, **NO7}

    S = lambda rows, d, k, p=None: sum(r[k] for r in rows if r['date'] == d and (p is None or r['platform'] == p))

    def win(rows):
        return (sum(S(rows, d, 'cost') for d in W), sum(S(rows, d, 'act') for d in W),
                sum(S(rows, NEXT[d], 'ret') for d in W))

    cw, aw, rw = win(R)
    o = {'cost27': S(R, D[3], 'cost'), 'cost26': S(R, D[2], 'cost'), 'act27': S(R, D[3], 'act'), 'act26': S(R, D[2], 'act'),
         'ios27': S(R, D[3], 'cost', 'iOS'), 'n27': len({r['id'] for r in R if r['date'] == D[3] and r['cost'] > 0}),
         'rate_w': rw / aw if aw else None, 'cpr_w': cw / rw if rw else None}
    o['cpa27'] = o['cost27'] / o['act27'] if o['act27'] else None
    o['cpa26'] = o['cost26'] / o['act26'] if o['act26'] else None
    o['cpa25'] = S(R, D[1], 'cost') / S(R, D[1], 'act') if S(R, D[1], 'act') else None
    for i, n in [(0, 'rate24'), (1, 'rate25'), (2, 'rate26')]:
        a_ = S(R, D[i], 'act')
        o[n] = S(R, D[i + 1], 'ret') / a_ if a_ else None
    o['cpr25'] = S(R, D[1], 'cost') / S(R, D[2], 'ret') if S(R, D[2], 'ret') else None
    o['cpr26'] = S(R, D[2], 'cost') / S(R, D[3], 'ret') if S(R, D[3], 'ret') else None
    g3 = w3(R3)
    o['rate3_w'], o['cpr3_w'], o['act3'] = g3['rate3'], g3['cpr3'], g3['act3']
    g7 = w7(R7)
    o['l7_rate_w'], o['l7_cpr_w'], o['act7'] = g7['l7_rate'], g7['l7_cpr'], g7['act7']
    o['l7_days'] = [(sum(r.get('r7', 0) for r in R7 if r['date'] == d) / a_) if d in have7 and (a_ := sum(r['act'] for r in R7 if r['date'] == d)) else None for d in W7]
    o['rate3_days'] = [(sum(r['r3'] for r in R3 if r['date'] == d) / a_) if d in have3 and (a_ := sum(r['act'] for r in R3 if r['date'] == d)) else None for d in W3]

    def label(rate, cpr, cost):
        # 素材：三天消耗过 scale 算能放量
        w = daily_ret_word(rate, cpr, o['rate_w'], o['cpr_w'], th)
        return ('能放量' if cost > th['scale'] else '量小') + ' + ' + w if w else '样本不够'

    def share_label(rate, cpr, spend4):
        # use case、素材类型：四天消耗占全盘 3% 以上算能放量
        w = daily_ret_word(rate, cpr, o['rate_w'], o['cpr_w'], th)
        if not w:
            return '样本不够'
        return ('能放量' if spend4 / ((cw + o['cost27']) or 1) >= PLAN_TH['big'] else '量小') + ' + ' + w

    # 一级
    t27 = S(R, D[3], 'cost') or 1
    bl = []
    l1_3 = group3(lambda r: r['l1'])
    for l1 in dict.fromkeys(r['l1'] for r in R):
        rs = [r for r in R if r['l1'] == l1]
        run = lambda d: len({r['id'] for r in rs if r['date'] == d and r['cost'] > 0})
        day_rate = lambda i: (S(rs, D[i + 1], 'ret') / S(rs, D[i], 'act')) if S(rs, D[i], 'act') >= th['act'] else None
        c, a_, rt = win(rs)
        ok = a_ >= th['act']
        bl.append({'l1': l1, 'n27': run(D[3]), 'n26': run(D[2]), 'cost27': S(rs, D[3], 'cost'), 'share27': S(rs, D[3], 'cost') / t27,
                   'act27': S(rs, D[3], 'act'), 'cpa27': (S(rs, D[3], 'cost') / S(rs, D[3], 'act')) if S(rs, D[3], 'act') else None,
                   'cost26': S(rs, D[2], 'cost'), 'rate': rt / a_ if ok else None, 'cpr': (c / rt) if ok and rt else None,
                   'rate24': day_rate(0), 'rate25': day_rate(1), 'rate26': day_rate(2)})
        bl[-1].update(l1_3.get(l1, NO3))
    bl.sort(key=lambda x: -x['cost27'])

    # 素材
    by_id = defaultdict(list)
    for r in R:
        by_id[r['id']].append(r)
    mat = []
    id_3 = group3(lambda r: r['id'])
    SCRIPTS = scripts_lib.load()
    # 脚本规律：三天激活够的素材，按脚本特征分组
    pat_items = []
    for i, rs in by_id.items():
        c_, a__, rt_ = win(rs)
        pat_items.append({'id': i, 'cost': c_, 'act': a__, 'ret': rt_})
    patterns = scripts_lib.patterns(pat_items, SCRIPTS, th['act'])
    for i, rs in by_id.items():
        c, a_, rt = win(rs)
        c27 = S(rs, D[3], 'cost')
        f = first.get(i, '')
        # 三天花够、激活够的打标签；昨天花到消耗排行门槛但还没次留的也放进来（新上线 / 样本不够）
        top_in = min(th['top'], th['rank'])  # 消耗排行要列的都放进来（Reina 11/11：门槛降到 ¥300 后 ¥300–500 的被漏掉了）
        if a_ >= th['act'] and (c >= th['min'] or c27 >= top_in):
            rate = rt / a_
            cpr = c / rt if rt else None
            g = label(rate, cpr, c)
        elif c27 >= top_in:
            rate = cpr = None
            g = '新上线' if f >= D[2] else '样本不够'
        else:
            continue
        uc = rs[0]['uc']
        lk = links.get(i, {})
        ltype = lk.get('type', '')
        video = pick_video(lk)
        link = '' if ltype == '预览' else lk.get('link', '')
        mat.append({'id': i, 'group': g, 'name': names.get(i, i), 'first': f, 'is_new': f >= th['week'], 'l1': rs[0]['l1'],
                    'kind': kind_of(rs[0]['src'], rs[0]['track'], names.get(i, i), i),
                    'l2': rs[0]['l2'], 'uc': uc, 'short': ucs.get(uc, {}).get('short', ''), 'cost_w': c, 'act_w': a_,
                    'rate': rate, 'cpr': cpr, 'cost27': S(rs, D[3], 'cost'), 'act27': S(rs, D[3], 'act'),
                    'link': link, 'link_type': ltype if link else '', 'video': video})
        mat[-1].update(id_3.get(i, NO3))
        mat[-1]['script'] = scripts_lib.summary(SCRIPTS.get(i))
    mat.sort(key=lambda x: -x['cost27'])  # 严格按昨天消耗排，分组看标签
    good = [m for m in mat if m['group'] in ('能放量 + 次留好', '量小 + 次留好')]

    # 二、按 use case 点开的素材明细（Reina 11/12）：每个 use case 当天有消耗的素材按消耗排，前 UCM_N 条，其余合成一行
    UCM_N = 15
    mat_by = {m['id']: m for m in mat}
    ucm = defaultdict(list)
    for i, rs in by_id.items():
        r27 = [r for r in rs if r['date'] == D[3]]
        c27 = sum(r['cost'] for r in r27)
        if c27 <= 0:
            continue
        m = mat_by.get(i)
        c, a_, rt = win(rs)
        ok = a_ >= th['act']
        lk = links.get(i, {})
        ltype = lk.get('type', '')
        link = '' if ltype == '预览' else lk.get('link', '')
        ucm[r27[0]['uc']].append({
            'id': i, 'name': names.get(i, i), 'first': first.get(i, ''), 'kind': kind_of(r27[0]['src'], r27[0]['track'], names.get(i, i), i),
            'group': m['group'] if m else '', 'cost27': c27, 'act27': sum(r['act'] for r in r27),
            'cost_w': c, 'act_w': a_, 'rate': rt / a_ if ok else None, 'cpr': (c / rt) if ok and rt else None,
            'video': (m or {}).get('video') or pick_video(lk), 'link': link, 'link_type': ltype if link else ''})
    uc_mats = []
    for uc, ms in ucm.items():
        ms.sort(key=lambda x: -x['cost27'])
        tot = sum(x['cost27'] for x in ms) or 1
        for k, x in enumerate(ms[:UCM_N]):
            uc_mats.append({'uc': uc, 'rank': k + 1, 'share': x['cost27'] / tot, **x})
        if len(ms) > UCM_N:
            rest = ms[UCM_N:]
            uc_mats.append({'uc': uc, 'rest_n': len(rest), 'rest_cost': sum(x['cost27'] for x in rest), 'share': sum(x['cost27'] for x in rest) / tot})

    # 扩量素材和它的原素材比：原素材按截至 D-1 激活的全部 cohort 算
    by_base = defaultdict(set)
    for i, n in names.items():
        by_base[base_name(n)].add(i)
    hist = defaultdict(lambda: defaultdict(lambda: [0.0, 0.0, 0.0]))
    for r in allrows:
        if r['date'] <= D[3]:
            x = hist[r['id']][r['date']]
            x[0] += r['cost']; x[1] += r['act']; x[2] += r['ret']
    # 全盘每天的次留率（按激活日），用来给原素材算「同期全盘」
    day_act, day_ret = defaultdict(float), defaultdict(float)
    for r in allrows:
        day_act[r['date']] += r['act']; day_ret[r['date']] += r['ret']
    nxt = lambda d: (dt.date.fromisoformat(d) + dt.timedelta(days=1)).isoformat()
    day_rate = {d: day_ret[nxt(d)] / a for d, a in day_act.items() if a and nxt(d) <= D[3]}
    def cohort(ids):
        c = a_ = rt = base = 0.0
        for i in ids:
            for d, x in hist[i].items():
                nd = nxt(d)
                if nd <= D[3]:
                    c += x[0]; a_ += x[1]; rt += hist[i][nd][2] if nd in hist[i] else 0
                    base += x[1] * day_rate.get(d, 0)
        return c, a_, rt, (base / a_ if a_ else None)
    kl = []
    for m in good:
        par = parent_of(m['name'])
        if not par:
            continue
        src_ids = by_base.get(par, set()) - {m['id']}
        c, a_, rt, base = cohort(src_ids)
        kl.append({'id': m['id'], 'name': m['name'], 'kind': m['kind'], 'uc': m['uc'], 'short': m['short'], 'group': m['group'],
                   'rate': m['rate'], 'cpr': m['cpr'], 'cost_w': m['cost_w'], 'act_w': m['act_w'], 'cost27': m['cost27'], 'act27': m['act27'],
                   'src_name': par, 'src_ids': sorted(src_ids), 'src_n': len(src_ids), 'src_cost': c, 'src_act': a_,
                   'src_rate': rt / a_ if a_ >= th['act'] else None, 'src_cpr': c / rt if a_ >= th['act'] and rt else None,
                   'src_base': base, 'src_first': min((first[i] for i in src_ids if i in first), default='')})
    kl.sort(key=lambda x: -x['cost27'])

    gs = {'n_scale': sum(m['group'] == '能放量 + 次留好' for m in mat), 'n_pot': sum(m['group'] == '量小 + 次留好' for m in mat),
          'n_drop': sum(m['cost27'] < th['drop'] for m in good)}

    # use case
    by_uc = defaultdict(list)
    for r in R:
        by_uc[r['uc']].append(r)
    uct = []
    uc_3 = group3(lambda r: r['uc'])
    for uc, rs in by_uc.items():
        c, a_, rt = win(rs)
        c27 = S(rs, D[3], 'cost')
        if not (c > 0 or c27 > 0):
            continue
        ok = a_ >= th['act']
        rate = rt / a_ if ok else None
        cpr = (c / rt) if ok and rt else None
        st = share_label(rate, cpr, c + c27)
        uct.append({'uc': uc, 'status': st, 'short': ucs.get(uc, {}).get('short', ''), 'l1': rs[0]['l1'],
                    'n27': len({r['id'] for r in rs if r['date'] == D[3] and r['cost'] > 0}), 'cost_w': c, 'act_w': a_,
                    'rate': rate, 'cpr': cpr, 'cost27': c27, 'act27': S(rs, D[3], 'act'), 'n_good': sum(1 for m in good if m['uc'] == uc)})
        uct[-1].update(uc_3.get(uc, NO3))
    uct.sort(key=lambda x: -x['cost27'])
    # 每个 use case 最近 7 天消耗（Reina 11/4 定，二、按 use case 的柱状图）
    d7 = [(Dd - dt.timedelta(days=k)).isoformat() for k in range(6, -1, -1)]
    cost7 = defaultdict(float)
    for r in allrows:
        if r['date'] not in d7:
            continue
        uc = r['uc']
        if uc == '库外':
            for key, u in FUZZY:
                if key in r['name'] and u in ucs:
                    uc = u
                    break
        cost7[(uc, r['date'])] += r['cost']
    for u in uct:
        u['days7'] = [[f'{int(d[5:7])}/{int(d[8:])}', round(cost7[(u['uc'], d)], 2)] for d in d7]
    # 每个 use case 最近 7 天每天激活的人的次留率（Reina 11/13：二的次留率悬浮看折线；{D} 当天的要后天回补）
    st7, av7 = uc_cohort_days(allrows, ucs, d7)
    for u in uct:
        u['rate7'] = rate_series(st7, u['uc'], d7, av7)
    rate7_all = rate_series(st7, '__all__', d7, av7)
    # 一级分类同样的 7 天次留率和消耗（Reina 11/14：一、按一级分类的次留率也要悬浮看走势）
    st7l, av7l = uc_cohort_days(allrows, ucs, d7, key=lambda r: r['l1'])
    for b_ in bl:
        b_['rate7'] = rate_series(st7l, b_['l1'], d7, av7l)
    # 标签和前一天比（Reina 11/13：标签后面加箭头）：读前一天日报页面里存的 uc_tbl
    prev_d = (Dd - dt.timedelta(days=1)).isoformat()
    prev_page = os.path.join(os.path.dirname(HERE), prev_d, 'index.html')
    if os.path.exists(prev_page):
        mm = re.search(r'<script type="application/json" id="results">(.*?)</script>', open(prev_page).read(), re.S)
        if mm:
            previous = json.loads(mm.group(1).replace('<\\/', '</'))
            pu = {x['uc']: x for x in previous.get('uc_tbl', [])}
            market = (previous.get('overview') or [{}])[0]
            for u in uct:
                x = pu.get(u['uc'])
                if x:
                    status = x.get('status') or ''
                    word = daily_ret_word(x.get('rate'), x.get('cpr'), market.get('rate_w'), market.get('cpr_w'), th)
                    if word and ' + ' in status:
                        status = status.split(' + ', 1)[0] + ' + ' + word
                    u['prev_status'] = status; u['prev_rate'] = x.get('rate'); u['prev_cpr'] = x.get('cpr')
    # 每条素材最近 7 天消耗（Reina 11/4 定，四、昨天消耗排行的柱状图）
    cost7_m = defaultdict(float)
    for r in allrows:
        if r['date'] in d7:
            cost7_m[(r['id'], r['date'])] += r['cost']
    for m in mat:
        m['days7'] = [[f'{int(d[5:7])}/{int(d[8:])}', round(cost7_m[(m['id'], d)], 2)] for d in d7]
    # 排位（Reina 11/20，头部变式用，核心看消耗）：近 3 天（D-2 到 D）消耗在这 3 天所有花了钱的素材里排百分位；
    # ≥P98 头部（虚线框），≥P99 S 级（实线框）。首次消耗 3 天内的另外标「首花第几天」，是刚冒出来的新头部。
    import bisect
    d3set = set(D[1:4])
    dcost = defaultdict(float)
    for r in allrows:
        if r['date'] in d3set and r['cost'] > 0:
            dcost[r['id']] += r['cost']
    rk_pool = sorted(dcost.values())
    pq = lambda P, p: round(P[min(len(P) - 1, int(len(P) * p))]) if P else None
    rank_meta = {'p98': pq(rk_pool, .98), 'p99': pq(rk_pool, .99), 'n': len(rk_pool)}
    Dd3 = dt.date.fromisoformat(D[3])
    for m in mat:
        v = dcost.get(m['id'])
        if not v or len(rk_pool) < 50:
            continue
        m['rk'] = round(bisect.bisect_left(rk_pool, v) / len(rk_pool) * 100, 1); m['rk_v'] = round(v)
        if m.get('first'):
            age = (Dd3 - dt.date.fromisoformat(m['first'])).days + 1
            if age <= 3:
                m['rk_age'] = age
    streak = bad_streak(allrows, Dd, th)
    for m in mat:
        m.update(streak.get(m['id'], {}))

    # 昨天上新 = D 上传到巨量的全部素材（Reina 11/9 改成按上传算，团队要看 制作 -> 上传 -> 消耗）。
    # 上传时间取素材ID 里带的时间；没花钱的素材投放表里没有，从巨量素材库清单（notes/uploads-D.json）补。
    up_path = a.uploads or os.path.join(os.path.dirname(HERE), 'notes', f'uploads-{D[3]}.json')
    upl = json.load(open(up_path)) if os.path.exists(up_path) else None
    rows_by_id = defaultdict(list)
    for r in allrows:
        if r['date'] <= D[3]:
            rows_by_id[r['id']].append(r)
    U = {i for i in rows_by_id if up_day(i) == D[3]} | set((upl or {}).get('items', {}))
    newd = []
    for i in U:
        rs = rows_by_id.get(i, [])
        name = names.get(i) or (upl or {}).get('items', {}).get(i, i)
        rd = [r for r in rs if r['date'] == D[3]]
        lk = links.get(i, {})
        ltype = lk.get('type', '')
        link = '' if ltype == '预览' else lk.get('link', '')
        if rs:
            uc, l1, src, track = rs[0]['uc'], rs[0]['l1'], rs[0]['src'], rs[0]['track']
        else:
            mu = [c for c in re.findall(r'(?<![A-Z])([A-Z]{2}\d{2})(?!\d)', name) if c in ucs]
            uc = mu[0] if mu else '库外'
            l1 = ucs.get(uc, {}).get('l1', '')
            low = name.lower().replace('_', ' ')
            src = 'KOC' if 'today koc' in low or 'todaykoc' in low else 'KOL' if 'today kol' in low or 'todaykol' in low else 'AIGC'
            track = ''
        newd.append({'id': i, 'name': name, 'kind': kind_of(src, track, name, i), 'uc': uc, 'short': ucs.get(uc, {}).get('short', ''), 'l1': l1,
                     'made': made_day(name), 'up': up_time(i), 'first': first.get(i, ''),
                     'cost27': sum(r['cost'] for r in rd), 'act27': sum(r['act'] for r in rd),
                     'link': link, 'link_type': ltype if link else '', 'video': pick_video(lk)})
    # 之前上传、D 才第一次花钱的，只在汇总里按上传日数一下
    early = defaultdict(lambda: [0, 0.0])
    for i, f in first.items():
        if f == D[3] and up_day(i) < D[3]:
            e = early[up_day(i)]
            e[0] += 1
            e[1] += sum(r['cost'] for r in rows_by_id[i] if r['date'] == D[3])
    newd_meta = {'uploads': bool(upl), 'up_n': (upl or {}).get('n'), 'early': [{'up': d, 'n': n, 'cost27': c} for d, (n, c) in sorted(early.items())]}
    # 没找到视频的「推送视频_X」用同一条成片 X 的视频（推送是同一个视频换了素材 ID）
    strip = lambda n: re.sub(r'_20\d{6}$', '', n.replace('推送视频_', '', 1)).strip()
    by_strip = defaultdict(list)
    for i, n in names.items():
        by_strip[strip(n)].append(i)
    for m in newd:
        if m['video']:
            continue
        for j in by_strip.get(strip(m['name']), []):
            v = pick_video(links.get(j, {}))
            if j != m['id'] and v:
                m['video'] = v
                break
    newd.sort(key=lambda x: (-x['cost27'], x['up']))

    # 被建和带量（Reina 11/9 放进日报第五节）：投放账户数 = 有展示的账户数（近似被建次数的下限）；
    # 账户跑起来 = 该账户首次展示后 3 天内花到 ¥100；带量 = 投放表里首次消耗起头 3 天、7 天的消耗、单日最高、第几天过 ¥1,000。
    acct_path = a.acct or os.path.join(os.path.dirname(HERE), 'notes', f'acct-{D[3]}.json')
    acct = json.load(open(acct_path)) if os.path.exists(acct_path) else None
    AI = (acct or {}).get('items', {})
    for m in newd:
        x = AI.get(m['id'])
        m['acc_show'] = x[1] if x else (0 if acct else None)
        m['acc_d'] = x[6] if x else (0 if acct else None)
    # 集中度（Reina 11/11）：D 当天单项目最高消耗、占这条素材 D 总消耗多少、在几个项目里花了钱（conc_js.py 按项目拆）。
    conc_path = os.path.join(os.path.dirname(HERE), 'notes', f'conc-{D[3]}.json')
    conc = json.load(open(conc_path)).get('items', {}) if os.path.exists(conc_path) else None
    if conc is not None:
        for m in mat:
            x = conc.get(m['id'])
            if x and x[0] > 0:
                m['conc_top'], m['conc_share'], m['conc_n'] = x[1], round(x[1] / x[0], 3), x[2]
    # 当天次留（Reina 11/11）：D 当天激活的人的次留要 T+2 才看得到，由下一天出日报时 rt_backfill.py 回补成 notes/rtday-D.json；重跑 D 时带上
    rtd_path = os.path.join(os.path.dirname(HERE), 'notes', f'rtday-{D[3]}.json')
    rtd_note = json.load(open(rtd_path)) if os.path.exists(rtd_path) else None
    cost_by = defaultdict(lambda: defaultdict(float))
    cost_bp = {'i': defaultdict(lambda: defaultdict(float)), 'a': defaultdict(lambda: defaultdict(float))}  # 分端（Reina 11/19 冷启分端表）
    for r in allrows:
        if r['date'] <= D[3]:
            cost_by[r['id']][r['date']] += r['cost']
            cost_bp['i' if r.get('platform') == 'iOS' else 'a'][r['id']][r['date']] += r['cost']
    rdays = [(Dd - dt.timedelta(days=k)).isoformat() for k in range(9, -1, -1)]
    recent = []
    for i, dd in cost_by.items():
        u = up_day(i)
        if u not in rdays:
            continue
        spent = sorted(d for d, c in dd.items() if c > 0)
        if not spent:
            continue
        f = spent[0]
        obs = (Dd - dt.date.fromisoformat(f)).days + 1
        seq = [dd.get((dt.date.fromisoformat(f) + dt.timedelta(days=k)).isoformat(), 0.0) for k in range(min(obs, 14))]
        r0 = rows_by_id[i][0] if rows_by_id.get(i) else None
        nm = names.get(i, i)
        x = AI.get(i)
        lk = links.get(i, {})
        recent.append({'id': i, 'name': nm, 'kind': kind_of(r0['src'], r0['track'], nm, i).split(' · ')[0] if r0 else '',
                       'uc': r0['uc'] if r0 else '', 'short': ucs.get(r0['uc'], {}).get('short', '') if r0 else '',
                       'made': made_day(nm), 'up': up_time(i), 'first': f, 'obs': obs,
                       'c3': round(sum(seq[:3])) if obs >= 3 else None, 'c7': round(sum(seq[:7])) if obs >= 7 else None,
                       'peak': round(max(seq)), 'd1k': next((k + 1 for k, c in enumerate(seq) if c >= 1000), None), 'tot': round(sum(dd.values())),
                       'acc_show': x[1] if x else None, 'acc_spend': x[2] if x else None, 'acc_100': x[3] if x else None,
                       'acc_ok': bool(x) and (Dd - dt.date.fromisoformat(x[0])).days >= 2,
                       'video': pick_video(lk), 'link': '' if lk.get('type') == '预览' else lk.get('link', ''), 'link_type': lk.get('type', '')})
    recent.sort(key=lambda m: (-(m['c3'] or 0), -m['tot']))

    # 冷启（Reina 11/11，朱艺涛提的牵引指标）：看上传当天 + 第二天（CSW = 2 天，Reina 11/11 从 4 天改成 2 天，第二天就能看）的激活，过「前 7 个上传日的素材同一窗口激活」的 80 分位，算过冷启。
    # 窗口按上传日算，不按首次消耗日：窗口里还没花起来本身就是没过冷启。窗口最后一天的数出来以后这批就定了。
    # 分母 = 这天上传的全部素材：巨量素材库清单 notes/uploads-日期.json ∪ 投放表里有消耗的 ∪ 工作台有展示的。
    CSW = 3  # Reina 11/18：冷启窗口改成上传当天 + 第二天 + 第三天
    act_by, ret_by = defaultdict(lambda: defaultdict(float)), defaultdict(lambda: defaultdict(float))
    show_by = defaultdict(lambda: defaultdict(float))
    day_tot = defaultdict(float)
    for r in allrows:
        if r['date'] <= D[3]:
            show_by[r['id']][r['date']] += r.get('show', 0)
            act_by[r['id']][r['date']] += r['act']
            ret_by[r['id']][r['date']] += r['ret']
            day_tot[r['date']] += r['cost']
    first_sp = {i: min(d for d, c in dd.items() if c > 0) for i, dd in cost_by.items() if any(c > 0 for c in dd.values())}
    D1 = (Dd - dt.timedelta(days=1)).isoformat()
    nx = lambda k: (dt.date.fromisoformat(k) + dt.timedelta(days=1)).isoformat()

    def win3(i, u):
        u0 = dt.date.fromisoformat(u)
        ks = [(u0 + dt.timedelta(days=k)).isoformat() for k in range(CSW)]
        a3 = sum(act_by[i].get(k, 0) for k in ks if k <= D[3])
        c3 = sum(cost_by[i].get(k, 0) for k in ks if k <= D[3])
        ar = sum(act_by[i].get(k, 0) for k in ks if k <= D1)
        rr = sum(ret_by[i].get(nx(k), 0) for k in ks if k <= D1)  # 分日表里 X 激活的次留记在 X+1 那行
        return a3, c3, (rr / ar if ar else None), ar, ks[-1] <= D[3]
    # 门槛按每个上传日自己的 cohort 定（Reina 11/11）：用上传日前 CSW+6 天到前 CSW 天（共 7 个上传日，Reina 11/11 从 30 天改成 7 天）上传、花过钱的素材（窗口都已走完），
    # B = 它们窗口激活的 80 分位（主口径）；C = 它们窗口激活占当时全盘激活比例的 80 分位 × 这批窗口里全盘激活（去掉预算影响）。
    q = lambda L, p_: sorted(L)[int(len(L) * p_)] if L else None
    day_act = defaultdict(float)
    for r in allrows:
        if r['date'] <= D[3]:
            day_act[r['date']] += r['act']
    mkt_act = lambda u: sum(day_act.get((dt.date.fromisoformat(u) + dt.timedelta(days=k)).isoformat(), 0) for k in range(CSW))
    spent_w = {i: win3(i, up_day(i))[:2] for i in first_sp if up_day(i)}
    _thc = {}

    # Reina 11/17：冷启门槛改成固定花费 ¥400（窗口两天花费 ≥ ¥400 算过）。原来的 80 分位激活门槛上传一多就掉到个位数（约 ¥150），区分不出会跑起来的素材：
    # 10/27–11/11 上传的 773 条，两天激活 20 个以上（约 ¥400）的后来累计花到 ¥2,000 有 43%，6–9 个的 17%，和 1–5 个差不多。
    # 「去掉预算影响」的门槛 = ¥400 × 这批窗口里全盘每天平均花费 ÷ 10/27–11/11 全盘每天平均花费。
    CS_COST = 400
    _bd = [day_tot.get((dt.date(2026, 10, 27) + dt.timedelta(days=k)).isoformat(), 0) for k in range(16)]
    CS_BASE_MKT = sum(_bd) / len(_bd) if any(_bd) else None

    def cs_thr(u):
        if u in _thc:
            return _thc[u]
        u0 = dt.date.fromisoformat(u)
        f0, f1 = (u0 - dt.timedelta(days=CSW + 6)).isoformat(), (u0 - dt.timedelta(days=CSW)).isoformat()
        bw = [(a_, c_, up_day(i)) for i, (a_, c_) in spent_w.items() if f0 <= up_day(i) <= f1]
        u0_ = dt.date.fromisoformat(u)
        wd_ = [(u0_ + dt.timedelta(days=k)).isoformat() for k in range(CSW) if u0_ + dt.timedelta(days=k) <= Dd]
        mk_c = sum(day_tot.get(k, 0) for k in wd_) / len(wd_) if wd_ else 0
        sh = None
        mk = mkt_act(u)
        _thc[u] = {'b': CS_COST, 'c': round(CS_COST * mk_c / CS_BASE_MKT) if CS_BASE_MKT and mk_c else None, 'share': sh, 'mkt': round(mk),
                   'from': f0, 'to': f1, 'n': len(bw), 'med': q([x[0] for x in bw], 0.5), 'c80': round(q([x[1] for x in bw], 0.8)) if bw else None}
        return _thc[u]
    upl_names, upl_days = {}, set()
    for k in range(60):
        dd_ = (Dd - dt.timedelta(days=k)).isoformat()
        up_ = os.path.join(os.path.dirname(HERE), 'notes', f'uploads-{dd_}.json')
        if os.path.exists(up_):
            upl_days.add(dd_)
            for i, v in json.load(open(up_)).get('items', {}).items():
                upl_names[i] = v[0] if isinstance(v, list) else v

    def root_of(n):
        n = re.sub(r'^推送视频_', '', n or '').strip()
        m = re.match(r'(.+?)-\s*([A-Z]{1,3}\d{2})-\s*(?:[A-Za-z]+-)?\d{1,2}(?!\d)', n)
        if m:
            return re.sub(r'^.*?[-_]', '', m.group(1)).strip(' -_') + '（' + m.group(2) + '）' if '-' in m.group(1) else m.group(1) + '（' + m.group(2) + '）'
        m = re.search(r'_(?:today ?)?(?:koc|kol)_(.+?)_(?:二创|精剪|精简|扩量)', n, re.I)
        if m:
            return m.group(1).replace('_', ' ').strip()
        n = n.split('_扩量')[0]
        return re.sub(r'[_-]\s*(20)?\d{6}.*$', '', n).strip(' -_')
    every = set(cost_by) | set(upl_names) | set(AI)
    nm_of = lambda i: names.get(i) or upl_names.get(i) or i
    roots_by_day = defaultdict(lambda: defaultdict(int))
    for i in every:
        roots_by_day[up_day(i)][root_of(nm_of(i))] += 1
    rec_by = {m['id']: m for m in recent}
    cs_mats = []
    for u in rdays:
        THU = cs_thr(u)
        ids = {i for i in every if up_day(i) == u}
        for i in ids:
            n = nm_of(i)
            r0 = rows_by_id[i][0] if rows_by_id.get(i) else None
            if r0:
                uc, src, track = r0['uc'], r0['src'], r0['track']
            else:
                mu = [c for c in re.findall(r'(?<![A-Z])([A-Z]{2}\d{2})(?!\d)', n) if c in ucs]
                uc = mu[0] if mu else '库外'
                low = n.lower().replace('_', ' ')
                src = 'KOC' if 'today koc' in low or 'todaykoc' in low else 'KOL' if 'today kol' in low or 'todaykol' in low else 'AIGC'
                track = ''
            rt = root_of(n)
            prev = sum(roots_by_day[(dt.date.fromisoformat(u) - dt.timedelta(days=k)).isoformat()].get(rt, 0) for k in range(1, 15))
            x = AI.get(i)
            e = {'id': i, 'name': n, 'up': up_time(i), 'kind': kind_of(src, track, n, i, kl=False), 'uc': uc, 'short': ucs.get(uc, {}).get('short', ''),
                 'root': rt, 'same': roots_by_day[u][rt], 'prev14': prev,
                 'acc_show': x[1] if x else None, 'acc_100': x[3] if x else None}
            a3, c3, r3, ar, done = win3(i, u)
            e.update({'first': first_sp.get(i, ''), 'a3': round(a3), 'c3': round(c3), 'r3': r3, 'ar3': round(ar),
                      'st': 'pass' if c3 >= CS_COST else ('fail' if done else 'wait'),
                      'st_c': 'pass' if THU and THU['c'] and c3 >= THU['c'] else ('fail' if done else 'wait')})
            # 分端冷启（Reina 11/19）：这一端窗口 3 天花到 ¥400 算这端过
            for p_ in ('i', 'a'):
                cp_ = sum(cost_bp[p_][i].get((dt.date.fromisoformat(u) + dt.timedelta(days=k)).isoformat(), 0) for k in range(CSW) if (dt.date.fromisoformat(u) + dt.timedelta(days=k)).isoformat() <= D[3])
                e['c3_' + p_] = round(cp_)
                e['st_' + p_] = 'pass' if cp_ >= CS_COST else ('fail' if done else 'wait')
            if i not in first_sp or first_sp[i] > (dt.date.fromisoformat(u) + dt.timedelta(days=CSW - 1)).isoformat():
                e['nospend'] = True  # 窗口里一分钱没花
            m = rec_by.get(i)
            lk = links.get(i, {})
            e['video'] = (m or {}).get('video') or pick_video(lk)
            cs_mats.append(e)
    batches = []
    for u in rdays:
        g = [m for m in recent if m['up'][:10] == u]
        cg = [m for m in cs_mats if m['up'][:10] == u]
        if not g and not cg:
            continue
        sh = [m for m in g if m['acc_show']]
        s_show = sum(m['acc_show'] for m in sh)
        full = (Dd - dt.date.fromisoformat(u)).days >= 2
        c3s = [m['c3'] for m in g if m['c3'] is not None]
        npass, nfail, nwait = (sum(1 for m in cg if m['st'] == k) for k in ('pass', 'fail', 'wait'))
        cpass, cwait = (sum(1 for m in cg if m.get('st_c') == k) for k in ('pass', 'wait'))
        THU = cs_thr(u) or {}
        batches.append({'up': u, 'n': len(g), 'full': full, 'acc_mean': round(s_show / len(sh), 1) if sh else None,
                        'pass': (sum(m['acc_100'] for m in sh) / s_show) if s_show and full else None,
                        'any': (sum(1 for m in g if (m['acc_100'] or 0) > 0) / len(g)) if full and acct and g else None,
                        'c3_med': sorted(c3s)[len(c3s) // 2] if full and c3s else None,
                        'k1': sum(1 for m in g if m['d1k']) / len(g) if g else 0, 'tot': sum(m['tot'] for m in g),
                        'n_up': len(cg), 'upl': u in upl_days, 'cs_pass': npass, 'cs_fail': nfail, 'cs_wait': nwait,
                        'cs': npass / len(cg) if cg and not nwait else None, 'cs_sofar': npass / len(cg) if cg else None,
                        'win_end': (dt.date.fromisoformat(u) + dt.timedelta(days=CSW - 1)).isoformat(),
                        'mkt': round(sum(day_tot.get((dt.date.fromisoformat(u) + dt.timedelta(days=k)).isoformat(), 0) for k in range(CSW) if (dt.date.fromisoformat(u) + dt.timedelta(days=k)) <= Dd) / max(1, min(CSW, (Dd - dt.date.fromisoformat(u)).days + 1))),
                        'mkt_prev': round(sum(day_tot.get((dt.date.fromisoformat(u) - dt.timedelta(days=k)).isoformat(), 0) for k in range(1, 8)) / 7),
                        'th': THU.get('b'), 'th_c': THU.get('c'), 'th_share': THU.get('share'), 'th_mkt': THU.get('mkt'), 'th_from': THU.get('from'), 'th_to': THU.get('to'),
                        'th_n': THU.get('n'), 'th_med': THU.get('med'), 'th_c80': THU.get('c80'),
                        'cs_pass_c': cpass, 'cs_c': cpass / len(cg) if cg and not cwait else None, 'cs_c_sofar': cpass / len(cg) if cg else None})
    newd_meta['cs_th'] = (cs_thr(D[3]) or {}).get('b')
    newd_meta['cs_win'] = CSW
    pj_path = os.path.join(os.path.dirname(HERE), 'notes', f'proj-{D[3]}.json')  # proj_save.py：新素材建进几个项目、项目里怎么分钱
    pjd = json.load(open(pj_path)) if os.path.exists(pj_path) else None
    if pjd:
        PJ, MP = pjd.pop('projects', []), pjd.pop('mat_proj', {})
        # 同原片或同场景的其他版本在同一批项目里花了多少（看二剪、扩量是不是被自己的原片或别的版本挤掉）
        root_c = {}
        for m in cs_mats:  # 冷启素材都在最近 10 天，mat_proj 存了最近 14 天上传的
            ks_ = MP.get(m['id'], [])
            m['npj'] = len(ks_)
            sib, own, top = 0.0, 0.0, defaultdict(float)
            for k in ks_:
                for mid, c in PJ[k][2]:
                    if mid == m['id']:
                        own += c
                        continue
                    if mid not in root_c:
                        root_c[mid] = root_of(nm_of(mid))
                    if root_c[mid] == m['root']:
                        sib += c
                        top[mid] += c
            if sib > 0:
                t_ = max(top, key=top.get)
                m['sib'] = [round(sib), round(own), nm_of(t_), round(top[t_]), up_day(t_), t_, pick_video(links.get(t_, {}))]  # 第 6、7 项：同原片那条的 ID 和视频（Reina 11/12：要点进去看有多像）
        for b in batches:
            cg = [m for m in cs_mats if m['up'][:10] == b['up'] and 'npj' in m]
            lo, hi = [m for m in cg if m['a3'] < 10], [m for m in cg if m['a3'] >= 10]
            if not lo:
                continue
            med = lambda L: sorted(L)[len(L) // 2] if L else None
            ks = {k for m in lo for k in MP.get(m['id'], [])}
            # 钱去了哪：冷启窗口那几天（上传当天起 CSW 天，到 D 为止）全盘的钱，按素材上传日分新老（用投放分日表，按天准）
            wd = [(dt.date.fromisoformat(b['up']) + dt.timedelta(days=k)).isoformat() for k in range(CSW)]
            wd = [d_ for d_ in wd if d_ <= D[3]]
            sp = defaultdict(float)
            for i_, dd_ in cost_by.items():
                c_ = sum(dd_.get(d_, 0) for d_ in wd)
                if c_ > 0:
                    sp[i_] = c_
            tot_ = sum(sp.values())
            old_ = sum(c for i_, c in sp.items() if up_day(i_) < b['up'])
            self_ = sum(c for i_, c in sp.items() if up_day(i_) == b['up'])
            top_old = sorted(((c, i_) for i_, c in sp.items() if up_day(i_) < b['up']), reverse=True)[:3]
            # 装这批没拿到量素材的项目自己有没有起量（Reina 11/11）：项目总花费、有没有高热老素材（更早上传、在项目里花到 ¥1,000）
            ptot = {k: sum(c for _, c in PJ[k][2]) for k in ks}
            phot = {k: any(c >= 1000 and up_day(mid) < b['up'] for mid, c in PJ[k][2]) for k in ks}
            pj_stat = {'pj_lt100': round(sum(1 for k in ks if ptot[k] < 100) / len(ks), 3) if ks else None,
                       'pj_med': round(sorted(ptot.values())[len(ptot) // 2]) if ks else None,
                       'pj_clean': round(sum(1 for k in ks if not phot[k]) / len(ks), 3) if ks else None}
            b['why_low'] = {**pj_stat, 'n': len(lo), 'npj_lo': med([m['npj'] for m in lo]), 'npj_hi': med([m['npj'] for m in hi]), 'zero': sum(1 for m in lo if not m['npj']),
                            'n_proj': len(ks), 'mats_med': med([PJ[k][1] for k in ks]), 'old_share': round(old_ / tot_, 3) if tot_ else None, 'self_share': round(self_ / tot_, 3) if tot_ else None, 'win_tot': round(tot_),
                            'top_old': [[nm_of(i_), round(c), up_day(i_)] for c, i_ in top_old], 'days': [wd[0], wd[-1]]}
    # 新素材的钱从新项目还是老项目来（Reina 11/18，回应「新素材要同时往新老项目建」）：项目 ID 高 32 位是创建时间。
    # 看 D-3 到 D-1 上传、在 proj-D.json 里的新素材：进的项目里老项目（素材上传前建的）占几成、花到的钱几成来自老项目、各自几成项目花到钱。
    if pjd:
        pj_day = lambda i: dt.datetime.fromtimestamp(int(i) >> 32, dt.timezone(dt.timedelta(hours=8))).date().isoformat()
        f0, f1 = (Dd - dt.timedelta(days=3)).isoformat(), (Dd - dt.timedelta(days=1)).isoformat()  # 只看最近 3 个上传日：冷启窗口里的钱；放长了会混进跑起来以后新建项目扩量的钱
        sl = {'old': [0, 0, 0.0], 'new': [0, 0, 0.0]}  # [进了, 花到钱, 花费]
        nmat = 0
        for mid, ks in (pjd.get('mat_proj') or {}).items():
            u = up_day(mid)
            if not (f0 <= u <= f1):
                continue
            nmat += 1
            for k in ks:
                pj = pjd['projects'][k]
                c = next((c for x, c in pj[2] if x == mid), 0)
                g = sl['old' if pj_day(pj[0]) < u else 'new']
                g[0] += 1
                g[1] += c > 0
                g[2] += c
        ct = sl['old'][2] + sl['new'][2]
        tot_sl = sl['old'][0] + sl['new'][0]
        pjd = {**pjd, 'newold': {'from': f0, 'to': f1, 'n': nmat, 'slot_old': round(sl['old'][0] / tot_sl, 3) if tot_sl else None,
                                 'cost_old': round(sl['old'][2] / ct, 3) if ct else None, 'cost': round(ct),
                                 'hit_old': round(sl['old'][1] / sl['old'][0], 3) if sl['old'][0] else None,
                                 'hit_new': round(sl['new'][1] / sl['new'][0], 3) if sl['new'][0] else None}}
    newd_meta['proj'] = pjd
    # 二剪和对比版本像到什么程度（Reina 11/11）：画面重合比例、台词相似度，notes/vsim-D.json
    # 合并 D 及以前的 vsim 文件（Reina 11/12：冷启硬伤要用，比过一次就一直算），同一条以最近一次为准
    VS = {}
    for fn in sorted(glob.glob(os.path.join(os.path.dirname(HERE), 'notes', 'vsim-*.json'))):
        if os.path.basename(fn)[6:16] <= D[3]:
            VS.update(json.load(open(fn)).get('items', {}))
    if VS:
        rev_ = {}  # 名字 → 素材ID，给对比的那条找视频（Reina 11/12）
        for i_, n_ in list(names.items()) + list(upl_names.items()):
            rev_.setdefault(n_, i_)
        for m in cs_mats:
            if m['id'] in VS:
                m['vsim'] = list(VS[m['id']])
                ri = rev_.get(m['vsim'][0])  # 对比的那条的 ID 和视频附在第 4、5 项
                if ri:
                    m['vsim'] = m['vsim'][:3] + [ri, pick_video(links.get(ri, {}))]
    # 冷启没过按三类排查（Reina 11/12）：内容硬伤 → 测试充分度 → 方向。先看有没有硬伤，再看有没有拿到测试量，拿到量还没过再看方向。
    # 硬伤：notes/content-flags.json（人工看片）+ 和对比版本画面重合 ≥ 60%（vsim）+ 审核要求修改还在投（notes/review-D.json）。
    # 测试量：上传当天 + 第二天展示 ≥ CS_SHOW 算拿到了；没拿到的按项目数据找原因（没进智擎项目、只进 iOS、项目都没起量、项目的钱给了别的素材）。
    # 方向：最近 10 个上传日里「没硬伤、拿到测试量」的素材，按 use case 和素材类型算过冷启比例，比整体低一半算方向弱。
    CS_SHOW = 5000
    # 测试充分度（Reina 11/18 定）：看新素材被放进什么样的项目、在里面拿没拿到量。项目数据里的花费是 D-9 到 D（10 天）。
    # 已跑量项目 = 10 天花到 CS_RUN 以上的项目；老头部 = 比这条素材早上传、占项目花费 CS_HEAD 以上的素材；
    # 实测项目 = 素材自己花到 CS_PJ_C 以上的项目，≥ CS_PJ 个算测够了。
    # 没测够的分三类：没进已跑量项目（投放侧）→ 已跑量项目都被老头部占着（换项目）→ 进了没头部的已跑量项目也没拿到量（素材本身）。
    # 依据 11/8–11/15 上传的 374 条、1.8 万个素材×项目：不花钱的项目里新素材花到 ¥20 的 0.2%；老头部占 ≥90% 的 1.6%、70–90% 3.9%；没头部的项目按 10 天花费 ¥100–500 2.4%、¥2,000–1 万 7.7%、1 万以上 12.1%。
    CS_RUN, CS_HEAD = 2000, 0.7
    CS_GOOD = 5  # 进了 ≥ 5 个没老头部的已跑量项目算机会给够了（Reina 11/18 问 3 个是不是太少：过冷启的素材中位进了 6 个，P25 3 个；3–4 个过冷启 3%，5–7 个 20%）
    CS_PJ, CS_PJ_C = 3, 20
    CS_PJ_OK = 5
    AUD_SKIP = {'疑似AIGC'}
    fl_path = os.path.join(os.path.dirname(HERE), 'notes', 'content-flags.json')
    FLAGS = json.load(open(fl_path)).get('items', {}) if os.path.exists(fl_path) else {}
    REV = {}
    for k in range(4):
        rp = os.path.join(os.path.dirname(HERE), 'notes', f'review-{(Dd - dt.timedelta(days=k)).isoformat()}.json')
        if os.path.exists(rp):
            rv = json.load(open(rp))
            for x in rv.get('need_fix', []):
                REV.setdefault(x['id'], 'fix')
            for x in rv.get('no_table', []) + rv.get('not_reviewed', []):
                REV.setdefault(x['id'], 'unrev')
            break

    # 巨量审核标签（notes/jl-audit-D.json，tools/audit_js.py 拉的素材中心审核结果）：前置拒审-极端相似、禁投、限投、各类违规都算硬伤；疑似AIGC 只是标注，不算
    AUD = {}
    for fn in sorted(glob.glob(os.path.join(os.path.dirname(HERE), 'notes', 'jl-audit-*.json'))):
        if os.path.basename(fn)[9:19] <= D[3]:
            AUD = {i: [t for t in dict.fromkeys(v.split(';')) if t and t not in AUD_SKIP] for i, v in json.load(open(fn)).get('items', {}).items()}
    AUD = {i: v for i, v in AUD.items() if v}
    # 实测项目数（Reina 11/12 定，11/18 改）：数它自己花到 ¥20 以上的项目，进了项目不等于测了，几分钱也不算
    PJ_SP = defaultdict(int)
    if pjd:
        for pj in PJ:
            for mid, c in pj[2]:
                if c >= CS_PJ_C:
                    PJ_SP[mid] += 1

    def kgrp(kind):
        k = kind or ''
        if k.startswith('AI'):
            return 'AI 原片' if '原片' in k else 'AI 二剪和改法'
        src_ = k.split(' · ')[0]
        if '全片重配' in k:
            return src_ + ' 全片重配'
        if '二剪' in k:
            return src_ + ' 二剪'
        return k
    PJx = PJ if pjd else []
    MPx = MP if pjd else {}
    is_ios = lambda pj: len(pj) > 3 and pj[3] == 'iOS'
    for m in cs_mats:
        u = m['up'][:10]
        ks_ = [(dt.date.fromisoformat(u) + dt.timedelta(days=k)).isoformat() for k in range(CSW)]
        m['w_show'] = round(sum(show_by[m['id']].get(k, 0) for k in ks_ if k <= D[3]))
        m['kg'] = kgrp(m['kind'])
        hard = []
        if m['id'] in FLAGS:
            hard.append(FLAGS[m['id']][0])
        # 画面重合（vsim）不算硬伤（Reina 11/12 问巨量有没有证据：重合 ≥60% 的 26 条巨量一条都没标「极端相似」，19 条照样拿到 5,000 以上展示），只在明细里提示
        for t_ in AUD.get(m['id'], []):
            hard.append('巨量审核：' + t_)
        if REV.get(m['id']) == 'fix':
            hard.append('审核要求修改还在投')
        m['hard'] = hard
        if REV.get(m['id']) == 'unrev':
            m['unrev'] = True
        if pjd:
            m['pj_sp'] = PJ_SP.get(m['id'], 0)
            m['got'] = m['pj_sp'] >= CS_PJ
            ps = [PJx[k] for k in MPx.get(m['id'], [])]
            ptot = lambda pj: sum(c for _, c in pj[2])
            run = [pj for pj in ps if ptot(pj) >= CS_RUN]
            head = [pj for pj in run if max((c for mid, c in pj[2] if mid != m['id'] and up_day(mid) < u), default=0) >= CS_HEAD * ptot(pj)]
            goodpj = [pj for pj in run if pj not in head]  # 不能叫 good：会盖掉前面好素材列表 good（11/18 出过错）
            m['pj_n'], m['pj_run'], m['pj_head'], m['pj_good'] = len(ps), len(run), len(head), len(goodpj)
            _osk = lambda pj: 'i' if len(pj) > 3 and pj[3] == 'iOS' else 'a'
            m['pjo'] = {p_: [sum(1 for pj in L_ if _osk(pj) == p_) for L_ in (ps, run, head, goodpj)] for p_ in ('i', 'a')}
            m['pj_goodhit'] = sum(1 for pj in goodpj if any(mid == m['id'] and c >= CS_PJ_C for mid, c in pj[2]))
        else:
            m['got'] = m['w_show'] >= CS_SHOW
        tst = ''
        if not m['got']:
            if not pjd:
                tst = '窗口里一分钱没花' if m.get('nospend') else '没拿到测试量'
            elif m['pj_good'] >= CS_GOOD:
                tst = '进了已跑量项目也没拿到量'  # 进了 ≥ 5 个没老头部的已跑量项目还没测够：素材本身抢不到
            elif m['pj_head']:
                tst = '已跑量项目被老头部占着'  # 没老头部的已跑量项目不到 5 个，而且有的已跑量项目被老头部占着
            else:
                tst = '没进已跑量项目'  # 没老头部的已跑量项目不到 5 个，也没碰到老头部：投放没放进花钱的项目
        m['tst'] = tst
    dec_ = [m for m in cs_mats if m['st'] != 'wait']
    fair = [m for m in dec_ if not m['hard'] and m['got']]
    fr = sum(m['st'] == 'pass' for m in fair) / len(fair) if fair else None
    # 方向（Reina 11/17 改）：按 use case 长期能不能起量判，不看冷启率、不看素材类型。
    # 过去 30 天（到 D）有消耗的素材 ≥ 10 条、没有一条累计花到 ¥5,000、消耗占大盘不到 1% 的 use case 算方向弱；起过量的 use case 不算弱。
    d30 = (Dd - dt.timedelta(days=29)).isoformat()
    uc_c, uc_m, tot30 = defaultdict(float), defaultdict(lambda: defaultdict(float)), 0.0
    for r in allrows:
        if d30 <= r['date'] <= D[3] and r['cost'] > 0:
            uc_c[r['uc']] += r['cost']
            uc_m[r['uc']][r['id']] += r['cost']
            tot30 += r['cost']
    cs_dir = []
    for k in sorted(set(uc_c) | {m['uc'] for m in dec_}):
        if k not in ucs or '旧编号' in ucs[k].get('short', ''):
            continue
        mats = uc_m.get(k, {})
        n30, mx = len(mats), max(mats.values()) if mats else 0
        sh = uc_c.get(k, 0) / tot30 if tot30 else 0
        ms = [m for m in dec_ if m['uc'] == k]
        cs_dir.append({'dim': 'uc', 'key': k, 'short': ucs[k].get('short', ''), 'n30': n30, 'max30': round(mx), 'share30': sh, 'cost30': round(uc_c.get(k, 0)),
                       'n': len(ms), 'pass': sum(m['st'] == 'pass' for m in ms), 'verdict': '弱' if n30 >= 10 and mx < 5000 and sh < 0.01 else ''})
    weak = {(d['dim'], d['key']) for d in cs_dir if d['verdict'] == '弱'}
    # 同原片上太多版本（Reina 11/18 晚：放进没过原因，排第二，在内容硬伤后面）：同一条原片前后 1 天内上了 CS_CROWD 条以上（含自己）
    CS_CROWD = 7
    _rd = defaultdict(list)
    for m in cs_mats:
        _rd[m['root']].append(dt.date.fromisoformat(m['up'][:10]))
    for m in cs_mats:
        u0 = dt.date.fromisoformat(m['up'][:10])
        m['crowd'] = sum(1 for x in _rd[m['root']] if abs((x - u0).days) <= 1)
    # 还在测的方向（Reina 11/18 晚，替代原「方向偏弱」）：上传那天这个 use case 不在排期验证过的两档（能放量 + 留存好、跑量少 + 留存好）里，
    # 也就是二八里那两三成的测试名额：探索新方向、难放量或留存差但还想继续测的、还没分档的。按 schedule_plan.json 的 GROUPS + MOVED 回推上传那天的档。排第三。
    _plan = json.load(open(os.path.join(os.path.dirname(HERE), 'tools', 'schedule_plan.json')))
    _tier = {uc: g[0] for g in _plan['GROUPS'] for uc in g[1]}
    _mv = _plan.get('MOVED', {})
    VALID = {'能放量 + 留存好', '跑量少 + 留存好'}

    def tier_at(uc, u):
        t = _tier.get(uc, '没分档')
        mv = _mv.get(uc)
        while mv and mv.get('d') and u < mv['d']:
            t = mv.get('from', t)
            mv = mv.get('previous')
        return t
    for m in cs_mats:
        m['tier'] = tier_at(m['uc'], m['up'][:10])
        m['tdir'] = m['tier'] not in VALID
    for b in batches:
        ms = [m for m in cs_mats if m['up'][:10] == b['up']]
        b['tdir_up'] = sum(1 for m in ms if m['tdir'])
        b['tdir_pass'] = sum(1 for m in ms if m['tdir'] and m['st'] == 'pass')
    # 冷启难的方向（Reina 11/19）：不分档（11/19 下午改：已知难起排第三，在还在测的方向前面，探索的测够了也算），这个 use case 在这条素材上传前的两周（上传日前 16 天到前 3 天，窗口都已走完）
    # 新素材 ≥ CS_HD_N 条，过冷启的条数不到按各自上传日整体冷启率算的期望的一半。只看上传前的，不受这批自己好坏影响。排第四，在还在测的方向后面。
    CS_HD_N, CS_HD_OE = 10, 0.5
    _dr = defaultdict(lambda: [0, 0])
    for x in dec_:
        _dr[x['up'][:10]][0] += x['st'] == 'pass'
        _dr[x['up'][:10]][1] += 1
    _hd_cache = {}

    def _hd(uc, u):
        if (uc, u) not in _hd_cache:
            u0 = dt.date.fromisoformat(u)
            lo, hi = (u0 - dt.timedelta(days=16)).isoformat(), (u0 - dt.timedelta(days=3)).isoformat()
            ps = [x for x in dec_ if x['uc'] == uc and lo <= x['up'][:10] <= hi]
            exp = sum(_dr[x['up'][:10]][0] / _dr[x['up'][:10]][1] for x in ps)
            o = sum(x['st'] == 'pass' for x in ps)
            _hd_cache[(uc, u)] = (len(ps), o, o / exp if exp else None)
        return _hd_cache[(uc, u)]
    for m in cs_mats:
        n_, o_, oe_ = _hd(m['uc'], m['up'][:10])
        m['hd_n'], m['hd_pass'], m['hd_oe'] = n_, o_, oe_
        m['hdir'] = n_ >= CS_HD_N and oe_ is not None and oe_ < CS_HD_OE  # 11/19 Reina：已知难起排在还在测的方向前面，探索、没分档的方向测够了也算
    newd_meta['cs_hd'] = [CS_HD_N, CS_HD_OE]
    # 新老项目基建（Reina 11/19 定）：每条素材要同时推新项目和老项目。新项目 = 建的当天和次日，项目建在上传日前一天或之后算新、更早算老。
    # 数据：notes/jjlog.json（tools/oplog_js.py 从巨量操作日志还原，窗口 = 上传日到 +2 天里放进去的项目，分 iOS、安卓）；只看放没放进去，不看花钱。
    # 门槛按端（11/19 回测，topic/2026-11-19-jijian-backtest/）：iOS 老项目 < 10 个或安卓老项目 < 30 个，或者某一端一个新项目都没进，算不够。
    # 新项目只要求进了（≥ 1 个）：11/09 起一端没进新项目的 12 条一条没过；进了以后个数多少和冷启没关系（安卓新项目分四档没规律）。
    # 只判 11/09 起上传的：之前的做法是只建新项目、几乎不进老项目，不适用这个门槛。星广、星图素材走专门项目，不看。
    # 11/09–11/16 的 380 条：不够的 194 条过冷启是期望的 0.59 倍，够的 1.50 倍（9.8% vs 21.5%，p≈0.002）。
    CS_JJ_IOS_OLD, CS_JJ_AND_OLD, CS_JJ_FROM = 10, 30, '2026-11-09'
    _jp = os.path.join(os.path.dirname(HERE), 'notes', 'jjlog.json')
    JJ = json.load(open(_jp)).get('mats', {}) if os.path.exists(_jp) else {}
    for m in cs_mats:
        m['jj_new'] = m['jj_old'] = None
        m['jj_bad'] = False
        if '星广' in (m['kind'] or '') or '星图' in (m['kind'] or ''):
            m['jj_na'] = '星广'
            continue
        if m['up'][:10] < CS_JJ_FROM:
            m['jj_na'] = '只建新项目的时期'
            continue
        c = JJ.get(m['id'])
        if not c:
            continue
        m['jj_i'] = c[:2]
        m['jj_a'] = c[2:4]
        m['jj_new'], m['jj_old'] = c[0] + c[2], c[1] + c[3]
        m['jj_bad'] = c[1] < CS_JJ_IOS_OLD or c[3] < CS_JJ_AND_OLD or c[0] == 0 or c[2] == 0  # 11/19 Reina 问新项目：每端至少进 1 个新项目（个数多少回测里不影响冷启）
    newd_meta['cs_jj'] = [CS_JJ_IOS_OLD, CS_JJ_AND_OLD, CS_JJ_FROM]
    CS_OCC = 0.10
    _snap = {}

    def _pocc(m, osk=None):
        u0 = dt.date.fromisoformat(m['up'][:10])
        k = (u0 - dt.timedelta(days=1)).isoformat()
        if k not in _snap:
            pp = os.path.join(os.path.dirname(HERE), 'notes', f'proj-{k}.json')
            _snap[k] = {x[0]: x for x in json.load(open(pp))['projects']} if os.path.exists(pp) else None
        PP = _snap[k]
        if PP is None:
            return None
        num = den = 0.0
        for kk in MPx.get(m['id'], []):
            x = PP.get(PJx[kk][0])
            if not x or (osk and (('i' if len(x) > 3 and x[3] == 'iOS' else 'a') != osk)):
                continue
            den += sum(c for _, c in x[2])
            num += sum(c for mid, c in x[2] if up_day(mid) and u0 - dt.timedelta(days=3) <= dt.date.fromisoformat(up_day(mid)) < u0)
        return num / den if den else 0.0

    for m in cs_mats:
        m['pocc'] = _pocc(m) if pjd else None
        for p_ in ('i', 'a'):
            m['pocc_' + p_] = _pocc(m, p_) if pjd else None

    # 没过的原因（11/19 Reina 定）：每条只归一列，按顺序先归前面的。
    # 新老项目基建不够（11/19 Reina：放第一，基建没做够其他原因都谈不上）→ 硬伤 → 同原片扎堆 → 冷启难的方向（已知）→ 还在测的方向（好坏未知）
    # → 没进已跑量项目（基建够了，但进的没老头部的已跑量项目不到 CS_GOOD 个、也没碰到老头部）→ 被一条老素材霸着 → 被前 3 天的新素材占着 → 没跑出来。
    # 不再用「实测项目」（花到 ¥20 的项目数）当门槛：那是结果，不能指导执行。测过了数据差、只给了试探量、单条没跑出来，都没法再归因，合成「没跑出来」。
    def _cz(m):
        if m['jj_bad']:
            return '基建'
        if m['hard']:
            return '硬伤'
        if m['crowd'] >= CS_CROWD:
            return '扎堆'
        if m['hdir']:
            return '难起'
        if m['tdir']:
            return '方向'
        if pjd and m.get('pj_good', 0) < CS_GOOD:
            return '头部' if m.get('pj_head') else '跑量'
        if m.get('pocc') is not None and m['pocc'] >= CS_OCC:
            return '占着'
        return '没跑'
    for m in cs_mats:
        m['cause'] = _cz(m) if m['st'] == 'fail' else ''
        m['cause_now'] = _cz(m) if m['st'] == 'wait' else ''
        m['cause2'] = m['cause2_now'] = ''

    # 分端的没过原因（Reina 11/19）：顺序同上；基建按这一端的老项目判（iOS < CS_JJ_IOS_OLD、安卓 < CS_JJ_AND_OLD），
    # 没进已跑量项目、被老素材霸着、被前 3 天新素材占着只看这一端的项目；内容和方向的原因两端共用。
    def _czp(m, p_):
        jj = m.get('jj_' + p_)
        if jj and (jj[1] < (CS_JJ_IOS_OLD if p_ == 'i' else CS_JJ_AND_OLD) or jj[0] == 0):
            return '基建'
        if m['hard']:
            return '硬伤'
        if m['crowd'] >= CS_CROWD:
            return '扎堆'
        if m['hdir']:
            return '难起'
        if m['tdir']:
            return '方向'
        if pjd and 'pjo' in m and m['pjo'][p_][3] < CS_GOOD:
            return '头部' if m['pjo'][p_][2] else '跑量'
        if m.get('pocc_' + p_) is not None and m['pocc_' + p_] >= CS_OCC:
            return '占着'
        return '没跑'
    for m in cs_mats:
        # 这条素材算不算这一端的上传（Reina 11/19 问分端表上传条数为什么一样）：几乎每条都同时推两端，所以基本一样；
        # 操作日志里窗口内一个这端项目都没进、这端也没花钱的不算；星广看这端花没花钱，一端都没花的两端都算；没有日志的（11/09 前）两端都算
        for p_ in ('i', 'a'):
            jj_ = m.get('jj_' + p_)
            if m.get('jj_na') == '星广':
                m['on_' + p_] = m.get('c3_' + p_, 0) > 0 or (m.get('c3_i', 0) == 0 and m.get('c3_a', 0) == 0)
            elif jj_ is not None:
                m['on_' + p_] = sum(jj_) > 0 or m.get('c3_' + p_, 0) > 0
            else:
                m['on_' + p_] = True
        for p_ in ('i', 'a'):
            st_ = m.get('st_' + p_)
            m['cause_' + p_] = _czp(m, p_) if st_ == 'fail' else ''
            m['cause_now_' + p_] = _czp(m, p_) if st_ == 'wait' else ''
    newd_meta['cs_occ'] = CS_OCC
    # 按 use case 看冷启率（Reina 11/19）：排得多、以为能放量的方向，新素材到底好不好起。
    # 冷启率：窗口已走完的新素材（cs_mats 里约两周的上传）；倍数 = 实际过的条数 ÷ 按各自上传日整体冷启率算的期望（扣掉每天预算环境的差别）。
    # 能不能放量：近 7 天这个 use case 的消耗、占大盘、和前 7 天比。单条带量：近 7 天花到 ¥1,000 的素材几条、花最多那条多少、占这个 use case 多少。
    dayr = defaultdict(lambda: [0, 0])
    for m in dec_:
        dayr[m['up'][:10]][0] += m['st'] == 'pass'
        dayr[m['up'][:10]][1] += 1
    d7a, d7b = (Dd - dt.timedelta(days=6)).isoformat(), (Dd - dt.timedelta(days=13)).isoformat()
    c7, c7p, m7, tot7, tot7p = defaultdict(float), defaultdict(float), defaultdict(lambda: defaultdict(float)), 0.0, 0.0
    for r in allrows:
        if r['cost'] <= 0:
            continue
        if d7a <= r['date'] <= D[3]:
            c7[r['uc']] += r['cost']
            m7[r['uc']][r['id']] += r['cost']
            tot7 += r['cost']
        elif d7b <= r['date'] < d7a:
            c7p[r['uc']] += r['cost']
            tot7p += r['cost']
    cs_uc = []
    for k in sorted(set(c7) | {m['uc'] for m in dec_}):
        if k not in ucs or '旧编号' in ucs[k].get('short', ''):
            continue
        ms = [m for m in dec_ if m['uc'] == k]
        exp = sum(dayr[m['up'][:10]][0] / dayr[m['up'][:10]][1] for m in ms)
        ps = sum(m['st'] == 'pass' for m in ms)
        mats = m7.get(k, {})
        top = max(mats.values()) if mats else 0
        if not ms and c7.get(k, 0) < 0.005 * tot7:
            continue
        cs_uc.append({'key': k, 'short': ucs[k].get('short', ''), 'l1': ucs[k].get('l1', ''), 'tier': _tier.get(k, '没分档'),
                      'n': len(ms), 'pass': ps, 'rate': ps / len(ms) if ms else None, 'oe': ps / exp if exp else None,
                      'n_crowd': sum(m['crowd'] >= CS_CROWD for m in ms), 'n_new': sum(1 for m in ms if m['up'][:10] >= d7a),
                      'c7': round(c7.get(k, 0)), 'share7': c7.get(k, 0) / tot7 if tot7 else 0, 'c7p': round(c7p.get(k, 0)), 'share7p': c7p.get(k, 0) / tot7p if tot7p else 0,
                      'run7': sum(1 for v in mats.values() if v >= 1000), 'top7': round(top), 'topsh': top / c7[k] if c7.get(k) else 0,
                      'nsp7': len(mats)})
    cs_uc.sort(key=lambda x: -x['c7'])
    # 排期用（Reina 11/20）：每个 use case 近 2 周上传的新素材冷启率 + 过冷启素材单条带量，排期页拿来算「已排 × 冷启率 × 单条带量 = 预期量」，复盘和实际比。
    # 窗口：看板日前 15 天到前 2 天上传的（3 天窗口已走完）；过 = 上传 3 天花到 ¥400；单条带量 = 过冷启素材上传后 7 天消耗的平均（只算满 7 天的）。
    lo2, hi2 = Dd - dt.timedelta(days=15), Dd - dt.timedelta(days=2)
    uc2w = defaultdict(lambda: [0, 0, 0.0, 0])
    for i in every:
        try:
            u = dt.date.fromisoformat(up_day(i))
        except (TypeError, ValueError):
            continue
        if not lo2 <= u <= hi2:
            continue
        r0 = rows_by_id[i][0] if rows_by_id.get(i) else None
        k = r0['uc'] if r0 else next((c for c in re.findall(r'(?<![A-Z])([A-Z]{2}\d{2})(?!\d)', nm_of(i)) if c in ucs), '库外')
        g = uc2w[k]; g[0] += 1
        if sum(cost_by[i].get((u + dt.timedelta(days=j)).isoformat(), 0) for j in range(3)) >= CS_COST:
            g[1] += 1
            if u + dt.timedelta(days=6) <= Dd:
                g[2] += sum(cost_by[i].get((u + dt.timedelta(days=j)).isoformat(), 0) for j in range(7)); g[3] += 1
    uc_cs2w = [{'window': [lo2.isoformat(), hi2.isoformat()], 'through': D[3], 'uc': {k: [a, b, round(c), d] for k, (a, b, c, d) in uc2w.items()}}]
    newd_meta['cs_fair_rate'] = fr
    newd_meta['cs_fair_n'] = len(fair)
    newd_meta['cs_show'] = CS_SHOW
    newd_meta['cs_pj'] = CS_PJ if pjd else None
    newd_meta['cs_pj_ok'] = CS_PJ_OK if pjd else None
    newd_meta['cs_pj_c'] = CS_PJ_C if pjd else None
    newd_meta['cs_run'] = CS_RUN if pjd else None
    newd_meta['cs_head'] = CS_HEAD if pjd else None
    newd_meta['cs_good'] = CS_GOOD if pjd else None
    # 每个上传日：新素材放进的项目里已跑量的占几成、已跑量的里被老头部占着的占几成、没头部的已跑量项目里拿到量（花到 ¥20）的占几成
    for b in batches:
        ms = [m for m in cs_mats if m['up'][:10] == b['up'] and 'pj_run' in m]
        sl, rn, hd, gd, gh = (sum(m[k] for m in ms) for k in ('pj_n', 'pj_run', 'pj_head', 'pj_good', 'pj_goodhit'))
        b['pl_run'] = rn / sl if sl else None
        b['pl_head'] = hd / rn if rn else None
        b['pl_hit'] = gh / gd if gd else None
    # 同原片扎堆（Reina 11/18 定）：同一条原片（root）在上传日前后 1 天内上了 CS_CROWD 条以上（含自己），算「上太多版本」。
    # 11/9–11/16 上传的：扎堆的 0/44 过冷启（头 2 天），其他 43/349；11/13 当天扎堆 0/22、不扎堆 21/79（p=0.006）。只做维度看相关性，不算进没过的原因。
    for b in batches:
        ms = [m for m in cs_mats if m['up'][:10] == b['up'] and m['crowd'] >= CS_CROWD]
        b['crowd'] = len(ms)
        b['crowd_pass'] = sum(1 for m in ms if m['st'] == 'pass')
        b['crowd_dec'] = sum(1 for m in ms if m['st'] != 'wait')
        b['crowd_roots'] = sorted({m['root'] for m in ms})[:6]
    newd_meta['cs_crowd'] = CS_CROWD
    # 被前几批新素材占着（Reina 11/18：要原因不要结果）：这批素材进的项目（按 D 的项目快照），在上传前一天的快照里
    # （notes/proj-<上传日前一天>.json，近 10 天花费），前 3 个上传日的素材已经占了这些项目多少花费。上传前就定了，不受这批自己好坏影响。
    # 11/14 那批：iOS 项目里 14%、安卓 9%（11/11–11/13 都在 4% 以下）；11/15 22%，11/16 13%（iOS 23%）。
    for b in batches:
        b['pocc'] = None
        if not pjd:
            continue
        u0 = dt.date.fromisoformat(b['up'])
        pp = os.path.join(os.path.dirname(HERE), 'notes', f"proj-{(u0 - dt.timedelta(days=1)).isoformat()}.json")
        if not os.path.exists(pp):
            continue
        PP = {x[0]: x for x in json.load(open(pp))['projects']}
        pids = {PJx[k][0] for m in cs_mats if m['up'][:10] == b['up'] for k in MPx.get(m['id'], [])}
        num, den = defaultdict(float), defaultdict(float)
        for pid in pids:
            x = PP.get(pid)
            if not x:
                continue
            os_ = x[3] if len(x) > 3 else ''
            t = sum(c for _, c in x[2])
            n = sum(c for mid, c in x[2] if up_day(mid) and u0 - dt.timedelta(days=3) <= dt.date.fromisoformat(up_day(mid)) < u0)
            for k in ('all', os_):
                num[k] += n
                den[k] += t
        if den['all']:
            b['pocc'] = num['all'] / den['all']
            b['pocc_os'] = {k: round(num[k] / den[k], 3) for k in ('iOS', '安卓') if den[k]}
            b['pocc_np'] = sum(1 for pid in pids if pid in PP)
    newd_meta['cs_aud'] = bool(AUD)
    newd_meta['acct'] = bool(acct)
    newd_meta['acct_err'] = (acct or {}).get('err', [])


    # 素材类型
    kind_id = {}
    for r in R + R3 + R7:
        kind_id.setdefault(r['id'], kind_of(r['src'], r['track'], names.get(r['id'], r['id']), r['id'], kl=False))
    kind_3 = group3(lambda r: kind_id[r['id']])
    by_k = defaultdict(list)
    for r in R:
        by_k[kind_id[r['id']]].append(r)
    def kind_row(k, rs, k3):
        c, a_, rt = win(rs)
        c27 = S(rs, D[3], 'cost')
        if not (c > 0 or c27 > 0):
            return None
        # 次留没回传的（知定堂星广）不进次留率、次留成本：这部分钱算不出次留，混进来会把整类的次留成本拉得很高
        rr = [r for r in rs if not r.get('noret')]
        cr_, ar_, rtr = win(rr) if len(rr) < len(rs) else (c, a_, rt)
        ok = ar_ >= th['act']
        rate = rtr / ar_ if ok else None
        cpr = (cr_ / rtr) if ok and rtr else None
        st = share_label(rate, cpr, c + c27)
        if rs and not rr:
            st = '次留没回传，激活不算'
        ids = {r['id'] for r in rs}
        row = {'kind': k, 'status': st, 'n27': len({r['id'] for r in rs if r['date'] == D[3] and r['cost'] > 0}),
               'cost27': c27, 'share27': c27 / t27, 'cost26': S(rs, D[2], 'cost'), 'act27': S(rs, D[3], 'act'),
               'cost_w': c, 'act_w': a_, 'rate': rate, 'cpr': cpr, 'n_good': sum(1 for m in good if m['id'] in ids),
               'noret27': S([r for r in rs if r.get('noret')], D[3], 'cost')}
        row.update(k3 or NO3)
        return row

    kt = []
    for k, rs in by_k.items():
        row = kind_row(k, rs, kind_3.get(k))
        if row:
            row['grp'] = kind_grp(k)
            kt.append(row)
    kt.sort(key=lambda x: -x['cost27'])
    # 三、按素材类型（Reina 11/27）：先按 5 大类（AI 素材、星广、星图、真人剪辑、真人二创）看，点开看分来源和前 30 条素材
    grp_3 = group3(lambda r: kind_grp(kind_id[r['id']]))
    by_g = defaultdict(list)
    for r in R:
        by_g[kind_grp(kind_id[r['id']])].append(r)
    kgt = []
    for g, rs in by_g.items():
        row = kind_row(g, rs, grp_3.get(g))
        if row:
            row['subs'] = sum(1 for x in kt if x['grp'] == g)
            kgt.append(row)
    kgt.sort(key=lambda x: (KIND_GRPS.index(x['kind']) if x['kind'] in KIND_GRPS else 99))
    KM_N = 30
    km = defaultdict(list)
    for uc, ms in ucm.items():
        for x in ms:
            km[kind_grp(kind_id.get(x['id'], x['kind']))].append({**x, 'uc': uc, 'short': ucs.get(uc, {}).get('short', '')})
    kind_mats = []
    for k, ms in km.items():
        ms.sort(key=lambda x: -x['cost27'])
        tot = sum(x['cost27'] for x in ms) or 1
        for j, x in enumerate(ms[:KM_N]):
            kind_mats.append({'kd': k, 'rank': j + 1, 'share': x['cost27'] / tot, **x})
        if len(ms) > KM_N:
            rest = ms[KM_N:]
            kind_mats.append({'kd': k, 'rest_n': len(rest), 'rest_cost': sum(x['cost27'] for x in rest), 'share': sum(x['cost27'] for x in rest) / tot})
    if not any(k['kind'] == ZJH_NAME for k in kt):
        # 唯西自建号一直列出来（Reina 11/9），没花钱时写「还没消耗」
        kt.append({'kind': ZJH_NAME, 'status': '还没消耗', 'n27': 0, 'cost27': 0.0, 'share27': 0.0, 'cost26': 0.0, 'act27': 0,
                   'cost_w': 0.0, 'act_w': 0, 'rate': None, 'cpr': None, 'n_good': 0, 'grp': kind_grp(ZJH_NAME), **NO3})

    # 星图达人专区（Reina 11/30）：每条星图视频一行，按发布日期排；悦普、唯西、星图合计和全盘对比；执行表里已发布、巨量还没对上或还没花钱的单列
    import time
    xt_ids = {i for i in XT} | {r['id'] for r in R if kind_grp(kind_id.get(r['id'])) == '星图'}
    xt_3 = group3(lambda r: r['id'] if r['id'] in xt_ids else '')
    by_id = defaultdict(list)
    for r in allrows:
        if r['id'] in xt_ids and r['date'] <= D[3]:
            by_id[r['id']].append(r)
    xt_mats, xt_wait = [], []
    for i in sorted(xt_ids):
        v = XT.get(i) or [kind_id.get(i, ''), '', '']
        awm = v[2] if len(v) > 2 else ''
        pub = (dt.datetime.fromtimestamp((int(awm) >> 32) + 8 * 3600, dt.timezone.utc).date().isoformat() if str(awm).isdigit() else (up_day(i) or ''))
        rs = by_id.get(i, [])
        tot_cost = sum(r['cost'] for r in rs)
        post = f'https://www.douyin.com/video/{awm}' if str(awm).isdigit() else ''
        lk = links.get(i, {})
        jl = lk['jl'] if lk.get('jl') and int(lk.get('jl_exp', 0)) > time.time() + 3600 else ''
        base = {'id': i, 'agency': v[0].replace('星图', ''), 'kind': v[0], 'kol': v[1], 'aweme': awm, 'pub': pub,
                'name': names.get(i, ''), 'video': jl or pick_video(lk) or post, 'post': post}
        if tot_cost <= 0:
            xt_wait.append({**base, 'why': '对上了，还没花钱'})
            continue
        rw_ = [r for r in R if r['id'] == i]
        c, a_, rt = win(rw_)
        ok = a_ >= th['act']
        rate, cpr = (rt / a_ if ok else None), (c / rt if ok and rt else None)
        # 累计：D-1 及以前激活的人（D 的次留还没出），消耗也只算到 D-1
        ca = sum(r['cost'] for r in rs if r['date'] < D[3]); aa = sum(r['act'] for r in rs if r['date'] < D[3]); ra = sum(r['ret'] for r in rs)
        oka = aa >= th['act']
        xt_mats.append({**base, 'first': first.get(i, ''), 'cost_wk': sum(r['cost'] for r in rs if r['date'] >= th['week']), 'cost27': S(rw_, D[3], 'cost'), 'cost26': S(rw_, D[2], 'cost'),
                        'act27': S(rw_, D[3], 'act'), 'cost_w': c, 'act_w': a_, 'rate': rate, 'cpr': cpr,
                        'cost_all': tot_cost, 'act_all': aa, 'rate_all': ra / aa if oka else None, 'cpr_all': ca / ra if oka and ra else None,
                        'days': len({r['date'] for r in rs if r['cost'] > 0}), 'status': label(rate, cpr, c) if (c or S(rw_, D[3], 'cost')) else '昨天和前三天没花钱',
                        **{k: v_ for k, v_ in (xt_3.get(i) or NO3).items() if k in ('rate3', 'cpr3', 'l7_rate', 'l7_cpr')}})
    xt_mats.sort(key=lambda m: (m['pub'], m['cost27']), reverse=True)
    # 执行表里有、巨量还没对上的（第三节之六读执行表时把 rows.json 存到 notes/xt-rows-D.json）
    xt_rows_ok = False
    try:
        xr = json.load(open(os.path.join(os.path.dirname(HERE), 'notes', f'xt-rows-{D[3]}.json')))
        xt_rows_ok = True
        have_aw = {str(v[2]) for v in XT.values() if len(v) > 2}
        for row in xr:
            awm = str(row.get('aweme_id') or '')
            if awm.isdigit() and awm not in have_aw:
                xt_wait.append({'id': '', 'agency': row.get('agency', ''), 'kind': (row.get('agency', '') + '星图'), 'kol': row.get('name', ''), 'aweme': awm,
                                'pub': dt.datetime.fromtimestamp((int(awm) >> 32) + 8 * 3600, dt.timezone.utc).date().isoformat(), 'name': '',
                                'video': '', 'post': f'https://www.douyin.com/video/{awm}', 'why': '巨量还没对上（多半还没授权或没投）'})
    except Exception:  # noqa: BLE001
        pass
    xt_wait.sort(key=lambda m: m['pub'], reverse=True)
    xt_sum = []
    # 本周消耗（Reina 11/30「按周看」）：本周一到 D
    wk_cost = defaultdict(float)
    for r in allrows:
        if th['week'] <= r['date'] <= D[3]:
            k = kind_of(r['src'], r['track'], names.get(r['id'], r['id']), r['id'], kl=False) if r['id'] in xt_ids else ''
            wk_cost['全盘'] += r['cost']
            if k:
                wk_cost[k] += r['cost']; wk_cost['星图合计'] += r['cost']
    for k in ('悦普星图', '唯西星图'):
        row = next((x for x in kt if x['kind'] == k), None)
        if row:
            ms = [m for m in xt_mats if m['kind'] == k]
            xt_sum.append({**row, 'n_all': len(ms) + sum(1 for m in xt_wait if m['kind'] == k), 'cost_wk': wk_cost[k], 'cost_all': sum(m['cost_all'] for m in ms)})
    g = next((x for x in kgt if x['kind'] == '星图'), None)
    if g:
        xt_sum.append({**g, 'kind': '星图合计', 'n_all': len(xt_mats) + len(xt_wait), 'cost_wk': wk_cost['星图合计'], 'cost_all': sum(m['cost_all'] for m in xt_mats)})
    xt_sum.append({'kind': '全盘', 'n27': o['n27'], 'cost27': o['cost27'], 'share27': 1.0, 'cost26': o['cost26'], 'act27': o['act27'],
                   'cost_w': cw, 'act_w': aw, 'rate': o['rate_w'], 'cpr': o['cpr_w'], 'rate3': o['rate3_w'], 'cpr3': o['cpr3_w'],
                   'l7_rate': o['l7_rate_w'], 'l7_cpr': o['l7_cpr_w'], 'status': '', 'n_all': None, 'cost_wk': wk_cost['全盘'], 'cost_all': None})
    xt_meta = {'rows_ok': xt_rows_ok, 'n_mats': len(xt_mats), 'n_wait': len(xt_wait), 'n27': sum(1 for m in xt_mats if m['cost27'] > 0)}

    # 单日批次（按首次消耗日期）
    tot = {d: S(R, d, 'cost') for d in D}
    coh = []
    for bd in sorted({first[r['id']] for r in R if r['id'] in first}, reverse=True):
        rs = [r for r in R if first.get(r['id'], '') == bd]
        if sum(S(rs, d, 'cost') for d in D) <= 0.5:
            continue
        a26, r27 = S(rs, D[2], 'act'), S(rs, D[3], 'ret')
        ok = a26 >= th['act']
        row = {'batch': lab(dt.date.fromisoformat(bd)), 'first': bd, 'n27': len({r['id'] for r in rs if r['date'] == D[3] and r['cost'] > 0}),
               'cost27': S(rs, D[3], 'cost'), 'act27': S(rs, D[3], 'act'), 'rate': r27 / a26 if ok else None, 'cpr': (S(rs, D[2], 'cost') / r27) if ok and r27 else None}
        for d, k in zip(D, ['share24', 'share25', 'share26', 'share27']):
            row[k] = None if bd > d else (S(rs, d, 'cost') / tot[d] if tot[d] else None)
        coh.append(row)
    gb = lambda d: next((x for x in coh if x['first'] == d), {})
    nz = lambda v: v or 0
    wk = [x for x in coh if x['first'] >= th['week']]
    shift = {'week27': sum(nz(x['share27']) for x in wk), 'week26': sum(nz(x['share26']) for x in wk) if D[2] >= th['week'] else None,
             'rate_new': gb(D[2]).get('rate'), 'new_share26': gb(D[2]).get('share26'), 'new_share27': gb(D[2]).get('share27')}

    plan = build_plan(allrows, ucs, Dd, kt, th)
    for x in plan['uc']:
        x.update({k: v for k, v in uc_3.get(x['uc'], NO3).items() if k in ('act3', 'rate3', 'cpr3', 'act7', 'l7_rate', 'l7_cpr')})

    # 文字结论（按数据自动写，只陈述事实）
    P0 = lambda v: '—' if v is None else f'{v * 100:.0f}%'
    Y = lambda v: '—' if v is None else f'¥{v:,.0f}'
    b = lambda s: f'<b>{s}</b>'
    take = [f"能放量 + 次留好的 use case 有 {b(sum(u['status'] == '能放量 + 次留好' for u in uct))} 个，"
            f"素材 {b(gs['n_scale'])} 条，另有 {b(gs['n_pot'])} 条次留好但量还小。"]
    if gs['n_drop']:
        take.append(f"这些好素材里 {b(gs['n_drop'])} 条昨天花不到 {b(Y(th['drop']))}，没接上量。")
    if wk:
        s = f"本周（{lab(dt.date.fromisoformat(th['week']))} 起）首次消耗的素材昨天占消耗的 {b(P0(shift['week27']))}"
        if shift['week26'] is not None:
            s += f"（{lab(days[2])} 是 {b(P0(shift['week26']))}）"
        bd3 = gb(D[3])
        if bd3 and nz(bd3.get('share27')) > shift['week27'] / 2:
            s += f"，主要是 {lab(days[3])} 首次消耗的"
        take.append(s + '。')
    nb = gb(D[2])
    if nb.get('rate') is not None:
        rated = [x for x in coh if x['rate'] is not None]
        best = max(rated, key=lambda x: x['rate'])['first'] == D[2] if rated else False
        s = f"{lab(days[2])} 首次消耗那批次留率 {b(P0(nb['rate']))}"
        s += '，是最好的一批' if best else ''
        s += f"，消耗占比从 {b(P0(nb.get('share26')))} 到 {b(P0(nb.get('share27')))}。"
        take.append(s)
    fell = o['cost27'] < o['cost26']
    moved = sorted([x for x in bl if (x['cost26'] - x['cost27'] if fell else x['cost27'] - x['cost26']) > 0],
                   key=lambda x: -abs(x['cost26'] - x['cost27']))[:3]
    l1_note = (f"比 {lab(days[2])} {'掉' if fell else '涨'}得最多的是" + '、'.join(L1_SHORT.get(x['l1'], x['l1']) for x in moved) + '。') if moved else ''

    meta = {'date': D[3], 'D': lab(days[3]), 'D1': lab(days[2]), 'D2': lab(days[1]), 'D3': lab(days[0]),
            'W': f'{lab(days[0])}–{days[2].day}' if days[0].month == days[2].month else f'{lab(days[0])}–{lab(days[2])}',
            'T': lab(Dd + dt.timedelta(days=1)), 'weekday': '周' + WEEK[Dd.weekday()], 'week': lab(dt.date.fromisoformat(th['week'])),
            'W3': f'{lab(days3[0])}–{days3[2].day}' if days3[0].month == days3[2].month else f'{lab(days3[0])}–{lab(days3[2])}',
            'W7': f'{lab(days7[0])}–{days7[2].day}' if days7[0].month == days7[2].month else f'{lab(days7[0])}–{lab(days7[2])}',
            'new3': W3[0] >= RET_NEW, 'has7': len(have7) == 3,
            'take': ''.join(take), 'l1_note': l1_note, 'built': dt.date.today().isoformat()}
    # 次留一般的只留消耗排行要列的（Reina 11/11：门槛降到 ¥300 后 ¥300–500 的次留一般被漏掉了）
    out = {'plat': plat_split(allrows, Dd), 'meta': [meta], 'th': [th], 'overview': [o], 'by_l1': bl, 'mat': [m for m in mat if not any(k in m['group'] for k in ('次留一般',)) or m['cost27'] >= min(th['top'], th['rank'])], 'goodstats': [gs], 'kl': kl,
           'uc_tbl': uct, 'rate7_all': [{'s': rate7_all}], 'uc_mats': uc_mats, 'kind_tbl': kt, 'kind_grp': kgt, 'kind_mats': kind_mats, 'ucstats': [{'n_uc': sum(u['status'] == '能放量 + 次留好' for u in uct)}], 'cohort': coh, 'shift': [shift], 'newd': newd, 'newd_meta': [newd_meta], 'rank_meta': [rank_meta], 'ramp_batches': batches, 'ramp_mats': recent, 'cs_mats': cs_mats, 'cs_dir': cs_dir, 'cs_uc': cs_uc, 'uc_cs2w': uc_cs2w,
           'plan_uc': plan['uc'], 'plan_meta': [plan['meta']], 'plan_method': plan['method'], 'patterns': [patterns]}
    # 星广素材（星广任务里的视频，含唯西自建号）页面上加「星广」标记（Reina 11/14）
    try:
        star = json.load(open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'notes', 'star.json')))
    except Exception:
        star = {}
    star_ids = set(star) | {r['id'] for r in R if r.get('src') == '星广'}
    names_by_id = {}
    for r in R:
        if r['id'] in star_ids and r['name']:
            names_by_id[r['id']] = r['name']
    out['star'] = [{'id': i, 'name': names_by_id.get(i) or (star.get(i) or [''])[0], 'nick': (star.get(i) or ['', ''])[1]} for i in sorted(star_ids)]
    # 制作方标记（Reina 11/14）：唯西 A 组、唯西 B 组、唯西星广、唯西自建号、知定堂星广、客供，规则见 tools/maker.py
    from maker import maker as _maker
    try:
        zjh_acc = set(json.load(open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'notes', 'zjh_accounts.json')))['accounts'])
    except Exception:
        zjh_acc = set()
    mk = {}
    for r in R:
        st = star.get(r['id'])
        m = _maker(r['name'], r.get('src', ''), st, bool(st and len(st) > 1 and st[1] in zjh_acc))
        if not m and r.get('src') == '星广':
            m = '星广'
        if m:
            mk[r['id']] = (r['name'] or (st or [''])[0], m)
    out['maker'] = [{'id': i, 'name': n, 'm': m} for i, (n, m) in sorted(mk.items())]
    if rtd_note:
        import rt_backfill
        rt_backfill.apply(out, rtd_note, th['act'])
    # 还没定 UC 的素材（Reina 11/15：一条都不能留，要看字幕或标题定好写进 notes/uc_fix.json 再跑）
    um = defaultdict(lambda: [0.0, ''])
    for r in R:
        if (r['uc'] not in ucs or not ucs[r['uc']].get('l1')) and (r['cost'] > 0 or r['act'] > 0):
            um[r['id']][0] += r['cost']; um[r['id']][1] = r['name'] or names.get(r['id'], '')
    unmapped = [[k, round(v[0]), v[1][:60]] for k, v in sorted(um.items(), key=lambda x: -x[1][0])]
    out['unmapped'] = unmapped
    # 像星图达人视频、还没归到代理的素材（Reina 11/27：张元一的 vlog 被算成 AI 短剧，「以后不要有这种问题」）：
    # 近 3 天花过钱、现在算成 AI 短剧或「星广」（不在知定堂、唯西星广任务里）、名字是抖音文案（带 #）又不带我们的 UC 编号。
    # 不为空就按 claude/flows/dashboard-daily.md 三之六读代理执行表、跑 tools/xt_match.py，对上再重跑；对不上的写进最后回复。
    xt_suspect = []
    for m in mat:
        nm = m.get('name') or ''
        k = m.get('kind') or ''
        if (k.startswith('AI 短剧') or k == '星广') and '#' in nm and not re.search(r'[A-Z]{2}\d{2}', nm) \
                and (m.get('cost_w') or m.get('cost27') or 0) > 0:
            xt_suspect.append([m['id'], round(m.get('cost27') or 0), k, nm[:40]])
    xt_suspect.sort(key=lambda x: -x[1])
    out['xt_suspect'] = xt_suspect
    out['xt_mats'], out['xt_wait'], out['xt_sum'], out['xt_meta'] = xt_mats, xt_wait, xt_sum, [xt_meta]
    json.dump(out, open(a.out, 'w'), ensure_ascii=False, separators=(',', ':'))
    print(json.dumps({'xt_suspect_n': len(xt_suspect), 'unmapped_n': len(unmapped),'unmapped_cost': round(sum(x[1] for x in unmapped)), 'D': D[3], 'rows': len(R), 'cost_D': round(o['cost27']), 'rate_w': o['rate_w'] and round(o['rate_w'], 4),
                      'cpr_w': o['cpr_w'] and round(o['cpr_w'], 1), 'rate3_w': o['rate3_w'] and round(o['rate3_w'], 4),
                      'cpr3_w': o['cpr3_w'] and round(o['cpr3_w'], 1), 'good_uc': out['ucstats'][0]['n_uc'], 'scale': gs['n_scale'],
                      'pot': gs['n_pot'], 'scripts': len(SCRIPTS), 'pattern_n': patterns['n'], 'unknown_uc': unknown, 'no_video': sum(1 for m in mat if not m['video']), 'kl': len(kl), 'new_D': len(newd), 'new_D_spent': sum(1 for m in newd if m['first']), 'uploads_file': bool(upl),
                      'uc_lib_check': '',
                      'uc_banned': [k for k, v in ucs.items() if any(w in v.get('short', '') for w in ucs.get('_meta', {}).get('banned', []))]}, ensure_ascii=False))


if __name__ == '__main__':
    main()
