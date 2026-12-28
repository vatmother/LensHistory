"""版の比較の報告書を、Excelファイルか、PowerPointの新しい資料に出力する。"""
import os
import re
import time

import lensdata
import targets
import trend

HEAD, CHANGED, NEW, GONE, BAD = 'F0F0F0', 'FDEBDF', 'DFF3E2', 'F7D9D7', 'F7C9C5'


class Report:
    """出力する内容。versions は古い順。隣り合う版どうしを比べる。"""

    def __init__(self, store, project, versions, perf, conditions, goals, parts, draw_sections, folder):
        self.store, self.project, self.versions, self.perf = store, project, versions, perf
        self.freqs, self.sampling, self.goals, self.parts = conditions['freqs'], conditions['sampling'][2:], goals, parts
        self.draw_sections, self.folder = draw_sections, folder     # draw_sections(前の版, 後の版, 保存先)
        self.pairs = []
        for a, b in zip(versions, versions[1:]):
            x, y = (store.lens(v['sha']) for v in store.match(a, b))
            d = lensdata.diff(x, y) if x and y else None
            self.pairs.append((a, b, d, lensdata.summarize(d, x, y) if d else '中身が未計算の版があるため、変更点を出せません'))

    @staticmethod
    def title(v):
        return 'No.%d %s' % (v['no'], v['name'])

    def goal_text(self, v):
        if not self.goals:
            return ''
        ok, bad, unknown, _ = targets.judge(self.perf.get(v['sha'], {}), self.goals, self.freqs)
        return '%d項目中 %d達成、%d未達' % (len(self.goals), ok, bad) + ('、%d未計算' % unknown if unknown else '')

    def surfaces(self, a, b, d):
        """変わった面: [(種類, [前, 後, …], {色を付ける列})]"""
        A, B = (self.store.lens(v['sha'])['surfaces'] for v in self.store.match(a, b))
        out = []
        for i, j, c in d['surfaces']:
            if j is None:
                out.append(('gone', ['S%d' % i, '削除'] + lensdata.cells(A[i]), ()))
            elif i is None:
                out.append(('new', ['追加', 'S%d' % j] + lensdata.cells(B[j]), ()))
            elif c:
                out.append(('', ['S%d' % i, 'S%d' % j] + [c.get(k, t) for k, t in zip(lensdata.COLUMNS, lensdata.cells(B[j]))],
                            {n + 2 for n, k in enumerate(lensdata.COLUMNS) if k in c}))
        return out

    def performance(self):
        """[(ズーム番号, [(指標, 桁数, [版ごとの値], [版ごとの達成], 目標)])]"""
        P, out = [self.perf.get(v['sha'], {}) for v in self.versions], []
        for z in sorted({z for p in P for z in p}):
            rows = []
            for k, n, digits in targets.catalog(self.freqs):
                vals = [targets.value(p[z], k, self.freqs) if z in p else None for p in P]
                if all(v is None for v in vals):
                    continue
                goals = [t for t in self.goals if t['key'] == k and t['zoom'] in (0, z)]
                rows.append((n, digits, vals, [None if v is None else all(targets.inside(v, t) for t in goals) for v in vals],
                             ', '.join(map(targets.limit_text, goals))))
            out.append((z, rows))
        return out

    def section_file(self, n):
        path = os.path.join(self.folder, 'section%d.png' % n)
        self.draw_sections(self.pairs[n][0], self.pairs[n][1], path)
        return path

    def trend_file(self, w, h):
        """推移グラフ。計算済みの版が2つ以上なければ None。"""
        if sum(bool(self.perf.get(v['sha'])) for v in self.versions) < 2:
            return None
        from matplotlib.backends.backend_agg import FigureCanvasAgg
        from matplotlib.figure import Figure
        keys = list(dict.fromkeys([t['key'] for t in self.goals] + trend.DEFAULT))
        if any(m.get('mtf') for p in self.perf.values() for m in p.values()):
            keys.append('mtf:%g:mean' % self.freqs[len(self.freqs) // 2])
        fig = Figure(figsize=(w, h), facecolor='white')
        FigureCanvasAgg(fig)
        trend.draw(fig, self.versions, self.perf, list(dict.fromkeys(keys))[:4], self.freqs, self.goals)
        path = os.path.join(self.folder, 'trend.png')
        fig.savefig(path, dpi=160)
        return path

    # ----------------------------------------------------------------- Excel
    def excel(self, path):
        from openpyxl import Workbook
        from openpyxl.drawing.image import Image
        from openpyxl.styles import Alignment, Font, PatternFill
        from openpyxl.utils import get_column_letter
        book = Workbook()
        fill = lambda c: PatternFill('solid', fgColor=c)

        def put(ws, r, c, v, color=None, bold=False, wrap=False, form=None):
            cell = ws.cell(row=r, column=c)
            if isinstance(v, str):
                cell.value = re.sub(r'[\x00-\x08\x0b\x0c\x0e-\x1f]', '', v)
                cell.data_type = 's'            # 「=」で始まるメモを数式にしない
            else:
                cell.value = v
            if color:
                cell.fill = fill(color)
            cell.font = Font(name='Meiryo UI', size=10, bold=bold)
            cell.alignment = Alignment(vertical='top', wrap_text=wrap)
            if form:
                cell.number_format = form

        def widths(ws, w):
            for i, x in enumerate(w):
                ws.column_dimensions[get_column_letter(i + 1)].width = x
        ws = book.active
        ws.title = '概要'
        put(ws, 1, 1, '%s　変更点と性能' % self.project, bold=True)
        put(ws, 2, 1, '作成 %s ／ MTFのサンプリング %s' % (time.strftime('%Y/%m/%d %H:%M'), self.sampling))
        heads = ['No.', 'ファイル', '更新日時', '前の版（この報告書での並び）からの変更点', 'メモ', '状態', '目標仕様']
        for c, h in enumerate(heads):
            put(ws, 4, c + 1, h, HEAD, True)
        for r, v in enumerate(self.versions):
            text = self.pairs[r - 1][3] if r else '（比較の起点）'
            row = [v['no'], v['name'], time.strftime('%Y/%m/%d %H:%M', time.localtime(v['time'])), text, v['memo'], v['state'], self.goal_text(v)]
            for c, t in enumerate(row):
                put(ws, r + 5, c + 1, t, wrap=c in (1, 3, 4, 6))
        widths(ws, [7, 34, 17, 60, 40, 8, 28])
        ws.freeze_panes = 'A5'
        if 'changes' in self.parts:
            ws, r = book.create_sheet('変更点'), 1
            for a, b, d, text in self.pairs:
                put(ws, r, 1, '%s → %s' % (self.title(a), self.title(b)), bold=True)
                put(ws, r + 1, 1, text)
                r += 3
                if d and d['system']:
                    for c, h in enumerate(['系の設定', '', '前', '後']):
                        put(ws, r, c + 1, h, HEAD, True)
                    for n, x, y in d['system']:
                        r += 1
                        put(ws, r, 1, n)
                        put(ws, r, 3, x, CHANGED)
                        put(ws, r, 4, y, CHANGED)
                    r += 2
                rows = self.surfaces(a, b, d) if d else []
                if rows:
                    for c, h in enumerate(['前', '後'] + lensdata.COLUMNS):
                        put(ws, r, c + 1, h, HEAD, True)
                    for kind, row, marked in rows:
                        r += 1
                        for c, t in enumerate(row):
                            put(ws, r, c + 1, t, dict(new=NEW, gone=GONE).get(kind) or (CHANGED if c in marked else None))
                    r += 1
                r += 2
            widths(ws, [14, 8, 26, 34, 30, 20, 60, 30])
        if 'performance' in self.parts:
            ws, r = book.create_sheet('性能'), 1
            two = len(self.versions) == 2
            for z, rows in self.performance():
                for c, h in enumerate(['ズーム %d' % z] + [self.title(v) for v in self.versions] + (['差'] if two else []) + (['目標'] if self.goals else [])):
                    put(ws, r, c + 1, h, HEAD, True, True)
                for n, digits, vals, ok, goal in rows:
                    r += 1
                    form = '0.000' if n.startswith('MTF') else 'General'
                    put(ws, r, 1, n)
                    for c, (v, k) in enumerate(zip(vals, ok)):
                        put(ws, r, c + 2, '未計算' if v is None else float('%.*g' % (digits + 2, v)), BAD if k is False else None, form=form)
                    if two and None not in vals:
                        put(ws, r, 4, float('%.4g' % (vals[1] - vals[0])), form=form)
                    if goal:
                        put(ws, r, len(vals) + 2 + two, goal)
                r += 2
            if r == 1:
                put(ws, 1, 1, '性能をまだ計算していません。')
            else:
                put(ws, r, 1, '赤い欄は、目標仕様から外れた値です。' if self.goals else '')
            widths(ws, [24] + [22] * len(self.versions) + [14, 16])
            ws.freeze_panes = 'B1'
        ws, r = None, 1

        def picture(file, title, w, h):
            nonlocal ws, r
            ws = ws or book.create_sheet('図')
            put(ws, r, 1, title, bold=True)
            img = Image(file)
            img.width, img.height = w, h
            ws.add_image(img, 'A%d' % (r + 1))
            r += int(h / 18) + 4
        if 'sections' in self.parts:
            for i, (a, b, _, _) in enumerate(self.pairs):
                picture(self.section_file(i), '断面図　%s → %s' % (self.title(a), self.title(b)), 900, 480)
        if 'trend' in self.parts:
            f = self.trend_file(10, 7)
            if f:
                picture(f, '性能の推移', 900, 630)
        book.save(path)

    # ------------------------------------------------------------ PowerPoint
    def powerpoint(self, template='', progress=lambda text: None):
        """新しい資料を作る。保存はしない。戻り値: スライドの枚数"""
        import ppt                              # LensViewerのもの
        progress('PowerPointを開いています…')
        pres = ppt.open_target(ppt.NEW, template)
        start, rgb = pres.Slides.Count, lambda c: int(c[4:6] + c[2:4] + c[:2], 16)

        def box(page, text, x, y, w, h, size):
            f = page.slide.Shapes.AddTextbox(1, x, y, w, h).TextFrame
            f.WordWrap = True
            f.TextRange.Text = text.replace('\n', '\r')
            f.TextRange.Font.Size = size

        def table(page, head, rows, wide, colors, top=None):
            """rows: 文字列の表。wide: 列幅の比。colors: {(行, 列): 色}"""
            top = page.top if top is None else top
            h = min(20.0, (page.top + page.height - top) / (len(rows) + 1))
            size = max(7, min(11, int(h / 1.55)))
            t = page.slide.Shapes.AddTable(len(rows) + 1, len(head), page.left, top, page.width, h * (len(rows) + 1)).Table
            t.ApplyStyle('{2D5ABB26-0587-4C30-8999-92F81FD0307C}')      # スタイルなし。色はセルごとに付ける
            for c, w in enumerate(wide):
                t.Columns(c + 1).Width = page.width * w / sum(wide)
            for r, row in enumerate([head] + rows):
                for c, v in enumerate(row):
                    s = t.Cell(r + 1, c + 1).Shape
                    f = s.TextFrame
                    f.MarginTop = f.MarginBottom = 1
                    f.MarginLeft = f.MarginRight = 3
                    f.VerticalAnchor = 3
                    if v:
                        f.TextRange.Text = v
                    f.TextRange.Font.Size = size
                    color = HEAD if r == 0 else colors.get((r - 1, c))
                    if color:
                        s.Fill.Solid()
                        s.Fill.ForeColor.RGB = rgb(color)
                    if r == 0:
                        f.TextRange.Font.Bold = True
            for r in range(len(rows) + 1):
                t.Rows(r + 1).Height = h
        cut = lambda t, n: t if len(t) <= n else t[:n - 1] + '…'
        for i, (a, b, d, text) in enumerate(self.pairs):
            progress('変更点を出力しています… %d / %d' % (i + 1, len(self.pairs)))
            with ppt.Page(pres, '%s　No.%d → No.%d' % (self.project, a['no'], b['no'])) as page:
                lines = ['前: %s' % self.title(a), '後: %s' % self.title(b), '変更点: ' + cut(text, 260)]
                lines += ['メモ: ' + cut(b['memo'].replace('\n', ' '), 160)] if b['memo'] else []
                lines += ['目標仕様: ' + self.goal_text(b)] if self.goals else []
                high = page.height * (0.36 if 'sections' in self.parts else 1)
                box(page, '\n'.join(lines), page.left, page.top, page.width, high, 13)
                if 'sections' in self.parts:
                    rest = page.height - high
                    w = min(page.width, rest * 900 / 480)
                    page.picture(self.section_file(i), page.left + (page.width - w) / 2, page.top + high, w, w * 480 / 900, '断面図 ' + text)
            if 'changes' in self.parts and d:
                rows = [('', [n, '', cut(x, 40), cut(y, 40), '', '', '', ''], {2, 3}) for n, x, y in d['system']] + self.surfaces(a, b, d)
                size, total = 20, len(rows)
                for p in range(0, min(total, 3 * size), size):
                    part = rows[p:p + size]
                    more = '（変更%d件のうち%d件。全体はExcel出力で確認できます）' % (total, 3 * size) if total > 3 * size else ''
                    with ppt.Page(pres, '面データの変更　No.%d → No.%d%s' % (a['no'], b['no'], more)) as page:
                        colors = {(r, c): dict(new=NEW, gone=GONE).get(k) or CHANGED for r, (k, row, m) in enumerate(part) for c in range(8) if k or c in m}
                        table(page, ['前', '後'] + lensdata.COLUMNS, [[cut(t, 42) for t in row] for _, row, _ in part], [9, 5, 17, 17, 20, 13, 27, 15], colors)
        if 'performance' in self.parts:
            two = len(self.versions) == 2
            for z, rows in self.performance():
                progress('性能を出力しています… ズーム %d' % z)
                for p in range(0, len(self.versions), 7):
                    V = self.versions[p:p + 7]
                    head = ['指標'] + ['No.%d' % v['no'] for v in V] + (['差'] if two else []) + (['目標'] if self.goals else [])
                    body, colors = [], {}
                    for r, (n, digits, vals, ok, goal) in enumerate(rows):
                        t = lambda v: '—' if v is None else '%.3f' % v if n.startswith('MTF') else lensdata.num(v, digits)
                        colors.update({(r, c + 1): BAD for c, k in enumerate(ok[p:p + 7]) if k is False})
                        diff = ['' if None in vals else '%+.4g' % (0 if lensdata.same(*vals, tol=1e-8) else vals[1] - vals[0])] if two else []
                        body.append([n] + [t(v) for v in vals[p:p + 7]] + diff + ([goal] if self.goals else []))
                    with ppt.Page(pres, '性能　ズーム %d%s' % (z, '（赤: 目標から外れた値）' if colors else '')) as page:
                        table(page, head, body, [26] + [14] * (len(head) - 1), colors)
        if 'trend' in self.parts:
            f = self.trend_file(11, 5.4)
            if f:
                with ppt.Page(pres, '性能の推移') as page:
                    k = min(page.width / 11, page.height / 5.4)
                    page.picture(f, page.left + (page.width - 11 * k) / 2, page.top, 11 * k, 5.4 * k, '性能の推移グラフ')
        return pres.Slides.Count - start
