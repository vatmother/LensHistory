"""性能の推移グラフ。指標ごとに小さなグラフを縦に並べ、横軸に版を取る。"""
import targets

COLORS = ['#257de0', '#f47230', '#00b894']      # LensViewerの系列色。ズームポジションに固定の順で割り当てる
INK, SUB, GRID, BAD = '#191919', '#666666', '#e3e3e3', '#c62828'
DEFAULT = ['efl', 'total', 'dist']


def zooms_of(perfs):
    """線にするズームポジション。4つ以上あるときは、最初・中間・最後だけにする。"""
    n = max([p[1].get('configs', 1) for p in perfs if p and 1 in p] or [1])
    return list(range(1, n + 1)) if n <= 3 else [1, (n + 1) // 2, n]


def draw(fig, versions, perf, keys, freqs, goals=()):
    """versions: 古い順の版。perf: {sha: {ズーム番号: 指標}}。戻り値: [(座標軸, キー)]"""
    import plots                                # LensViewerのもの（日本語フォントの設定を含む）
    fig.clear()
    P = [perf.get(v['sha'], {}) for v in versions]
    zooms, info = zooms_of(P), {k: (n, d) for k, n, d in targets.catalog(freqs)}
    keys = [k for k in keys if k in info]
    if not keys or not any(P):
        fig.text(0.5, 0.5, '表示する指標を選んでください。' if any(P) else 'まだ性能を計算していません。', ha='center', va='center', color=INK)
        return []
    axes = fig.subplots(len(keys), 1, sharex=True, squeeze=False)[:, 0]
    x = list(range(len(versions)))
    for ax, k in zip(axes, keys):
        plots.style(ax)
        ax.grid(False, axis='x')
        ax.set_title(info[k][0], loc='left', fontsize=9, color=INK)
        values, ends = [], []
        for c, z in zip(COLORS, zooms):
            y = [targets.value(p[z], k, freqs) if z in p else None for p in P]
            y = [float('nan') if v is None else v for v in y]
            have = [(i, v) for i, v in enumerate(y) if v == v]
            values += [v for _, v in have]
            # 未計算の版は飛ばして、前後を結ぶ
            ax.plot([i for i, _ in have], [v for _, v in have], color=c, lw=2, marker='o', ms=6, mec='white', mew=1, zorder=4)
            if have and len(zooms) > 1:
                ends.append((have[-1], z))
        mine = [t for t in goals if t['key'] == k]
        if mine:
            ax.set_title('破線: 目標 ' + '、'.join(targets.limit_text(t) + ('（Z%d）' % t['zoom'] if t['zoom'] else '') for t in mine), loc='right', fontsize=8, color=SUB)
        for t in mine:
            for side in ('min', 'max'):
                if t[side] is not None:
                    ax.axhline(t[side], color=SUB, lw=1, ls=(0, (4, 3)), zorder=2)
                    values.append(t[side])
            for i, p in enumerate(P):           # 目標を外れた点に印を付ける
                for z, v, ok in targets.check(p, t, freqs)[1]:
                    if ok is False and z in zooms:
                        ax.plot([i], [v], marker='x', ms=11, mew=1.8, color=BAD, zorder=5)
        if values:
            a, b = min(values), max(values)
            pad = 0.14 * (b - a) if b - a > 1e-6 * max(abs(a), abs(b)) else 0.02 * max(abs(a), 1e-3)
            ax.set_ylim(a - pad, b + pad)
            near = 11 / 72 / (fig.get_figheight() * 0.75 / len(keys)) * (b - a + 2 * pad)     # 文字の高さに当たる値の幅
            groups = []
            for p, z in sorted(ends, key=lambda e: e[0][1]):
                if groups and groups[-1][0][0] == p[0] and p[1] - groups[-1][0][1] < near:
                    groups[-1][1].append(z)         # 重なる文字は1つにまとめる
                else:
                    groups.append((p, [z]))
            for p, zs in groups:
                ax.annotate('Z' + ','.join(map(str, sorted(zs))), p, xytext=(8, 0), textcoords='offset points', va='center', fontsize=8, color=INK)
        ax.ticklabel_format(axis='y', useOffset=False)
    last = axes[-1]
    step = max(1, len(x) // max(1, int(fig.get_figwidth() / 0.55)))
    last.set_xticks(x[::step])
    last.set_xticklabels(['No.%d' % v['no'] for v in versions][::step], rotation=0 if len(x[::step]) <= 14 else 60)
    last.set_xlim(-0.4, len(x) - 0.6 + 0.02 * len(x))
    from matplotlib.lines import Line2D
    marks = [Line2D([], [], color=c, lw=2, marker='o', ms=6, label='ズーム%d' % z) for c, z in zip(COLORS, zooms)] if len(zooms) > 1 else []
    if goals and any(t['key'] in keys for t in goals):
        marks.append(Line2D([], [], color=BAD, lw=0, marker='x', ms=9, mew=1.8, label='目標から外れた値'))
    if marks:
        fig.legend(handles=marks, loc='upper right', ncol=len(marks), frameon=False, fontsize=8)
    w, h = fig.get_size_inches()
    fig.subplots_adjust(left=0.75 / w, right=1 - 0.45 / w, top=1 - 0.5 / h, bottom=0.5 / h, hspace=0.42)
    return list(zip(axes, keys))
