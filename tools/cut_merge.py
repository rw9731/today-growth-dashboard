"""把 tools/cut_read.js 读到的两组「原片精剪排期」tab 合进 notes/cut-items.json（Reina 11/23「放一起」）。
用法：python3 tools/cut_merge.py --dir /tmp/cut --date T
读到哪组就整组换掉（tab 里是全量行），没读到的组保留上次的行，并在输出里写 MISSING。"""
import argparse
import glob
import json
import os
from datetime import date, timedelta

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PATH = os.path.join(ROOT, 'notes', 'cut-items.json')
TABS = {'A': '0QkwzO', 'B': 'mICbZe'}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--dir', required=True)
    ap.add_argument('--date', required=True)
    a = ap.parse_args()
    T = date.fromisoformat(a.date)
    W = T - timedelta(days=T.weekday())
    try:
        cur = json.load(open(PATH, encoding='utf-8'))
    except FileNotFoundError:
        cur = {'rows': []}
    got = {}
    for f in glob.glob(os.path.join(a.dir, '*.json')):
        d = json.load(open(f, encoding='utf-8'))
        g = d.get('g') or next((k for k, v in TABS.items() if v == d.get('tab')), '')
        if g in TABS and isinstance(d.get('rows'), list):
            got[g] = [dict(r, g=g) for r in d['rows'] if r.get('id')]
    rows = [r for r in cur.get('rows', []) if r.get('g') not in got]
    for g in sorted(got):
        rows += got[g]
    rows.sort(key=lambda r: (r['g'], r.get('row', 0)))
    out = {'week': W.isoformat(), 'read': T.isoformat(), 'tabs': TABS, 'rows': rows}
    json.dump(out, open(PATH, 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
    wk = [r for r in rows if W.isoformat() <= r.get('d', '') <= (W + timedelta(days=6)).isoformat() and int(r.get('n') or 0) > 0]
    by = {g: sum(int(r['n']) for r in wk if r['g'] == g) for g in TABS}
    print(f"精剪：读到 {'、'.join(sorted(got)) or '无'} 组，共 {len(rows)} 行；本周 {W.isoformat()} 起 A {by['A']} 条、B {by['B']} 条")
    miss = [g for g in TABS if g not in got]
    if miss:
        print('MISSING ' + '、'.join(miss) + ' 组精剪 tab 没读到，沿用上次的行')


if __name__ == '__main__':
    main()
