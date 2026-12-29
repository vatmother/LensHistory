"""レンズデータの読み取りと比較。

.seq / .zmx の中身と、OpticStudioの計算結果 (.zos 用) を同じ形の辞書にそろえ、差分と類似度を求める。
  surfaces: [{cv, t: [ズームごとの間隔], glass, nd, conic, coef: {名前: 値}, semi, fixed, stop, type, comment, dec}]
"""
import math
import re

import numpy as np

PARSER = 2                  # 読み取り方を変えたら増やす（以前読めなかったファイルを読み直す）
EXTENSIONS = ('.zos', '.zmx', '.seq')
INF = 1e10
LINE_D = 0.5875618
FIELD_NAMES = {'Angle': '角度', 'ObjectHeight': '物体高', 'ParaxialImageHeight': '近軸像高', 'RealImageHeight': '実像高'}
APERTURES = {'EntrancePupilDiameter': '入射瞳径', 'ParaxialWorkingFNum': 'Fナンバー', 'ObjectSpaceNA': '物体側NA', 'ImageSpaceFNum': 'Fナンバー',
             'FloatByStopSize': '絞り径', 'pfno': '近軸Fナンバー'}


class LensError(Exception):
    pass


def decode(data):
    if data[:2] in (b'\xff\xfe', b'\xfe\xff'):
        return data.decode('utf-16', 'replace')
    try:
        return data.decode('utf-8-sig')
    except UnicodeDecodeError:
        return data.decode('cp932', 'replace')


def is_text(ext):
    return ext in ('.zmx', '.seq')


def parse(data, ext):
    """ファイルの中身を辞書にする。.zos は中身が非公開の形式なので None（計算結果から from_result で作る）。"""
    try:
        if ext in ('.seq', '.zmx'):
            return dict((_seq if ext == '.seq' else _zmx)(decode(data)), source=ext)
    except LensError:
        raise
    except Exception as e:          # 想定外の書式でも、版の記録は続けられるようにする
        raise LensError('解釈できない書式です（%s: %s）' % (type(e).__name__, e))
    return None


def surface(**kw):
    s = dict(cv=0.0, t=[0.0], glass='', nd=None, conic=0.0, coef={}, semi=None, fixed=False, stop=False, type='', comment='', dec=None)
    s.update(kw)
    return s


# ---------------------------------------------------------------- CODE V (.seq)
def _seq(text):
    """計算用のLensViewerは未対応の命令があると読み込みを中止するが、履歴では読める分だけ読み、残りを unread に控える。"""
    import seq_reader               # LensViewerのもの

    class Reader(seq_reader._Reader):
        unread = []

        def run(self, text):
            self.unread = []
            for _, tok in seq_reader._statements(text):
                self.warnings = []
                try:
                    self.statement(tok)
                    lost = bool(self.warnings)          # 警告だけで読み飛ばした命令も控える
                    if ' '.join(tok).upper() == 'IC YES' or tok[0].upper() == 'CUF' and not any(re.search('[1-9]', t) for t in tok[1:]):
                        lost = False                    # CODE Vが非球面に必ず書き出す、形状に影響しない指定
                except (seq_reader.SeqError, IndexError, ValueError, TypeError, KeyError, AttributeError):
                    lost = tok[0].upper() not in seq_reader.IGNORED
                if lost:
                    where = '' if self.in_prv or re.match(r'S(\d+|O|I)?$', tok[0].upper()) else 'S%s ' % self.cur
                    self.unread.append((where + ' '.join(tok))[:100])

        def finish(self):
            if self.surf.get('image') and self.stop is None:
                self.stop = 1
                self.unread.append('絞り (STO) の指定なし')
            if self.aperture is None:
                self.aperture = ('EPD', 0.0)
                self.unread.append('明るさ (EPD / FNO / NA) の指定なし')
            for i, s in self.surf.items():
                if i != 'image' and any(s['zern'].values()) and not s['nrad']:
                    s['nrad'] = 1.0
                    self.unread.append('S%d Zernike面の規格化半径なし' % i)
            return super().finish()
    r = Reader()
    try:
        r.run(text)
        d = r.finish()
    except seq_reader.SeqError as e:
        raise LensError(str(e))
    nd = {}
    for name, (w, n) in d['private'].items():
        nd[name] = seq_reader.index_at(seq_reader.fit_index(w, n)[0], LINE_D)
    out = []
    for i, s in enumerate(d['surfaces']):
        coef = {'A' + k: v for k, v in s['coef'].items()}
        coef.update({'Z' + k: v for k, v in s['zern'].items()})
        if s['zern']:
            coef['規格化半径'] = s['nrad']
        dec = s['dec'] if any(any(v) for v in s['dec']) else None
        out.append(surface(cv=s['cv'], t=s['thickness'], glass='MIRROR' if s['mirror'] else d['origins'].get(str(i)) or s['glass'],
                           nd=nd.get(s['glass']), conic=s['conic'], coef=coef, semi=s['semi'], fixed=s['semi'] is not None, stop=s['stop'],
                           type='非球面' if s['coef'] else 'Zernike面' if s['zern'] else '', comment=s['comment'], dec=dec))
    out[-1]['t'] = [0.0]            # 像面のデフォーカスは、直前の間隔に含めてある
    return dict(title=d['title'], unit=d['unit'], configs=d['configs'], labels=d['labels'], aperture=[d['aperture_type'], d['aperture']],
                field_type=d['field_type'], fields=[[f['x'], f['y']] for f in d['fields']], waves=d['waves'], weights=d['weights'],
                primary=d['primary'], vignetting=[[f[k] for k in ('vdx', 'vdy', 'vcx', 'vcy')] for f in d['fields']], zoom={}, surfaces=out, unread=r.unread)


