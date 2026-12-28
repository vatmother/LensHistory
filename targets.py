"""性能の指標の一覧と、目標仕様との照合。指標は link.metrics が作る {ズーム番号: 値の辞書} から取り出す。"""
BASIC = [('efl', '焦点距離', 6), ('fno', '近軸Fナンバー', 5), ('angle', '画角 2ω (°)', 5), ('height', '最大像高', 5), ('total', '全長', 6),
         ('bf', 'バックフォーカス', 6), ('dist', '歪曲収差 最大 (%)', 4), ('fan', '横収差 最大 (µm)', 4)]
MTF = [('mean', '平均'), ('low', '最小'), ('axis', '軸上')]


def catalog(freqs):
    """[(キー, 表示名, 桁数)]"""
    return BASIC + [('mtf:%g:%s' % (f, k), 'MTF %g本/mm %s' % (f, n), 3) for f in freqs for k, n in MTF]


def label(key):
    if key.startswith('mtf:'):
        _, f, k = key.split(':')
        return 'MTF %s本/mm %s' % (f, dict(MTF)[k])
    return next(n for k, n, _ in BASIC if k == key)


def value(m, key, freqs):
    """1つのズームポジションの値。計算していなければ None。"""
    if not key.startswith('mtf:'):
        return m.get(key)
    _, f, k = key.split(':')
    names = ['%g' % x for x in freqs]
    return m['mtf'][names.index(f)][k] if m.get('mtf') and f in names else None


def inside(v, t):
    """目標の範囲に入っているか。表示の桁より細かい差（1e-6）は許す。"""
    e = 1e-6 * max(1.0, abs(v))
    return (t['min'] is None or v >= t['min'] - e) and (t['max'] is None or v <= t['max'] + e)


def limit_text(t):
    a, b = ('' if t[k] is None else '%g' % t[k] for k in ('min', 'max'))
    return '%s〜%s' % (a, b) if a and b else a + '以上' if a else b + '以下'


def name(t):
    return label(t['key']) + ('（ズーム%d）' % t['zoom'] if t['zoom'] else '')


def check(perf, t, freqs):
    """1つの目標を調べる。戻り値: (達成しているか。未計算なら None, [(ズーム番号, 値, 達成)])"""
    n = perf.get(1, {}).get('configs', 0) if perf else 0
    zooms = [t['zoom']] if t['zoom'] else range(1, n + 1)
    if not n or t['zoom'] > n:
        return None, []
    rows = [(z, value(perf.get(z, {}), t['key'], freqs)) for z in zooms]
    rows = [(z, v, None if v is None else inside(v, t)) for z, v in rows]
    ok = [r[2] for r in rows]
    return False if False in ok else None if None in ok else True, rows


def judge(perf, targets, freqs):
    """すべての目標: (達成数, 未達数, 未計算の数, [(目標, 結果, 内訳)])"""
    rows = [(t,) + check(perf, t, freqs) for t in targets]
    r = [q[1] for q in rows]
    return r.count(True), r.count(False), r.count(None), rows