# ---------------------------------------------------------------- Zemax (.zmx)
ZMX_TYPES = {'STANDARD': '', 'EVENASPH': '非球面', 'XASPHERE': '非球面', 'ODDASPHE': '奇数次非球面', 'COORDBRK': '座標ブレーク', 'FZERNSAG': 'Zernike面',
             'PARAXIAL': '近軸レンズ', 'TOROIDAL': 'トロイダル面', 'DGRATING': '回折格子'}
ZMX_FIELDS = ['Angle', 'ObjectHeight', 'ParaxialImageHeight', 'RealImageHeight']


def _f(t):
    v = float(t)                    # 'INFINITY' も読める
    return math.copysign(INF, v) if abs(v) > INF else v


def _zmx(text):
    lines = text.splitlines()
    S, zoom, one = [], {}, {}
    waves, cur, nz = {}, None, 1
    for line in lines:
        w = line.split()
        if not w:
            continue
        k, a = w[0], w[1:]
        if k == 'SURF':
            cur = surface()
            S.append(cur)
        elif line[0] == ' ' and cur is not None:
            if k == 'TYPE':
                cur['type'] = ZMX_TYPES.get(a[0], a[0])
                cur['raw'] = a[0]
            elif k == 'CURV':
                cur['cv'] = float(a[0])
            elif k == 'DISZ':
                cur['t'] = [_f(a[0])]
            elif k == 'CONI':
                cur['conic'] = float(a[0])
            elif k == 'GLAS':
                if a[0] == '___BLANK' or len(a) > 1 and a[1] == '1':
                    cur['glass'], cur['nd'] = 'モデル(%.5g, %.4g)' % (float(a[3]), float(a[4])), float(a[3])
                else:
                    cur['glass'] = a[0]
            elif k == 'DIAM':
                cur['semi'], cur['fixed'] = _f(a[0]), len(a) > 1 and a[1] == '1'
            elif k == 'STOP':
                cur['stop'] = True
            elif k == 'COMM':
                cur['comment'] = line.strip()[4:].strip()
            elif k in ('PARM', 'XDAT') and float(a[1]):
                cur['coef'][(k, int(a[0]))] = float(a[1])
        elif k == 'MNUM':
            nz, cur = max(1, int(a[0])), None
        elif k == 'WAVM':
            waves[int(a[0])] = (float(a[1]), float(a[2]))
        elif re.match(r'[A-Z]{4}$', k) and len(a) >= 3 and cur is None and S:       # マルチコンフィグレーションの1項目
            try:
                zoom.setdefault((k, int(a[0])), {})[int(a[1])] = _f(a[2])
            except ValueError:
                zoom.setdefault((k, int(a[0])), {})[int(a[1])] = a[2]       # 硝材名など
        elif not S:
            one.setdefault(k, a)
            if k == 'NAME':
                one[k] = [line[4:].strip()]
    if len(S) < 2:
        raise LensError('面データ (SURF) が見つかりません。')
    for s in S:
        s['coef'] = {_param(s.get('raw'), *k): v for k, v in s['coef'].items()}
        s.pop('raw', None)
    other = {}
    for (k, p), v in zoom.items():
        vals = [v.get(i + 1, 0.0) for i in range(nz)]
        if k == 'THIC' and p < len(S):
            S[p]['t'] = vals
        elif len(set(map(str, vals))) > 1:
            other['%s %d' % (k, p)] = vals
    ap = next(([n, [float(one[k][0])]] for k, n in (('ENPD', 'EntrancePupilDiameter'), ('FNUM', 'ImageSpaceFNum'), ('OBNA', 'ObjectSpaceNA'))
               if k in one), ['FloatByStopSize', [0.0]])
    if 'APER 0' in other:
        ap[1] = other.pop('APER 0')
    ft = one.get('FTYP', ['0', '0', '1', '1'])
    nf, nw = max(1, int(ft[2])), max(1, int(ft[3]))
    col = lambda k: ([float(v) for v in one.get(k, [])] + [0.0] * nf)[:nf]
    waves = [waves.get(i + 1, (0.55, 1.0)) for i in range(nw)]
    kind = int(ft[0])
    return dict(title=one.get('NAME', [''])[0], unit={'MM': 'Millimeters', 'CM': 'Centimeters', 'IN': 'Inches'}.get(one.get('UNIT', ['MM'])[0], 'Meters'),
                configs=nz, labels=[''] * nz, aperture=ap, field_type=ZMX_FIELDS[kind] if kind < 4 else str(kind),
                fields=[[[x], [y]] for x, y in zip(col('XFLN'), col('YFLN'))], waves=[w[0] for w in waves], weights=[w[1] for w in waves],
                primary=int(one.get('PWAV', ['1'])[0]), vignetting=[[[v] for v in r] for r in zip(*(col(k) for k in ('VDXN', 'VDYN', 'VCXN', 'VCYN')))],
                zoom=other, surfaces=S)


def _param(raw, kind, n):
    if raw == 'EVENASPH' and kind == 'PARM' and n <= 8:
        return 'A%d' % (2 * n)
    if raw == 'COORDBRK' and kind == 'PARM' and n <= 6:
        return ('偏心X', '偏心Y', '傾きX', '傾きY', '傾きZ', '順序')[n - 1]
    return ('P%d' if kind == 'PARM' else 'X%d') % n


# ------------------------------------------------------- OpticStudioの計算結果 (.zos)
def from_result(results):
    """{ズーム番号: bridgeのanalyzeの結果} から辞書を作る。"""
    R = [results[c] for c in sorted(results)]
    first, y = R[0], R[0]['system']
    out = []
    for i, s in enumerate(first['surfaces']):
        r = s['radius']
        coef = {}
        for p in s['par']:
            m = re.match(r'(\d+)\s*(?:st|nd|rd|th|次)', p['name'])
            coef['A' + m.group(1) if m else p['name']] = p['value']
        t = [_clip(q['surfaces'][i]['thickness']) for q in R]
        sd = s['sd'] if s['sd'] and math.isfinite(s['sd']) and s['sd'] < 1e8 else None
        out.append(surface(cv=1 / r if r and math.isfinite(r) else 0.0, t=t, glass=s['material'], nd=s['nd'] if s['has_glass'] else None,
                           conic=s['conic'], coef=coef, semi=sd, stop=s['stop'], comment=s['comment'] or '',
                           type='' if s['type'] == 'Standard' else '非球面' if s['type'] == 'EvenAspheric' else s['type_name']))
    out[-1]['t'] = [0.0]            # 像面の後ろの間隔には意味がない
    per = lambda f: [f(q['system']) for q in R]
    fields = [[per(lambda q: q['fields'][i][0]), per(lambda q: q['fields'][i][1])] for i in range(len(y['fields']))]
    vig = [[per(lambda q: q['vignetting'][i][k]) for k in range(4)] for i in range(len(y['fields']))]
    return dict(title=y['name'], unit=y['unit'], configs=len(R), labels=[''] * len(R), aperture=['pfno', per(lambda q: q['pfno'])],
                field_type=y['field_type'], fields=fields, waves=y['waves'], weights=y['weights'], primary=y['primary'],
                vignetting=vig, zoom={}, surfaces=out)


def _clip(v):
    return INF if v is None or not math.isfinite(v) or abs(v) > INF else v


# ------------------------------------------------------------------------ 比較
def same(a, b, tol=1e-9):
    if isinstance(a, (list, tuple)) and isinstance(b, (list, tuple)):
        a, b = squeeze(a), squeeze(b)
        return len(a) == len(b) and all(same(x, y, tol) for x, y in zip(a, b))
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return abs(a - b) <= max(tol * max(abs(a), abs(b)), 1e-13)
    return a == b


_same = same


def squeeze(v):
    """ズームで変わらない値の並びは1つにまとめる。"""
    return v[:1] if len(v) > 1 and all(not isinstance(x, (list, tuple)) and x == v[0] for x in v) else v


def _glass_key(g):
    return re.sub(r'[-\s]', '', g.upper()).partition('_')[0]


ORDERS = ['A%d' % n for n in range(2, 21, 2)]


def features(lens):
    """面ごとの特徴を並べた配列。類似度の計算に使う。
    列: 曲率, 間隔 (最初・中間・最後のズーム), 硝材, コーニック, 非球面係数 (A2〜A20), その他の係数, 偏心, Nd"""
    out = []
    for s in lens['surfaces']:
        t = [min(abs(v), 1e4) for v in s['t']]
        rest = sum(abs(v) for k, v in s['coef'].items() if k not in ORDERS)
        dec = sum(abs(v) for row in s['dec'] or [] for v in row)
        out.append([s['cv'], t[0], t[len(t) // 2], t[-1], hash(_glass_key(s['glass'])) % 1000003 if s['glass'] else 0, s['conic']] +
                   [s['coef'].get(k, 0.0) for k in ORDERS] + [rest, dec, s['nd'] or 0.0])
    return np.array(out)


def system_features(lens):
    """系の設定の特徴: 明るさ, 最大視野, ズーム数, 波長の数, 平均波長"""
    field = max((abs(v) for f in lens['fields'] for axis in f for v in axis), default=0.0)
    a = lens['aperture'][1]
    return [lens['aperture'][0], sum(a) / len(a), field, lens['configs'], len(lens['waves']), sum(lens['waves']) / len(lens['waves'])]


def _ratio(x, y, eps):
    return np.abs(x - y) / (np.abs(x) + np.abs(y) + eps)


def costs(a, b):
    """対応する面どうしの違い（0 = 同じ、1 = 全く違う）"""
    c = np.minimum(1, 2 * _ratio(a[..., 0], b[..., 0], 2e-4))
    t = np.minimum(1, 2 * _ratio(a[..., 1:4], b[..., 1:4], 0.05)).mean(axis=-1)
    x, y = a[..., 5:16], b[..., 5:16]
    used = (x != 0) | (y != 0)
    asph = _ratio(x, y, 1e-30).sum(axis=-1) / np.maximum(1, used.sum(axis=-1))
    other = (_ratio(a[..., 16:18], b[..., 16:18], 1e-9).sum(axis=-1) + np.minimum(1, 100 * np.abs(a[..., 18] - b[..., 18])) * (a[..., 18] * b[..., 18] != 0)) / 3
    return 0.35 * c + 0.2 * t + 0.3 * (a[..., 4] != b[..., 4]) + 0.1 * asph + 0.05 * other


def system_cost(a, b):
    """系の設定の違い（0〜0.05）"""
    d = [min(1.0, 2 * abs(x - y) / (abs(x) + abs(y) + 1e-9)) for x, y in zip(a[1:], b[1:])]
    if a[0] != b[0]:                # 入射瞳径とF値など、種類が違うと比べられない
        d[0] = 0.0
    return 0.05 * sum(d) / len(d)


# ---------------------------------------------------- 形式をまたいだ同一レンズの判定
BREAK = {'偏心X', '偏心Y', '傾きX', '傾きY', '傾きZ', '順序'}


def core(lens):
    """形式によらないレンズの中身。変換で増減する、屈折しない平面（ダミー面・座標ブレーク）は前後の間隔にまとめる。"""
    S, n, rows, unsure = lens['surfaces'], lens['configs'], [], bool(lens.get('unread'))
    for i, s in enumerate(S):
        t = np.array((s['t'] * n)[:n] if len(s['t']) < n else s['t'][:n], dtype=float)
        rest = {k for k, v in s['coef'].items() if v and k not in ORDERS and k not in ('順序', '規格化半径')}
        unsure = unsure or bool(rest) or bool(s['dec'])         # 形式ごとに表し方が違い、同じかを確かめられない
        if 0 < i < len(S) - 1 and not s['cv'] and not s['stop'] and not s['glass'] and not S[i - 1]['glass'] and not set(s['coef']) - BREAK:
            rows[-1][1] += t
        else:
            rows.append([s['cv'], t, s, s['conic'] if s['cv'] else 0.0])
    return dict(cv=np.array([r[0] for r in rows]), t=np.minimum(np.abs(np.array([r[1] for r in rows])), 1e9) * np.sign([r[1] for r in rows]),
                k=np.array([r[3] for r in rows]), coef=np.array([[r[2]['coef'].get(o, 0.0) for o in ORDERS] for r in rows]),
                glass=[(_glass_key(r[2]['glass']).replace('REFL', 'MIRROR'), r[2]['nd']) for r in rows], stop=[r[2]['stop'] for r in rows],
                unsure=unsure, size=sum(abs(r[0]) for r in rows), aperture=lens['aperture'], unit=lens['unit'])


def _near(x, y, rel, least):
    return bool((np.abs(x - y) <= np.maximum(rel * np.maximum(np.abs(x), np.abs(y)), least)).all())


def same_lens(a, b):
    """core どうしが、書き出しの丸め誤差を除いて同じレンズか。True / False / None（面は同じだが、偏心などを確かめられない）"""
    if abs(a['size'] - b['size']) > 2e-6 * (a['size'] + b['size']) + 1e-8:       # 曲率の合計で、違うレンズを素早く除く
        return False
    if a['t'].shape != b['t'].shape or a['stop'] != b['stop'] or a['unit'] != b['unit']:
        return False
    if not (_near(a['cv'], b['cv'], 1e-6, 1e-10) and _near(a['t'], b['t'], 1e-6, 2e-6) and _near(a['k'], b['k'], 1e-5, 1e-9) and _near(a['coef'], b['coef'], 1e-5, 0)):
        return False
    for (g, n), (h, m) in zip(a['glass'], b['glass']):
        if g != h and not (g and h and n and m and abs(n - m) < 2e-5):
            return False
    if a['aperture'][0] == b['aperture'][0] and not same(a['aperture'][1], b['aperture'][1], 1e-5):
        return False
    return None if a['unsure'] or b['unsure'] else True


def same_data(a, b):
    """同じ形式のファイルどうしで、タイトルと備考のほかに光学データの違いがないか"""
    d = diff(a, b)
    return all(n == 'タイトル' for n, _, _ in d['system']) and all(
        i is not None and j is not None and (not c or set(c) == {'その他'} and c['その他'].startswith('備考')) for i, j, c in d['surfaces'])


GAP = 0.45


def align(a, b):
    """面の対応を求める。戻り値: ([(aの面 or None, bの面 or None)], 1面あたりの違い)"""
    n, m = len(a), len(b)
    if n == m:
        c = costs(a, b)
        if c.mean() < 0.15 and c.max() < 0.7:
            return [(i, i) for i in range(n)], float(c.mean())
    C = costs(a[:, None, :], b[None, :, :]).tolist()
    D = [[GAP * j for j in range(m + 1)]]
    for i in range(1, n + 1):
        prev, row = D[-1], [GAP * i]
        for j in range(1, m + 1):
            row.append(min(prev[j - 1] + C[i - 1][j - 1], prev[j] + GAP, row[-1] + GAP))
        D.append(row)
    pairs, i, j = [], n, m
    while i or j:
        # 物体面どうし・像面どうしは必ず対応させる
        if i and j and (abs(D[i][j] - D[i - 1][j - 1] - C[i - 1][j - 1]) < 1e-12 or i == n and j == m or i == j == 1):
            i, j = i - 1, j - 1
            pairs.append((i, j))
        elif i and abs(D[i][j] - D[i - 1][j] - GAP) < 1e-12:
            i -= 1
            pairs.append((i, None))
        else:
            j -= 1
            pairs.append((None, j))
    return pairs[::-1], D[n][m] / max(n, m)


def distance(a, b):
    return align(a, b)[1]


def num(v, digits=7):
    if v is None:
        return '—'
    if isinstance(v, str):
        return v
    return '∞' if abs(v) >= INF else '%.*g' % (digits, v)


def fixed(v, places=3):
    """小数第 places 位までの表示。末尾の0は省く。"""
    if v is None or isinstance(v, str) or abs(v) >= 1e7:
        return num(v)
    t = '%.*f' % (places, v)
    t = t.rstrip('0').rstrip('.') if '.' in t else t
    return '0' if t == '-0' else t


def nums(v, places=3):
    return ' / '.join(fixed(x, places) for x in squeeze(v))


def differ(text, a, b):
    """小数第3位までの (前, 後)。丸めると同じに見えるときだけ、違いが見える桁まで増やす。text(値, 桁数)"""
    for d in (3, 4, 5, 6, 8, 10, 13):
        x, y = text(a, d), text(b, d)
        if x != y:
            break
    return x, y


def radius(cv):
    return '∞' if abs(cv) < 1e-14 else fixed(1 / cv)


def change(old, new):
    return '%s → %s' % (old, new)


def change_num(a, b):
    a, b = (a, b) if isinstance(a, list) else ([a], [b])
    return change(*differ(nums, a, b))


def change_coef(k, a, b):
    """非球面などの係数は桁が小さいので、有効数字4桁で書く。"""
    if k in BREAK or k == '規格化半径':
        return change_num(a, b)
    return change(*next(((num(a, d), num(b, d)) for d in (4, 6, 9, 12) if num(a, d) != num(b, d)), (num(a, 16), num(b, 16))))


def change_radius(a, b):
    r = lambda c: INF if abs(c) < 1e-14 else 1 / c
    return change_num(r(a), r(b))


COLUMNS = ['R', 'D', '硝材', '有効径', 'K・非球面', 'その他']


def cells(s):
    """1つの面の表示用の文字列（COLUMNSの順）"""
    extra = (['K ' + fixed(s['conic'])] if s['conic'] else []) + ['%s %s' % (k, fixed(v) if k in BREAK or k == '規格化半径' else num(v, 4)) for k, v in sorted(s['coef'].items(), key=_order)]
    other = [t for t in (s['type'], '絞り' if s['stop'] else '', '偏心' if s['dec'] else '', s['comment']) if t]
    return [radius(s['cv']), nums(s['t']), s['glass'], fixed(s['semi']), ', '.join(extra), ' '.join(other)]


def _order(item):
    m = re.search(r'\d+', item[0])
    return re.sub(r'\d+', '', item[0]), int(m.group()) if m else 0


def diff_surface(a, b, cross=False):
    """変わった項目: {列名: 「前 → 後」}。cross: .seq と .zmx など形式が違うときは、書き出しの丸め誤差と備考の違いを無視する。"""
    def same(x, y, tol=1e-9, least=0.0):
        if not cross:
            return _same(x, y, tol)
        x, y = (squeeze(v) if isinstance(v, list) else [v] for v in (x, y))
        n = max(len(x), len(y))
        return len(x) in (1, n) and len(y) in (1, n) and all(abs(p - q) <= max(1e-6 * max(abs(p), abs(q)), least) for p, q in zip(x * (n // len(x)), y * (n // len(y))))
    d = {}
    if not same(a['cv'], b['cv'], least=1e-10):
        d['R'] = change_radius(a['cv'], b['cv'])
    if not same(a['t'], b['t'], least=2e-6):
        d['D'] = change_num(a['t'], b['t'])
    if _glass_key(a['glass']) != _glass_key(b['glass']):
        d['硝材'] = change(a['glass'] or '空気', b['glass'] or '空気')
    elif a['nd'] and b['nd'] and not same(a['nd'], b['nd'], 1e-7):
        d['硝材'] = '%s  Nd %s' % (b['glass'], change('%.6f' % a['nd'], '%.6f' % b['nd']))
    if (a['fixed'] or b['fixed']) and a['semi'] is not None and b['semi'] is not None and not same(a['semi'], b['semi']):
        d['有効径'] = change_num(a['semi'], b['semi'])
    t = [] if same(a['conic'], b['conic']) else ['K ' + change_num(a['conic'], b['conic'])]
    for k, _ in sorted(dict(a['coef'], **b['coef']).items(), key=_order):
        u, v = a['coef'].get(k, 0.0), b['coef'].get(k, 0.0)
        if not same(u, v):
            t.append('%s %s' % (k, change_coef(k, u, v)))
    if t:
        d['K・非球面'] = ', '.join(t)
    t = []
    if a['type'] != b['type']:
        t.append(change(a['type'] or '標準面', b['type'] or '標準面'))
    if a['stop'] != b['stop']:
        t.append('絞りに変更' if b['stop'] else '絞りを解除')
    if not _same(a['dec'] or [[0.0]] * 5, b['dec'] or [[0.0]] * 5):
        t.append('偏心を変更')
    if a['comment'] != b['comment'] and not cross:
        t.append('備考 ' + change(a['comment'] or 'なし', b['comment'] or 'なし'))
    if t:
        d['その他'] = ', '.join(t)
    return d


def diff_system(a, b):
    """面以外の違い: [(項目, 前, 後)]"""
    out = []

    def add(name, x, y, text=nums):
        if not same(x, y):
            out.append((name, text(x), text(y)))
    if a['aperture'][0] == b['aperture'][0] or {a['aperture'][0], b['aperture'][0]} <= {'ImageSpaceFNum', 'pfno'}:
        if not same(a['aperture'][1], b['aperture'][1], 1e-6 if 'pfno' in (a['aperture'][0], b['aperture'][0]) else 1e-9):
            out.append((APERTURES[b['aperture'][0]],) + differ(nums, a['aperture'][1], b['aperture'][1]))
    else:
        t = lambda q, d: '%s %s' % (APERTURES[q[0]], nums(q[1], d))
        out.append(('明るさ',) + differ(t, a['aperture'], b['aperture']))
    if a['configs'] != b['configs']:
        out.append(('ズームポジション', '%d' % a['configs'], '%d' % b['configs']))
    kind = lambda q: FIELD_NAMES.get(q['field_type'], q['field_type'])
    text = lambda q, d: '%s %s' % (kind(q), ', '.join(nums(f[1], d) if not any(f[0]) else '(%s, %s)' % (nums(f[0], d), nums(f[1], d)) for f in q['fields']))
    if a['field_type'] != b['field_type'] or not _same_rows(a['fields'], b['fields']):
        out.append(('視野',) + differ(text, a, b))
    elif not _same_rows(a['vignetting'], b['vignetting']):
        t = lambda q, d: ' ; '.join(', '.join(nums(v, d) for v in f) for f in q['vignetting'])
        out.append(('口径食係数',) + differ(t, a, b))
    add('波長 (nm)', a['waves'], b['waves'], lambda v: ', '.join('%.6g' % (1000 * x) for x in v))
    add('波長の重み', a['weights'], b['weights'], lambda v: ', '.join('%g' % x for x in v))
    if a['primary'] != b['primary']:
        out.append(('主波長', '%d番' % a['primary'], '%d番' % b['primary']))
    if a['unit'] != b['unit']:
        out.append(('単位', a['unit'], b['unit']))
    for k in sorted(set(a['zoom']) | set(b['zoom'])):
        x, y = a['zoom'].get(k), b['zoom'].get(k)
        if x is None or y is None or not same(x, y):
            out.append(('ズーム項目 ' + k,) + differ(lambda v, d: nums(v, d) if v else 'なし', x, y))
    x, y = a.get('unread', []), b.get('unread', [])
    if x != y:
        only = lambda p, q: ' ; '.join(t for t in p if t not in q) or 'なし'
        out.append(('未対応の命令', only(x, y), only(y, x)))
    if a['title'] != b['title']:
        out.append(('タイトル', a['title'] or 'なし', b['title'] or 'なし'))
    return out


def _same_rows(a, b):
    return len(a) == len(b) and all(same(x, y) for r, q in zip(a, b) for x, y in zip(r, q))


def diff(a, b):
    """a（前）と b（後）の違い。surfaces: [(前の面番号, 後の面番号, {列名: 変更})]"""
    pairs, _ = align(features(a), features(b))
    cross = '.seq' in (a.get('source'), b.get('source')) and a.get('source') != b.get('source')
    rows = [(i, j, diff_surface(a['surfaces'][i], b['surfaces'][j], cross) if i is not None and j is not None else {}) for i, j in pairs]
    return dict(system=diff_system(a, b), surfaces=rows)


def summarize(d, a, b):
    """差分を一覧に出す1行の文章にする。"""
    if not d['system'] and all(i is not None and j is not None and not c for i, j, c in d['surfaces']):
        return '光学データの変更なし'
    out = []
    names = lambda S, idx: ', '.join('S%d%s' % (i, '(%s)' % S[i]['glass'] if S[i]['glass'] else '') for i in idx[:3]) + (' ほか' if len(idx) > 3 else '')
    new, gone = [j for i, j, _ in d['surfaces'] if i is None], [i for i, j, _ in d['surfaces'] if j is None]
    if new:
        out.append('%d面追加: %s' % (len(new), names(b['surfaces'], new)))
    if gone:
        out.append('%d面削除: %s' % (len(gone), names(a['surfaces'], gone)))
    for col in COLUMNS:
        hit = [(j, c[col]) for _, j, c in d['surfaces'] if col in c]
        if col == '硝材':
            index = [h for h in hit if '  Nd ' in h[1]]
            hit = [h for h in hit if h not in index]
            if index:
                out.append('屈折率 %d面' % len(index))
        if col == 'その他':
            hit = [(j, t) for j, t in hit if not t.startswith('備考')] or ([] if len(hit) == 0 else [(None, '備考 %d面' % len(hit))])
        if not hit:
            continue
        if len(hit) <= (3 if col == '硝材' else 2 if col != 'K・非球面' else 0) and all(len(t) < 46 for _, t in hit):
            out.append(', '.join('%s%s%s' % ('S%d ' % j if j is not None else '', col + ' ' if col not in ('その他', '硝材') else '', t.replace(' → ', '→'))
                                 for j, t in hit))
        else:
            out.append('%s %d面' % ({'K・非球面': '非球面', 'その他': '面の種類・偏心'}.get(col, col), len(hit)))
    for name, x, y in d['system']:
        out.append('%s %s→%s' % (name, x, y) if len(x) + len(y) < 24 and name != 'タイトル' else name + 'を変更')
    # 構成の変化が先に見えるよう、面の追加・削除と硝材を前に置く
    first = [t for t in out if '面追加' in t or '面削除' in t] + [t for t in out if re.match(r'S\d+ .*→', t) and not re.match(r'S\d+ (R|D|有効径) ', t)]
    return ' ／ '.join(first + [t for t in out if t not in first])


def outline(lens):
    """レンズの構成を短く書く（系統の最初の版に使う）。"""
    S = lens['surfaces']
    n = sum(1 for s in S if s['glass'] and s['glass'].upper() != 'MIRROR')
    t = ['%d枚構成' % n if n else '%d面' % (len(S) - 2)]
    mirrors = sum(s['glass'].upper() == 'MIRROR' for s in S)
    if mirrors:
        t.append('ミラー%d面' % mirrors)
    if lens['configs'] > 1:
        t.append('%dポジション' % lens['configs'])
    asph = sum(any(k[0] == 'A' for k in s['coef']) or bool(s['conic']) for s in S)
    if asph:
        t.append('非球面%d面' % asph)
    return '、'.join(t) + ('  「%s」' % lens['title'] if lens['title'] else '')


def text_changes(a, b, limit=6):
    """テキスト形式どうしで変わった行の命令名。光学データが同じときの説明に使う。"""
    count = lambda t: _count(line.strip() for line in t.splitlines() if line.strip())
    x, y = count(a), count(b)
    keys = []
    for line in [q for q in x if x[q] != y.get(q)] + [q for q in y if y[q] != x.get(q)]:
        k = line.split()[0][:8]
        if k not in keys:
            keys.append(k)
    return keys[:limit] + (['…'] if len(keys) > limit else [])


def _count(items):
    d = {}
    for i in items:
        d[i] = d.get(i, 0) + 1
    return d


# ------------------------------------------------------------------ 断面図の形状
def sag(s, y):
    c, k = s['cv'], s['conic']
    q = 1 - (1 + k) * c * c * y * y
    if q < 0:
        return None
    z = c * y * y / (1 + math.sqrt(q))
    for name, v in s['coef'].items():
        m = re.match(r'A(\d+)$', name)
        if m:
            z += v * y ** int(m.group(1))
    return z if abs(z) < 1e4 else None


def section(lens, config=0):
    """断面図の線。偏心は反映しない。戻り値: [(種類, [(z, y)], 面番号)] 種類は glass / mirror / stop / image"""
    S = lens['surfaces']
    pick = lambda v: v[min(config, len(v) - 1)]
    z, zs = 0.0, [0.0]
    for s in S[1:]:
        zs.append(z)
        t = pick(s['t'])
        z += t if abs(t) < INF else 0.0
    semi = [s['semi'] if s['semi'] and s['semi'] < 1e6 else None for s in S]

    def curve(i, h):
        own = min(h, semi[i] or h)
        pts = []
        for k in range(-12, 13):
            y = own * k / 12
            v = sag(S[i], y)
            if v is not None:
                pts.append((zs[i] + v, y))
        if pts and h > own * 1.0001:        # 有効径の外側は平坦
            pts = [(pts[0][0], -h)] + pts + [(pts[-1][0], h)]
        return pts
    out = []
    for i in range(1, len(S)):
        s = S[i]
        g = s['glass'].upper()
        if g and g != 'MIRROR' and i + 1 < len(S):
            h = max([v for v in (semi[i], semi[i + 1]) if v] or [0])
            if h:
                a, b = curve(i, h), curve(i + 1, h)
                if len(a) > 2 and len(b) > 2:
                    out.append(('glass', a + b[::-1], i))
        kind = 'mirror' if g == 'MIRROR' else 'stop' if s['stop'] else 'image' if i == len(S) - 1 else None
        if kind and semi[i]:
            out.append((kind, curve(i, semi[i]), i))
    return out
