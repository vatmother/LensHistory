"""LensHistory: レンズデータの変更履歴を自動で記録し、系統図・差分・性能を表示する。"""
import argparse
import difflib
import hashlib
import html
import json
import os
import sys
import tempfile
import threading
import time
import traceback

# conda環境を有効化せずに起動しても PyQt5 と sqlite3 のDLLが見つかるようにする
os.environ['PATH'] = os.path.join(sys.prefix, 'Library', 'bin') + os.pathsep + os.environ.get('PATH', '')

from PyQt5.QtCore import QAbstractTableModel, QItemSelectionModel, QModelIndex, QPointF, QRectF, Qt, QThread, QTimer, pyqtSignal
from PyQt5.QtGui import QBrush, QColor, QFont, QImage, QPainter, QPainterPath, QPen, QPolygonF
from PyQt5.QtWidgets import (
    QAbstractItemView, QAction, QApplication, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFileDialog, QFormLayout, QHBoxLayout, QHeaderView,
    QInputDialog, QLabel, QLineEdit, QListWidget, QListWidgetItem, QMainWindow, QMenu, QMessageBox, QPlainTextEdit, QProgressDialog, QPushButton, QRadioButton, QSplitter,
    QStyledItemDelegate, QTableView, QTableWidget, QTableWidgetItem, QTabWidget, QTextBrowser, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget)

import lensdata
import link
import report
import store as st
import targets
import trend

HERE = os.path.dirname(os.path.abspath(__file__))
INK, SUB, LINE = QColor('#191919'), QColor('#666666'), QColor('#d8d8d8')
LANES = ['#257de0', '#f47230', '#00b894', '#6a4ce2', '#f2a600', '#ec4647', '#008a17', '#ee7fac']
STATE_COLORS = {'採用': '#cdeccf', '候補': '#d5e6fb', '保留': '#fdeebf', '没': '#e4e4e4'}
GLASS, CHANGED = QColor('#d6e6f5'), QColor('#fbcdb0')
LANE_W, MAX_LANES = 14, 14
FILTER = 'レンズデータ (*.zos *.zmx *.seq)'
GRAPH, NO, THUMB, NAME, TIME, SUMMARY, MEMO, STATE, GOAL, EFL, FNO, TOTAL, DIST, MTF = range(14)
HEADS = ['系統', 'No.', '断面', 'ファイル', '更新日時', '元の版からの変更点', 'メモ', '状態', '目標', 'f', 'F', '全長', '歪曲 %', 'MTF']


def when(t):
    return time.strftime('%Y/%m/%d %H:%M', time.localtime(t))


def span(values, digits=4):
    """ズームで変わる値を「最小–最大」で書く。"""
    v = [x for x in values if x is not None]
    if not v:
        return ''
    a, b = lensdata.num(min(v), digits), lensdata.num(max(v), digits)
    return a if a == b else '%s–%s' % (a, b)


# ---------------------------------------------------------------------- 監視
class Watcher(QThread):
    """登録したフォルダーを数秒おきに調べ、変わったファイルを記録する。"""
    updated = pyqtSignal(list, bool)            # 新しい版, 画面の更新が必要か
    progress = pyqtSignal(int, int)
    failed = pyqtSignal(str)
    EVERY = 4

    def __init__(self, store):
        super().__init__()
        self.store = store
        self.wake, self.end = threading.Event(), False

    def run(self):
        while not self.end:
            shown = [time.time()]

            def progress(done, total):
                if time.time() - shown[0] > 0.7:
                    shown[0] = time.time()
                    self.progress.emit(done, total)
            try:
                new, changed, errors = self.store.scan(progress, lambda: self.end)
                if errors:
                    self.failed.emit('読めないファイルがあります: ' + errors[0])
                self.updated.emit(new, changed)
            except Exception as e:              # 監視は止めずに、次の回でやり直す
                traceback.print_exc()
                self.failed.emit('フォルダーの確認中にエラーが起きました: %s' % e)
            self.wake.wait(self.EVERY)
            self.wake.clear()

    def stop(self):
        self.end = True
        self.wake.set()
        self.wait()


# -------------------------------------------------------------------- 断面図
def paint_section(p, rect, parts, box, marked=()):
    """parts を rect に等倍で描く。box: 全体が入る範囲 (z0, z1, y)"""
    z0, z1, y = box
    k = min(rect.width() / max(z1 - z0, 1e-9), rect.height() / max(2 * y, 1e-9))
    ox, oy = rect.center().x() - k * (z0 + z1) / 2, rect.center().y()
    at = lambda pts: QPolygonF([QPointF(ox + k * z, oy - k * h) for z, h in pts])
    p.setRenderHint(QPainter.Antialiasing)
    p.setPen(QPen(LINE, 1, Qt.DashDotLine))
    p.drawLine(QPointF(ox + k * z0, oy), QPointF(ox + k * z1, oy))
    for kind, pts, i in parts:
        if len(pts) < 2:
            continue
        if kind == 'glass':
            p.setPen(QPen(INK, 1))
            p.setBrush(CHANGED if i in marked or i + 1 in marked else GLASS)
            p.drawPolygon(at(pts))
        elif kind == 'stop':
            p.setPen(QPen(INK, 2))
            for s, e in ((pts[-1], 1.3), (pts[0], 1.3)):
                p.drawPolyline(at([s, (s[0], s[1] * e)]))
        else:
            p.setPen(QPen(INK, 2 if kind == 'mirror' else 1))
            p.setBrush(Qt.NoBrush)
            p.drawPolyline(at(pts))


def bounds(parts):
    pts = [q for _, c, _ in parts for q in c]
    if not pts:
        return None
    return min(z for z, _ in pts), max(z for z, _ in pts), max(abs(y) for _, y in pts) * 1.05


class Sections(QWidget):
    """前と後の断面図を同じ縮尺で上下に並べる。"""

    def __init__(self):
        super().__init__()
        self.items = []                         # [(見出し, 断面図の線, 色を変える面)]

    def set(self, items):
        self.items = items
        self.update()

    def paintEvent(self, e):
        self.draw(QPainter(self), self.width(), self.height())

    def draw(self, p, width, height):
        full = QRectF(0, 0, width, height)
        p.fillRect(full, Qt.white)
        boxes = [bounds(parts) for _, parts, _ in self.items]
        have = [b for b in boxes if b]
        if not have:
            p.setPen(SUB)
            p.drawText(full, Qt.AlignCenter, '断面図を描けるデータがありません（.zos は「性能を計算」のあとに表示します）')
            return
        size = max(b[1] - b[0] for b in have), max(b[2] for b in have)
        h = height / len(self.items)
        for n, ((title, parts, marked), b) in enumerate(zip(self.items, boxes)):
            top = n * h
            p.setPen(INK)
            p.drawText(QRectF(10, top + 4, width - 20, 20), Qt.AlignLeft | Qt.AlignVCenter, title)
            if b:                               # 像面の位置をそろえる
                paint_section(p, QRectF(16, top + 26, width - 32, h - 34), parts, (b[1] - size[0], b[1], size[1]), marked)


# ---------------------------------------------------------------------- 一覧
class Model(QAbstractTableModel):
    def __init__(self, main):
        super().__init__()
        self.main, self.rows, self.index_of = main, [], {}
        self.perf, self.heads, self.freq, self.goals = {}, {}, None, {}

    def set(self, rows, perf, heads, freq, goals):
        """goals: {sha: targets.judge の結果}"""
        self.beginResetModel()
        self.rows, self.perf, self.heads, self.freq, self.goals = rows, perf, heads, freq, goals
        self.index_of = {r['v']['id']: i for i, r in enumerate(rows)}
        self.endResetModel()

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.rows)

    def columnCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(HEADS)

    def headerData(self, i, orient, role=Qt.DisplayRole):
        if orient == Qt.Horizontal and role == Qt.DisplayRole:
            return HEADS[i] + (' %g本' % self.freq if i == MTF and self.freq else '')
        if orient == Qt.Horizontal and role == Qt.ToolTipRole and i == MTF:
            return '像高とM・S方向の平均（ズームがあれば全ポジションの平均）。かっこ内は元の版との差'
        return None

    def mtf(self, sha):
        """一覧に出すMTF: 真ん中の空間周波数の平均"""
        v = [m['mtf'][len(m['mtf']) // 2]['mean'] for m in self.perf.get(sha, {}).values() if m.get('mtf')]
        v = [x for x in v if x is not None]
        return sum(v) / len(v) if v else None

    def text(self, r, c):
        v = r['v']
        if c == NO:
            return str(v['no'])
        if c == NAME:                               # 同じレンズの別ファイルは「名前.seq ＋ .zmx」と並べる
            base = os.path.splitext(v['name'])[0].lower()
            return ' ＋ '.join([v['name']] + sorted([os.path.splitext(q['name'])[1] if os.path.splitext(q['name'])[0].lower() == base else q['name']
                                             for q in v['copies'] if not q['name'].lower().endswith('.zos')], key=len))
        if c == TIME:
            return when(v['time'])
        if c == SUMMARY:
            return v['summary'] or ''
        if c == MEMO:
            return v['memo']
        if c == STATE:
            return v['state']
        if c == GOAL:
            ok, bad, unknown, rows = self.goals.get(v['sha']) or (0, 0, 0, ())
            return '' if not rows or not ok + bad else '%s %d/%d' % ('✗' if bad else '…' if unknown else '✓', ok, len(rows))
        if c < EFL:
            return ''
        m = [q for _, q in sorted(self.perf.get(v['sha'], {}).items())]
        if not m:
            busy = self.main.link.job and self.main.link.job['sha'] == v['sha']
            return ('計算中' if busy else '失敗' if v['sha'] in self.main.link.failed else '') if c == EFL else ''
        if c == MTF:
            a, p = self.mtf(v['sha']), self.main.by_id.get(v['parent'])
            b = self.mtf(p['sha']) if p else None
            return '' if a is None else '%.3f' % a + ('' if b is None else ' (%+.3f)' % (a - b))
        return span([q.get({EFL: 'efl', FNO: 'fno', TOTAL: 'total', DIST: 'dist'}[c]) for q in m], 5 if c in (EFL, TOTAL) else 3)

    def missed(self, v, c):
        """その列の指標が目標から外れているか"""
        key = {EFL: 'efl', FNO: 'fno', TOTAL: 'total', DIST: 'dist', MTF: 'mtf:%g:' % (self.freq or 0)}.get(c)
        g = self.goals.get(v['sha'])
        return bool(key and g) and any(ok is False and t['key'].startswith(key) for t, ok, _ in g[3])

    def data(self, index, role=Qt.DisplayRole):
        r, c = self.rows[index.row()], index.column()
        v = r['v']
        if role == Qt.DisplayRole:
            return self.text(r, c)
        if role == Qt.ToolTipRole:
            if c == NAME:
                here = self.heads.get(v['id'], [])
                return '\n'.join(here) if here else '今この内容のファイルはありません（記録した場所: %s）' % v['path']
            if c == GOAL and self.goals.get(v['sha']):
                return '\n'.join('%s %s: %s　%s' % ('✓' if ok else '✗' if ok is False else '…', targets.name(t), targets.limit_text(t),
                                                  span([x for _, x, _ in rows]) or '未計算') for t, ok, rows in self.goals[v['sha']][3])
            if c == GRAPH:
                return st.HOW[v['how']] + ('\n近い版がほかにもあります。右クリックの「元の版を確認…」で選べます' if v['doubt'] else '')
            return self.text(r, c) or None
        if role == Qt.FontRole and c == NAME and v['id'] in self.heads:
            f = QFont(self.main.font())
            f.setBold(True)
            return f
        if role == Qt.ForegroundRole and self.missed(v, c):
            return QBrush(QColor(trend.BAD))
        if role == Qt.BackgroundRole and c == GOAL and self.text(r, c)[:1] in ('✓', '✗'):
            return QBrush(QColor('#dff3e2' if self.text(r, c)[0] == '✓' else '#f7d9d7'))
        if role == Qt.ForegroundRole and (v['state'] == '没' or v['hidden']):
            return QBrush(SUB)
        if role == Qt.BackgroundRole and c == STATE and v['state']:
            return QBrush(QColor(STATE_COLORS[v['state']]))
        if role == Qt.TextAlignmentRole:
            return int((Qt.AlignRight if c in (NO, EFL, FNO, TOTAL, DIST, MTF) else Qt.AlignLeft) | Qt.AlignVCenter)
        return None


class Delegate(QStyledItemDelegate):
    """系統図と断面図の列を描く。"""

    def __init__(self, main):
        super().__init__()
        self.main = main
        self.parts = {}                         # {sha: (断面図の線, 範囲)}

    def section(self, sha):
        if sha not in self.parts:
            lens = self.main.store.lens(sha)
            if lens is None:
                return [], None                 # 後で計算されるかもしれないので覚えない
            parts = lensdata.section(lens)
            if len(self.parts) > 1500:
                self.parts.clear()
            self.parts[sha] = parts, bounds(parts)
        return self.parts[sha]

    def paint(self, p, option, index):
        c = index.column()
        if c not in (GRAPH, THUMB):
            return super().paint(p, option, index)
        super().paint(p, option, index)         # 選択色などの下地
        r = index.model().rows[index.row()]
        p.save()
        p.setClipRect(option.rect)
        if c == THUMB:
            parts, box = self.section(r['v']['sha'])
            if box:
                paint_section(p, QRectF(option.rect.adjusted(5, 4, -5, -4)), parts, box)
        else:
            self.graph(p, option.rect, r)
        p.restore()
        return None

    @staticmethod
    def graph(p, rect, r):
        p.setRenderHint(QPainter.Antialiasing)
        x = lambda k: rect.left() + 11 + LANE_W * min(k, MAX_LANES)
        mid, me = rect.center().y() + 0.5, r['lane']

        def line(a, b, y0, y1, k):
            path = QPainterPath(QPointF(a, y0))
            path.cubicTo(QPointF(a, (y0 + y1) / 2), QPointF(b, (y0 + y1) / 2), QPointF(b, y1))
            p.setPen(QPen(QColor(LANES[k % len(LANES)]), 2))
            p.setBrush(Qt.NoBrush)
            p.drawPath(path)
        for k, w in enumerate(r['before']):
            if w is None or k == me and r['tip']:
                continue
            if w == r['v']['id']:
                line(x(k), x(me), rect.top(), mid, k)
            else:
                line(x(k), x(k), rect.top(), rect.bottom() + 1, k)
        if r['parent']:
            line(x(me), x(me), mid, rect.bottom() + 1, me)
        color = QColor(LANES[me % len(LANES)])
        guess = r['v']['how'] in ('content', 'name')        # 推定でつないだ版は白抜き
        p.setPen(QPen(color, 2))
        p.setBrush(Qt.white if guess else color)
        p.drawEllipse(QPointF(x(me), mid), 5, 5)
        if r['v']['doubt']:                         # 元の版の確認が必要
            p.setPen(QColor(trend.BAD))
            f = QFont(p.font())
            f.setBold(True)
            p.setFont(f)
            p.drawText(QRectF(x(me) + 6, mid - 17, 12, 16), Qt.AlignCenter, '?')


# ---------------------------------------------------------------- ダイアログ
class FolderDialog(QDialog):
    """フォルダーの登録と、登録した内容の変更。now: 今の設定（変更のとき）"""
    def __init__(self, main, path, now=None):
        super().__init__(main)
        self.setWindowTitle('登録フォルダーの設定' if now else 'フォルダーを登録')
        self.store, self.path = main.store, path
        self.sub, self.pattern, self.count = QCheckBox('サブフォルダーも含める'), QLineEdit('*'), QLabel()
        self.sub.setChecked(bool(now['recursive']) if now else True)
        self.pattern.setText(now['pattern'] if now else '*')
        self.keep = now['exclude'] if now else []       # 最初に外しておくフォルダー
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(['記録するフォルダー', 'レンズファイル'])
        self.tree.setMinimumSize(520, 280)
        self.tree.header().setStretchLastSection(False)
        self.tree.header().setSectionResizeMode(0, QHeaderView.Stretch)
        self.tree.header().setSectionResizeMode(1, QHeaderView.ResizeToContents)
        self.tree.itemChanged.connect(self._checked)
        self.note = QLabel('チェックを外したフォルダーは、その中のフォルダーも含めて記録しません。\nあとから増えたフォルダーは記録します。')
        self.pattern.setToolTip('例: lens_*.seq   複数なら ; で区切ります')
        form = QFormLayout(self)
        form.addRow('フォルダー', QLabel(path))
        form.addRow('対象のファイル名', self.pattern)
        form.addRow('', self.sub)
        form.addRow('除外の設定', self.tree)
        form.addRow('', self.note)
        form.addRow('', self.count)
        self.box = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        self.box.button(QDialogButtonBox.Ok).setText('変更' if now else '登録')
        self.box.button(QDialogButtonBox.Cancel).setText('キャンセル')
        self.box.accepted.connect(self.accept)
        self.box.rejected.connect(self.reject)
        form.addRow(self.box)
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self.refresh)
        self.sub.toggled.connect(self.refresh)
        self.pattern.textChanged.connect(lambda: self.timer.start(400))
        self.refresh()

    def refresh(self):
        if self.tree.topLevelItemCount():
            self.keep = self.exclude()
        QApplication.setOverrideCursor(Qt.WaitCursor)
        end = time.time() + 5
        try:
            files = self.store.walk(self.path, self.sub.isChecked(), self.pattern.text(), lambda: time.time() > end)
        finally:
            QApplication.restoreOverrideCursor()
        self.partial = time.time() > end
        self.files = [os.path.relpath(os.path.dirname(f[0]), self.path) for f in files]
        self._fill()
        self._count()

    def _fill(self):
        """レンズファイルのあるフォルダーと、今除外しているフォルダーを木にする。"""
        self.tree.blockSignals(True)
        self.tree.clear()
        items, total = {}, {}
        for d in self.files:
            while d not in ('', '.'):
                total[d] = total.get(d, 0) + 1
                d = os.path.dirname(d)
        off = {st.key(os.path.join(self.path, e)) for e in self.keep}

        def item(d):
            if d not in items:
                up = os.path.dirname(d)
                parent = item(up) if up else self.tree.invisibleRootItem()
                items[d] = i = QTreeWidgetItem(parent, [os.path.basename(d), '%d個' % total.get(d, 0)])
                i.setData(0, Qt.UserRole, d)
                i.setTextAlignment(1, Qt.AlignRight | Qt.AlignVCenter)
                out = st.key(os.path.join(self.path, d)) in off or up and items[up].checkState(0) == Qt.Unchecked
                i.setCheckState(0, Qt.Unchecked if out else Qt.Checked)
            return items[d]
        have = {st.key(d) for d in total}
        for d in sorted(list(total) + [e for e in self.keep if st.key(e) not in have], key=str.lower):
            item(d)
        self.tree.expandAll()
        self.tree.blockSignals(False)
        for w in (self.tree, self.note):
            w.setVisible(self.sub.isChecked())
            self.layout().labelForField(w).setVisible(self.sub.isChecked()) if self.layout().labelForField(w) else None

    def _checked(self, i, column):
        """外すと中のフォルダーも外し、付けると上のフォルダーも付ける。"""
        self.tree.blockSignals(True)
        todo, state = [i], i.checkState(0)
        while todo:
            q = todo.pop()
            q.setCheckState(0, state)
            todo += [q.child(k) for k in range(q.childCount())]
        while state == Qt.Checked and i.parent():
            i = i.parent()
            i.setCheckState(0, state)
        self.tree.blockSignals(False)
        self._count()

    def exclude(self):
        """除外するフォルダー（登録するフォルダーから見たパス）。上のフォルダーを外していれば、その中は書かない。"""
        out, todo = [], [self.tree.invisibleRootItem()]
        while todo:
            q = todo.pop()
            for i in (q.child(k) for k in range(q.childCount())):
                if i.checkState(0) == Qt.Unchecked:
                    out.append(i.data(0, Qt.UserRole))
                else:
                    todo.append(i)
        return sorted(out, key=str.lower)

    def _count(self):
        off = self.exclude()
        n = sum(not any((d + os.sep).startswith(e + os.sep) for e in off) for d in self.files)
        self.count.setText('%d個%sのレンズファイルが対象になります。' % (n, '以上' if self.partial else '') + (
            '（除外 %d個）' % (len(self.files) - n) if n < len(self.files) else '') + (
            '\n数が多いので、最適化の途中経過やモンテカルロのログが\n混ざっていないか確認してください。ファイル名かフォルダーで絞り込めます。' if n > 300 else ''))


class ConditionDialog(QDialog):
    def __init__(self, main):
        super().__init__(main)
        self.setWindowTitle('性能の計算条件')
        c = main.link.conditions
        self.freq, self.sampling, self.mtf = QLineEdit(', '.join('%g' % f for f in c['freqs'])), QComboBox(), QCheckBox('MTFも計算する')
        self.auto = QCheckBox('新しい版を見つけたら自動で計算する（OpticStudioを1つ使います）')
        self.sampling.addItems(['64x64', '128x128', '256x256', '512x512'])
        self.sampling.setCurrentText(c['sampling'][2:])
        self.mtf.setChecked(c['mtf'])
        self.auto.setChecked(main.store.get('auto', False))
        form = QFormLayout(self)
        form.addRow('空間周波数 (本/mm)', self.freq)
        form.addRow('サンプリング', self.sampling)
        form.addRow('', self.mtf)
        form.addRow('', self.auto)
        form.addRow(QLabel('すべての版を同じ条件で比べます。周波数かサンプリングを変えると、\n一覧には新しい条件で計算した値だけが出ます。'))
        box = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        box.button(QDialogButtonBox.Cancel).setText('キャンセル')
        box.accepted.connect(self.check)
        box.rejected.connect(self.reject)
        form.addRow(box)

    def check(self):
        try:
            f = [float(t) for t in self.freq.text().replace('、', ',').replace('，', ',').split(',') if t.strip()]
        except ValueError:
            f = []
        if not 1 <= len(f) <= 6 or not all(0 < x < 1e5 for x in f):
            QMessageBox.warning(self, '入力エラー', '空間周波数は正の数をカンマ区切りで1〜6個入力してください（例: 10, 30, 50）。')
            return
        self.value = dict(freqs=f, sampling='S_' + self.sampling.currentText(), mtf=self.mtf.isChecked())
        self.accept()


class ParentDialog(QDialog):
    """元の版を候補から選ぶ。番号を直接入れてもよい。"""

    def __init__(self, main, v):
        super().__init__(main)
        self.setWindowTitle('No.%d の元の版を確認' % v['no'])
        self.resize(860, 360)
        self.main, self.value = main, None
        near = main.store.rank(v['project'], v['sha'], v['name'], v['time'], before=v['id'])[:8]
        ids = [i for _, _, i in near]
        ids += [v['parent']] if v['parent'] and v['parent'] not in ids else []
        self.table = QTableWidget(len(ids), 5)
        self.table.setHorizontalHeaderLabels(['No.', 'ファイル', '更新日時', '面データの違い', 'この版からの変更点'])
        self.table.verticalHeader().hide()
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.no = QLineEdit()
        self.no.setPlaceholderText('一覧にないときは番号を入力（空欄なら系統の始まり）')
        score = {i: d for _, d, i in near}
        for r, i in enumerate(ids):
            q = main.by_id[i]
            old, lens = (main.store.lens(m['sha']) for m in main.store.match(q, v))
            text = lensdata.summarize(lensdata.diff(old, lens), old, lens) if old and lens else '—'
            for c, t in enumerate((str(q['no']) + ('（今の設定）' if i == v['parent'] else ''), q['name'], when(q['time']),
                                   '%.3f %%' % (100 * score[i]) if i in score else '—', text)):
                self.table.setItem(r, c, QTableWidgetItem(t))
        self.table.itemSelectionChanged.connect(lambda: self.no.setText(self.table.item(self.table.currentRow(), 0).text().split('（')[0]))
        self.table.resizeColumnsToContents()
        self.table.horizontalHeader().setStretchLastSection(True)
        if v['parent'] in ids:
            self.table.selectRow(ids.index(v['parent']))
        box = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        box.button(QDialogButtonBox.Ok).setText('この版を元の版にする')
        box.button(QDialogButtonBox.Cancel).setText('キャンセル')
        box.accepted.connect(self.check)
        box.rejected.connect(self.reject)
        lay = QVBoxLayout(self)
        lay.addWidget(QLabel('面データの近い順です。選んで確定すると、推定ではなく手動の指定になります。'))
        lay.addWidget(self.table)
        lay.addWidget(self.no)
        lay.addWidget(box)

    def check(self):
        t = self.no.text().strip().lower().replace('no.', '')
        hit = [q['id'] for q in self.main.by_id.values() if str(q['no']) == t]
        if t and not hit:
            QMessageBox.warning(self, '元の版を確認', 'No.%s はこのテーマにありません。' % t)
            return
        self.value = hit[0] if hit else None
        self.accept()


class GoalDialog(QDialog):
    def __init__(self, main):
        super().__init__(main)
        self.setWindowTitle('目標仕様')
        self.resize(640, 380)
        self.items = targets.catalog(main.link.conditions['freqs'])
        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(['指標', 'ズーム', '下限', '上限'])
        self.table.setColumnWidth(0, 230)
        self.table.verticalHeader().hide()
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        for t in main.goal_list():
            self.add(t)
        if not self.table.rowCount():
            self.add()
        plus, minus = QPushButton('行を追加'), QPushButton('選んだ行を削除')
        plus.clicked.connect(lambda: self.add())
        minus.clicked.connect(lambda: self.table.removeRow(self.table.currentRow()))
        box = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        box.button(QDialogButtonBox.Cancel).setText('キャンセル')
        box.accepted.connect(self.check)
        box.rejected.connect(self.reject)
        row = QHBoxLayout()
        row.addWidget(plus)
        row.addWidget(minus)
        row.addStretch(1)
        lay = QVBoxLayout(self)
        lay.addWidget(QLabel('下限と上限は、片方だけでも構いません。「性能を計算」した版について、達成しているかを一覧に出します。\n'
                             '長さはレンズデータの単位のまま比べます。'))
        lay.addWidget(self.table)
        lay.addLayout(row)
        lay.addWidget(box)

    def add(self, t=None):
        t = t or dict(key='total', zoom=0, min=None, max=None)
        r = self.table.rowCount()
        self.table.insertRow(r)
        key, zoom = QComboBox(), QComboBox()
        for k, n, _ in self.items:
            key.addItem(n, k)
        if key.findData(t['key']) < 0:          # 計算条件を変えて、なくなった空間周波数
            key.addItem(targets.label(t['key']) + '（今の計算条件にありません）', t['key'])
        key.setCurrentIndex(key.findData(t['key']))
        for z in range(max(10, t['zoom']) + 1):
            zoom.addItem('%d' % z if z else 'すべて', z)
        zoom.setCurrentIndex(t['zoom'])
        self.table.setCellWidget(r, 0, key)
        self.table.setCellWidget(r, 1, zoom)
        for c, k in ((2, 'min'), (3, 'max')):
            self.table.setItem(r, c, QTableWidgetItem('' if t[k] is None else '%.10g' % t[k]))

    def check(self):
        self.setFocus()                         # 入力中のセルを確定する
        out = []
        for r in range(self.table.rowCount()):
            v = []
            for c in (2, 3):
                t = (self.table.item(r, c).text() if self.table.item(r, c) else '').strip()
                try:
                    v.append(float(t) if t else None)
                except ValueError:
                    v.append(float('nan'))
            name = self.table.cellWidget(r, 0).currentText()
            if any(x is not None and not abs(x) < float('inf') for x in v) or None not in v and v[0] > v[1]:
                QMessageBox.warning(self, '入力エラー', '「%s」の下限と上限を確認してください。' % name)
                return
            if v != [None, None]:
                out.append(dict(key=self.table.cellWidget(r, 0).currentData(), zoom=self.table.cellWidget(r, 1).currentData(), min=v[0], max=v[1]))
        self.value = out
        self.accept()


class TrendWindow(QMainWindow):
    """性能の推移。点をクリックすると、一覧でその版を選ぶ。"""
    LIMIT = 80

    def __init__(self, main):
        super().__init__(main)
        import plots  # noqa: F401  日本語フォントの設定
        from matplotlib.backends.backend_qt5agg import FigureCanvasQTAgg
        from matplotlib.figure import Figure
        self.main, self.versions, self.state = main, [], None
        self.setWindowTitle('性能の推移')
        self.resize(1000, 720)
        self.fig = Figure(facecolor='white')
        self.canvas = FigureCanvasQTAgg(self.fig)
        self.canvas.mpl_connect('motion_notify_event', self.hover)
        self.canvas.mpl_connect('figure_leave_event', lambda e: self.hover(None))
        self.canvas.mpl_connect('button_press_event', self.click)
        self.canvas.mpl_connect('resize_event', lambda e: self.timer.start(120))
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self.draw)
        self.scope = QComboBox()
        self.scope.addItems(['選んだ版までの系統', '一覧に出ている版（日時順）'])
        self.scope.currentIndexChanged.connect(lambda _: self.refresh())
        self.items = QListWidget()
        self.items.itemChanged.connect(lambda _: self.picked())
        self.note = QLabel()
        self.note.setWordWrap(True)
        self.calc = QPushButton('未計算の版を計算')
        self.calc.clicked.connect(self.calculate)
        self.tip = QLabel()
        self.tip.setWordWrap(True)
        self.tip.setAlignment(Qt.AlignTop)
        left = QWidget()
        v = QVBoxLayout(left)
        for w in (QLabel('横軸に並べる版'), self.scope, QLabel('指標'), self.items, self.note, self.calc, self.tip):
            v.addWidget(w)
        v.setStretchFactor(self.items, 1)
        v.setStretchFactor(self.tip, 1)
        s = QSplitter()
        s.addWidget(left)
        s.addWidget(self.canvas)
        s.setSizes([230, 770])
        self.setCentralWidget(s)
        self.freqs, self.axes, self.lines = None, [], []

    def fill(self, freqs):
        """指標の一覧を、今の空間周波数で作り直す。"""
        on = self.main.store.get('trend') or trend.DEFAULT + ['mtf:%g:mean' % freqs[len(freqs) // 2]]
        self.freqs = freqs
        self.items.blockSignals(True)
        self.items.clear()
        for k, n, _ in targets.catalog(freqs):
            i = QListWidgetItem(n)
            i.setData(Qt.UserRole, k)
            i.setFlags(Qt.ItemIsEnabled | Qt.ItemIsUserCheckable)
            i.setCheckState(Qt.Checked if k in on else Qt.Unchecked)
            self.items.addItem(i)
        self.items.blockSignals(False)

    def keys(self):
        return [self.items.item(i).data(Qt.UserRole) for i in range(self.items.count()) if self.items.item(i).checkState() == Qt.Checked]

    def picked(self):
        self.main.store.set('trend', self.keys())
        self.refresh()

    def refresh(self):
        if not self.isVisible():
            return
        m = self.main
        freqs = m.link.conditions['freqs']
        if freqs != self.freqs:
            self.fill(freqs)
        if self.scope.currentIndex() == 0:
            s = m.selected()
            vs = [m.by_id[i] for i in m.store.ancestors(s[0]) if i in m.by_id][::-1] if s else []
        else:
            vs = sorted((r['v'] for r in m.model.rows), key=lambda v: (v['time'], v['id']))
        cut = len(vs) - self.LIMIT
        self.versions = vs[-self.LIMIT:]
        left = [v for v in self.versions if v['sha'] not in m.model.perf]
        self.note.setText('%d個の版' % len(self.versions) + ('（新しい%d個だけを表示）' % self.LIMIT if cut > 0 else '') + ('\n未計算: %d個' % len(left) if left else ''))
        self.calc.setEnabled(bool(left))
        state = json.dumps([[v['id'] for v in self.versions], [m.model.perf.get(v['sha']) for v in self.versions], self.keys(), m.goal_list()])
        if state != self.state:                 # 変わったときだけ描き直す
            self.state = state
            self.draw()

    def draw(self):
        w, h = self.fig.get_size_inches()
        if self.freqs is None or w < 2 or h < 1.5:
            return
        self.axes = trend.draw(self.fig, self.versions, self.main.model.perf, self.keys(), self.freqs, self.main.goal_list())
        self.lines = [a.axvline(0, color=trend.SUB, lw=0.8, visible=False, zorder=1) for a, _ in self.axes]
        self.tip.setText('')
        self.canvas.draw_idle()

    def at(self, e):
        if e is None or e.xdata is None or not self.axes:
            return None
        i = int(round(e.xdata))
        return i if 0 <= i < len(self.versions) else None

    def hover(self, e):
        i = self.at(e)
        for l in self.lines:
            l.set_visible(i is not None)
            if i is not None:
                l.set_xdata([i, i])
        if i is not None:
            v = self.versions[i]
            p = self.main.model.perf.get(v['sha'], {})
            t = ['<b>No.%d %s</b>' % (v['no'], html.escape(v['name'])), html.escape(v['summary'] or ''), html.escape(v['memo'])]
            for _, k in self.axes:
                x = [targets.value(p[z], k, self.freqs) for z in sorted(p)]
                t.append('%s: %s' % (targets.label(k), ' / '.join('—' if q is None else lensdata.num(q, 5) for q in x) or '未計算'))
            self.tip.setText('<br>'.join(q for q in t if q))
        self.canvas.draw_idle()

    def click(self, e):
        i = self.at(e)
        if i is not None:
            self.main.select([self.versions[i]['id']])

    def calculate(self):
        self.main.calculate([v['id'] for v in self.versions if v['sha'] not in self.main.model.perf])


class ReportDialog(QDialog):
    PARTS = [('changes', '面データの変更'), ('sections', '断面図'), ('performance', '性能の表'), ('trend', '推移グラフ')]

    def __init__(self, main, versions):
        super().__init__(main)
        import ppt
        self.setWindowTitle('報告書')
        self.main, self.versions = main, versions
        saved = main.store.get('report', {})
        self.excel, self.power = QRadioButton('Excel（ファイルに保存）'), QRadioButton('PowerPoint（新しい資料を開く）')
        (self.power if saved.get('power') else self.excel).setChecked(True)
        self.checks = {}
        form = QFormLayout(self)
        names = ['No.%d' % v['no'] for v in versions]
        form.addRow('比べる版（古い順）', QLabel(' → '.join(names if len(names) < 9 else names[:4] + ['…'] + names[-3:])))
        row = QHBoxLayout()
        row.addWidget(self.excel)
        row.addWidget(self.power)
        form.addRow('出力先', row)
        row = QHBoxLayout()
        for k, n in self.PARTS:
            self.checks[k] = QCheckBox(n)
            self.checks[k].setChecked(k in saved.get('parts', [q for q, _ in self.PARTS]))
            row.addWidget(self.checks[k])
        form.addRow('内容', row)
        self.template = QComboBox()
        self.template.addItem('標準（白紙）', '')
        for p in dict.fromkeys(self.recent() + ppt.templates()):
            self.template.addItem(os.path.basename(p), p)
        self.template.setCurrentIndex(max(0, self.template.findData(saved.get('template', ''))))
        pick = QPushButton('ファイルを選択…')
        pick.clicked.connect(self.pick)
        row = QHBoxLayout()
        row.addWidget(self.template, 1)
        row.addWidget(pick)
        self.design = QWidget()
        self.design.setLayout(row)
        row.setContentsMargins(0, 0, 0, 0)
        form.addRow('テンプレート', self.design)
        self.power.toggled.connect(self.design.setEnabled)
        self.design.setEnabled(self.power.isChecked())
        c = main.link.conditions
        left = [v['no'] for v in versions if not link.Link.complete(main.model.perf.get(v['sha']), c)]
        self.info = QLabel(('性能の計算が終わっていない版: %s\n先に「性能を計算」を実行すると、報告書に含まれます。' % ', '.join('No.%d' % n for n in left[:10])) if left else
                           '隣り合う版どうしの変更点をまとめます。断面図は、下のタブで選んでいるズームで描きます。')
        form.addRow(self.info)
        box = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        box.button(QDialogButtonBox.Ok).setText('出力')
        box.button(QDialogButtonBox.Cancel).setText('閉じる')
        box.accepted.connect(self.run)
        box.rejected.connect(self.reject)
        form.addRow(box)

    @staticmethod
    def recent():
        """LensViewerで最近使ったテンプレート"""
        try:
            import lens_viewer
            with open(lens_viewer.SETTINGS, encoding='utf-8') as f:
                return [p for p in json.load(f).get('export', {}).get('recent', []) if os.path.isfile(p)]
        except (OSError, ValueError):
            return []

    def pick(self):
        p, _ = QFileDialog.getOpenFileName(self, 'テンプレート', '', 'テンプレート、テーマ、PowerPoint (*.potx *.potm *.pot *.thmx *.pptx *.pptm *.ppt)')
        if p:
            p = os.path.normpath(p)
            if self.template.findData(p) < 0:
                self.template.addItem(os.path.basename(p), p)
            self.template.setCurrentIndex(self.template.findData(p))

    def render(self, a, b, path):
        """断面図を画像にする。"""
        s = Sections()
        s.items = self.main.section_items(a, b, max(0, self.main.zoom.currentIndex()))
        img = QImage(1800, 960, QImage.Format_RGB32)
        p = QPainter(img)
        p.scale(2, 2)
        p.setFont(self.main.font())
        s.draw(p, 900, 480)
        p.end()
        img.save(path)

    def run(self):
        m, power = self.main, self.power.isChecked()
        parts = [k for k, c in self.checks.items() if c.isChecked()]
        m.store.set('report', dict(power=power, parts=parts, template=self.template.currentData()))
        project = m.projects.currentItem().data(Qt.UserRole + 1)
        path = ''
        if not power:
            name = re_safe('%s_No%d-No%d.xlsx' % (project, self.versions[0]['no'], self.versions[-1]['no']))
            path, _ = QFileDialog.getSaveFileName(self, '報告書を保存', os.path.join(m.store.get('report_dir', ''), name), 'Excel (*.xlsx)')
            if not path:
                return
            path = os.path.normpath(path)
            m.store.set('report_dir', os.path.dirname(path))
        QApplication.setOverrideCursor(Qt.WaitCursor)
        error = n = None

        def progress(text):
            self.info.setText(text)
            self.info.repaint()
        try:
            with tempfile.TemporaryDirectory() as folder:
                r = report.Report(m.store, project, self.versions, m.model.perf, m.link.conditions, m.goal_list(), parts, self.render, folder)
                if power:
                    n = r.powerpoint(self.template.currentData(), progress)
                else:
                    progress('Excelに出力しています…')
                    r.excel(path)
        except PermissionError:
            error = 'ファイルに書き込めません。Excelで開いているときは、閉じてからやり直してください。\n' + path
        except Exception as e:                  # PowerPointの操作は、失敗のしかたが多様なのでまとめて受ける
            traceback.print_exc()
            error = '%s%s' % (e, '\n\nPowerPointで文字の入力中やダイアログの表示中なら、終えてからやり直してください。' if power else '')
        finally:
            QApplication.restoreOverrideCursor()
        if error:
            self.info.setText('出力できませんでした。')
            QMessageBox.critical(self, '出力できませんでした', error)
        elif power:
            self.info.setText('%d枚のスライドを出力しました。まだ保存されていません。PowerPointで確認して保存してください。' % n)
        else:
            self.info.setText('保存しました: ' + path)
            os.startfile(path)


def re_safe(name):
    return ''.join('_' if c in '\\/:*?"<>|' else c for c in name)


# -------------------------------------------------------------------- 本体
class MainWindow(QMainWindow):
    def __init__(self, library):
        super().__init__()
        self.store = st.Store(library)
        self.store.clear_session()
        self.link = link.Link(self.store)
        self.link.changed.connect(lambda: self.lazy.start(150))
        self.link.message.connect(lambda t: self.statusBar().showMessage(t, 15000))
        self.pid, self.by_id, self.memo_of, self.selecting = None, {}, None, False
        self.goals, self.trend = {}, None
        self.setWindowTitle('LensHistory')
        self.setAcceptDrops(True)
        self.resize(1500, 900)
        self.lazy = QTimer(self)                # 続けて来る更新をまとめる
        self.lazy.setSingleShot(True)
        self.lazy.timeout.connect(self.reload)
        self.memo_timer = QTimer(self)
        self.memo_timer.setSingleShot(True)
        self.memo_timer.timeout.connect(self.save_memo)
        self._build()
        self.load_projects(self.store.get('project'))
        self.watcher = Watcher(self.store)
        self.watcher.updated.connect(self._scanned)
        self.watcher.progress.connect(lambda a, b: self._importing(a, b))
        self.watcher.failed.connect(lambda t: self.statusBar().showMessage(t, 15000))
        self.watcher.start()

    # -------------------------------------------------------------- 画面
    def _build(self):
        bar = self.addToolBar('操作')
        bar.setObjectName('main')
        bar.setMovable(False)

        def act(text, f, tip=''):
            a = QAction(text, self)
            a.triggered.connect(lambda: f())
            a.setToolTip(tip or text)
            bar.addAction(a)
            return a
        act('フォルダーを登録…', self.add_folder, 'フォルダーの中のレンズデータを自動で記録します')
        act('ファイルを追加…', self.add_files)
        act('ファイルを照合…', self.identify, '手元のファイルが、どの版と同じか（近いか）を調べます')
        bar.addSeparator()
        self.a_view = act('LensViewerで開く', lambda: self.view(False), '選んだ版をLensViewerで開きます（行のダブルクリックでも開きます）')
        self.a_compare = act('LensViewerで比較', lambda: self.view(True), '2〜8個の版を選んで、図を並べて比べます')
        self.a_calc = act('性能を計算', self.calculate, '選んだ版の近軸量・収差・MTFをOpticStudioで計算し、一覧に記録します')
        self.a_stop = act('計算を中止', self.link.cancel)
        act('計算条件…', self.conditions)
        bar.addSeparator()
        act('目標仕様…', self.edit_goals, 'このテーマの目標仕様を決めて、達成しているかを一覧に出します')
        act('推移グラフ', self.show_trend, '性能が版ごとにどう変わったかをグラフで見ます')
        self.a_report = act('報告書…', self.make_report, '選んだ版の変更点と性能を、ExcelかPowerPointに出力します')

        self.projects = QListWidget()
        self.projects.currentItemChanged.connect(self._project_changed)
        self.projects.setContextMenuPolicy(Qt.CustomContextMenu)
        self.projects.customContextMenuRequested.connect(self._project_menu)
        new = QPushButton('新しいテーマ…')
        new.clicked.connect(self.new_project)
        self.folders = QListWidget()
        self.folders.setContextMenuPolicy(Qt.CustomContextMenu)
        self.folders.customContextMenuRequested.connect(self._folder_menu)
        self.folders.itemDoubleClicked.connect(lambda i: self.edit_folder(i.data(Qt.UserRole)))
        self.folders.setMaximumHeight(170)
        left = QWidget()
        v = QVBoxLayout(left)
        v.setContentsMargins(6, 6, 0, 6)
        for w in (QLabel('設計テーマ'), self.projects, new, QLabel('監視中のフォルダー'), self.folders):
            v.addWidget(w)

        self.search = QLineEdit()
        self.search.setPlaceholderText('検索: ファイル名・メモ・変更点・硝材・No.（空白で区切ると、すべてを含む版）')
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(lambda: self.lazy.start(250))
        self.state_filter = QComboBox()
        self.state_filter.addItems(['すべての状態'] + st.STATES[1:] + ['没以外', '目標を満たす', '元の版が要確認'])
        self.state_filter.currentIndexChanged.connect(lambda _: self.reload())
        self.show_hidden = QCheckBox('隠した版も表示')
        self.show_hidden.toggled.connect(lambda _: self.reload())
        top = QHBoxLayout()
        for w in (self.search, self.state_filter, self.show_hidden):
            top.addWidget(w)
        self.model, self.table = Model(self), QTableView()
        self.table.setModel(self.model)
        self.delegate = Delegate(self)
        self.table.setItemDelegate(self.delegate)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.table.setShowGrid(False)
        self.table.setAlternatingRowColors(False)
        self.table.setWordWrap(True)
        self.table.setTextElideMode(Qt.ElideMiddle)      # 末尾の番号だけが違うファイル名を見分けられるようにする
        self.table.verticalHeader().hide()
        self.table.verticalHeader().setDefaultSectionSize(46)
        self.table.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
        self.table.setHorizontalScrollMode(QAbstractItemView.ScrollPerPixel)
        self.table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._menu)
        self.table.doubleClicked.connect(lambda _: self.view(False))
        self.table.selectionModel().selectionChanged.connect(lambda *_: self._selected())
        for i, w in enumerate((60, 40, 112, 165, 108, 225, 105, 44, 52, 84, 56, 84, 54, 100)):
            self.table.setColumnWidth(i, w)
        self.empty = QLabel()
        self.empty.setAlignment(Qt.AlignCenter)
        self.empty.setWordWrap(True)
        middle = QWidget()
        v = QVBoxLayout(middle)
        v.setContentsMargins(6, 6, 6, 0)
        v.addLayout(top)
        v.addWidget(self.empty)
        v.addWidget(self.table)

        self.info = QLabel()
        self.info.setWordWrap(True)
        self.info.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.info.setAlignment(Qt.AlignTop)
        self.state = QComboBox()
        self.state.addItems(['（状態なし）'] + st.STATES[1:])
        self.state.activated.connect(self._state_changed)
        self.memo = QPlainTextEdit()
        self.memo.setPlaceholderText('メモ（設計の狙い、変更の理由など）。自動で保存します')
        self.memo.textChanged.connect(lambda: self.selecting or self.memo_timer.start(600))
        side = QWidget()
        v = QVBoxLayout(side)
        v.setContentsMargins(6, 0, 0, 6)
        v.addWidget(self.info)
        v.addWidget(self.state)
        v.addWidget(self.memo, 1)

        self.pair_label = QLabel()
        self.only = QCheckBox('変更のある面だけ')
        self.only.setChecked(True)
        self.only.toggled.connect(lambda _: self._show_tab())
        head = QHBoxLayout()
        head.addWidget(self.pair_label, 1)
        head.addWidget(self.only)
        self.surface_view, self.perf_view, self.text_view, self.sections = QTextBrowser(), QTextBrowser(), QTextBrowser(), Sections()
        self.zoom = QComboBox()
        self.zoom.currentIndexChanged.connect(lambda _: self._show_tab())
        page = QWidget()
        v = QVBoxLayout(page)
        v.setContentsMargins(0, 0, 0, 0)
        v.addWidget(self.zoom)
        v.addWidget(self.sections, 1)
        self.tabs = QTabWidget()
        for w, t in ((self.surface_view, '変更点'), (page, '断面図'), (self.perf_view, '性能'), (self.text_view, 'テキスト差分')):
            self.tabs.addTab(w, t)
        self.tabs.currentChanged.connect(lambda _: self._show_tab())
        detail = QWidget()
        v = QVBoxLayout(detail)
        v.setContentsMargins(0, 0, 6, 6)
        v.addLayout(head)
        v.addWidget(self.tabs, 1)
        bottom = QSplitter()
        bottom.addWidget(side)
        bottom.addWidget(detail)
        bottom.setSizes([330, 1000])
        right = QSplitter(Qt.Vertical)
        right.addWidget(middle)
        right.addWidget(bottom)
        right.setSizes([520, 340])
        whole = QSplitter()
        whole.addWidget(left)
        whole.addWidget(right)
        whole.setSizes([180, 1320])
        whole.setStretchFactor(1, 1)
        self.setCentralWidget(whole)
        self.statusBar().showMessage('')
        self.progress = QLabel()
        self.statusBar().addPermanentWidget(self.progress)

    # ------------------------------------------------------------ テーマ
    def load_projects(self, want=None):
        self.projects.blockSignals(True)
        self.projects.clear()
        for p in self.store.projects():
            i = QListWidgetItem('%s（%d）' % (p['name'], p['count']))
            i.setData(Qt.UserRole, p['id'])
            i.setData(Qt.UserRole + 1, p['name'])
            self.projects.addItem(i)
            if p['id'] == want:
                self.projects.setCurrentItem(i)
        if self.projects.currentRow() < 0 and self.projects.count():
            self.projects.setCurrentRow(0)
        self.projects.blockSignals(False)
        i = self.projects.currentItem()
        pid = i.data(Qt.UserRole) if i else None
        if pid != self.pid:
            self._project_changed()
        else:
            self.reload()

    def _project_changed(self, *_):
        self.save_memo()
        i = self.projects.currentItem()
        self.pid = i.data(Qt.UserRole) if i else None
        self.store.set('project', self.pid)
        self.table.clearSelection()
        self.reload()
        if self.model.rows:
            self.table.selectRow(0)
            self.table.scrollToTop()

    def new_project(self, name=''):
        name, ok = QInputDialog.getText(self, '新しいテーマ', '設計テーマの名前（例: 80-60 F2 ズーム）:', text=name or '')
        if ok and name.strip():
            self.load_projects(self.store.add_project(name.strip()))
            return True
        return False

    def _project_menu(self, pos):
        i = self.projects.itemAt(pos)
        if not i:
            return
        pid, name = i.data(Qt.UserRole), i.data(Qt.UserRole + 1)
        m = QMenu(self)
        rename, again, delete = m.addAction('名前を変更…'), m.addAction('系統を推定し直す'), m.addAction('テーマを削除…')
        a = m.exec_(self.projects.viewport().mapToGlobal(pos))
        if a is rename:
            new, ok = QInputDialog.getText(self, '名前を変更', '設計テーマの名前:', text=name)
            if ok and new.strip():
                self.store.rename_project(pid, new.strip())
                self.load_projects(self.pid)
        elif a is again:
            self.reguess(pid)
        elif a is delete:
            n = next(p['count'] for p in self.store.projects() if p['id'] == pid)
            if QMessageBox.warning(self, 'テーマを削除', '「%s」に記録した%d個の版とメモをすべて削除します。元に戻せません。\n'
                                   'フォルダーにあるレンズファイルは消えません。\n\n削除しますか？' % (name, n),
                                   QMessageBox.Yes | QMessageBox.No, QMessageBox.No) == QMessageBox.Yes:
                self.store.delete_project(pid)
                self.load_projects(self.pid)

    def _folder_menu(self, pos):
        i = self.folders.itemAt(pos)
        if not i:
            return
        m = QMenu(self)
        change, opened, removed = m.addAction('設定を変更（除外するフォルダーなど）…'), m.addAction('エクスプローラーで開く'), m.addAction('監視をやめる（記録した版は残します）')
        a = m.exec_(self.folders.viewport().mapToGlobal(pos))
        if a is change:
            self.edit_folder(i.data(Qt.UserRole))
        elif a is opened:
            try:
                os.startfile(i.toolTip().splitlines()[0])
            except OSError as e:
                self.statusBar().showMessage('開けません: %s' % e, 8000)
        elif a is removed:
            self.store.remove_folder(i.data(Qt.UserRole))
            self.reload()

    def need_project(self, name=''):
        return self.pid is not None or self.new_project(name)

    def add_folder(self, path=''):
        path = path or QFileDialog.getExistingDirectory(self, 'レンズデータのあるフォルダーを選ぶ', self.store.get('last_dir', ''))
        if not path or not self.need_project(os.path.basename(path.rstrip('\\/'))):
            return
        path = os.path.normpath(path)
        self.store.set('last_dir', path)
        same = [f['id'] for f in self.store.folders(self.pid) if st.key(f['path']) == st.key(path)]
        if same:                                    # 登録済みなら、二重に登録せず設定を変える
            return self.edit_folder(same[0])
        d = FolderDialog(self, path)
        if d.exec_() == QDialog.Accepted:
            self.store.add_folder(self.pid, path, d.sub.isChecked(), d.pattern.text().strip(), d.exclude())
            self.reload()
            self.watcher.wake.set()

    def edit_folder(self, fid):
        f = [f for f in self.store.folders() if f['id'] == fid][0]
        d = FolderDialog(self, f['path'], f)
        if d.exec_() != QDialog.Accepted:
            return
        left = self.store.update_folder(fid, d.sub.isChecked(), d.pattern.text().strip(), d.exclude())
        if left and QMessageBox.question(self, '登録フォルダーの設定', '対象から外したファイルだけの版が%d個、すでに記録されています。\n一覧から隠しますか？\n\n'
                                         '記録は消えません。「隠した版も表示」でいつでも見られます。\n（メモか状態を付けた版は、この数に含めず、そのまま残します）' % len(left)) == QMessageBox.Yes:
            for v in left:
                self.store.update(v, hidden=1)
        self.reload()
        self.watcher.wake.set()

    def pick_files(self, title):
        p, _ = QFileDialog.getOpenFileNames(self, title, self.store.get('last_dir', ''), FILTER)
        if p:
            self.store.set('last_dir', os.path.dirname(p[0]))
        return [os.path.normpath(q) for q in p]

    def add_files(self, paths=None):
        paths = paths or self.pick_files('履歴に加えるレンズデータ（複数選択可）')
        if not paths or not self.need_project(os.path.splitext(os.path.basename(paths[0]))[0]):
            return
        last = None
        paths = {st.zmx_of(p) if p.lower().endswith('.zos') and os.path.isfile(st.zmx_of(p)) else p for p in paths}      # .zmx があれば .zos は見ない
        for t, p in sorted((os.path.getmtime(p), p) for p in paths):
            last = self.record(self.pid, p) or last
        self.load_projects(self.pid)
        if last:
            self.select([last])

    def record(self, pid, path):
        try:
            t = os.path.getmtime(path)
            with open(path, 'rb') as f:
                return self.store.record(pid, path, f.read(), t)[0]
        except OSError as e:
            QMessageBox.warning(self, '読み込めません', '%s\n%s' % (path, e.strerror))
            return None

    def identify(self, paths=None):
        """ファイルがどの版と同じかを調べて、その版を選ぶ。"""
        for p in paths or self.pick_files('どの版か調べたいレンズデータ')[:1]:
            try:
                with open(p, 'rb') as f:
                    data = f.read()
            except OSError as e:
                QMessageBox.warning(self, '読み込めません', '%s\n%s' % (p, e.strerror))
                return
            hit = sorted(self.store.find(hashlib.sha256(data).hexdigest()), key=lambda v: v['project'] != self.pid)
            if hit:
                self.jump(hit[0])
                QMessageBox.information(self, '照合の結果', '%s は、記録済みの No.%d と同じ内容です。\n\n%s\n%s' % (
                    os.path.basename(p), hit[0]['no'], when(hit[0]['time']), hit[0]['memo'] or hit[0]['summary']))
                continue
            near = self.nearest(data, os.path.splitext(p)[1].lower())
            text = '%s と同じ内容の版は、記録されていません。' % os.path.basename(p)
            if near:
                self.jump(near[0])
                text += '\n\n最も近いのは No.%d（%s）です。\n違い: %s' % (near[0]['no'], near[0]['name'], near[1])
            b = QMessageBox(QMessageBox.Question, '照合の結果', text, parent=self)
            add = b.addButton('このファイルを履歴に加える', QMessageBox.AcceptRole)
            b.addButton('閉じる', QMessageBox.RejectRole)
            b.exec_()
            if b.clickedButton() is add:
                self.add_files([p])

    def nearest(self, data, ext):
        try:
            lens = lensdata.parse(data, ext)
        except lensdata.LensError:
            lens = None
        if lens is None:
            return None
        me, best = lensdata.features(lens), None
        for v in self.store.q('select * from versions order by id desc limit 3000'):
            f = self.store.feat(v['sha'])
            f = f and f[0]
            if f is not None and (len(f) == len(me) or abs(len(f) - len(me)) <= 6 and v['project'] == self.pid):
                d = float(lensdata.costs(f, me).mean()) if len(f) == len(me) else lensdata.distance(f, me)
                if d <= st.NEAR and (best is None or d < best[0]):
                    best = d, v
        if not best:
            return None
        old = self.store.lens(best[1]['sha'])
        return best[1], lensdata.summarize(lensdata.diff(old, lens), old, lens)

    def jump(self, v):
        self.search.clear()
        self.state_filter.setCurrentIndex(0)
        if v['hidden']:
            self.show_hidden.setChecked(True)
        if v['project'] != self.pid:
            self.load_projects(v['project'])
        self.reload()
        self.select([v['id']])

    # -------------------------------------------------------------- 一覧
    def matches(self, v, words):
        if v['hidden'] and not self.show_hidden.isChecked():
            return False
        s = self.state_filter.currentText()
        if s == '目標を満たす':
            g = self.goals.get(v['sha'])
            if not g or not g[0] or g[1] or g[2]:
                return False
        if s == '元の版が要確認' and not v['doubt']:
            return False
        if s in st.STATES and v['state'] != s or s == '没以外' and v['state'] == '没':
            return False
        if not words:
            return True
        text = ' '.join(('no.%d' % v['no'], v['name'], ' '.join(q['name'] for q in v['copies']), v['memo'], v['summary'] or '', v['state'])).lower()
        rest = [w for w in words if w not in text]
        if rest:                                # 使っている硝材でも探せる
            lens = self.store.lens(v['sha'])
            glass = ' '.join(s['glass'] for s in lens['surfaces']).lower() if lens else ''
            return all(w in glass or w in glass.replace('-', '') for w in rest)
        return True

    def reload(self):
        """保管庫から一覧を作り直す。選択と表示位置は保つ。"""
        keep, scroll = self.selected(), self.table.verticalScrollBar().value()
        versions = self.store.versions(self.pid) if self.pid else []
        self.by_id = {v['id']: v for v in versions}
        c = self.link.conditions
        perf = self.store.perf(link.condition_key(c))
        goals = self.goal_list()
        self.goals = {v['sha']: targets.judge(perf.get(v['sha'], {}), goals, c['freqs']) for v in versions} if goals else {}
        words = self.search.text().lower().split()
        shown = {v['id'] for v in versions if self.matches(v, words)}
        rows = st.layout(versions, shown)
        heads = {}
        for f in self.store.files(self.pid) if self.pid else []:
            if not f['missing']:
                heads.setdefault(f['version'], []).append(f['path'])
        self.selecting = True
        self.model.set(rows, perf, heads, c['freqs'][len(c['freqs']) // 2], self.goals)
        self.table.setColumnWidth(GRAPH, 24 + LANE_W * min(MAX_LANES, max([len(r['before']) for r in rows] + [2]) - 1))
        self.select(keep, scroll=False)
        self.table.verticalScrollBar().setValue(scroll)
        self.selecting = False
        self.folders.clear()
        for f in self.store.folders(self.pid) if self.pid else []:
            gone = not os.path.isdir(f['path'])
            i = QListWidgetItem(('⚠ ' if gone else '') + os.path.basename(f['path']) + ('' if f['pattern'] == '*' else '  [%s]' % f['pattern']) + ('（除外 %d）' % len(f['exclude']) if f['exclude'] else ''))
            i.setToolTip(f['path'] + ('\nフォルダーが見つかりません' if gone else '') + ''.join('\n除外: ' + e for e in f['exclude']) + '\n（ダブルクリックで設定を変更）')
            i.setData(Qt.UserRole, f['id'])
            self.folders.addItem(i)
        self.empty.setVisible(not rows)
        self.table.setVisible(bool(rows))
        self.empty.setText('条件に合う版がありません。' if versions else
                           'レンズデータのあるフォルダーかファイルを、ここへドロップしてください。\n\n'
                           '登録したフォルダーは自動で見守り、保存されるたびに新しい版として記録します。\nレンズファイルには手を加えません。')
        self.progress.setText(self.link.status())
        if self.trend:
            self.trend.refresh()
        self.a_stop.setEnabled(bool(self.link.job))
        self._selected()

    def selected(self):
        """選んだ版のid（新しい順）"""
        return [self.model.rows[i]['v']['id'] for i in sorted({q.row() for q in self.table.selectionModel().selectedRows()})]

    def select(self, vids, scroll=True):
        m = self.table.selectionModel()
        rows = [self.model.index_of[v] for v in vids if v in self.model.index_of]
        m.clearSelection()
        for r in rows:
            m.select(self.model.index(r, 0), QItemSelectionModel.Select | QItemSelectionModel.Rows)
        if rows:
            m.setCurrentIndex(self.model.index(rows[0], NO), QItemSelectionModel.NoUpdate)
            if scroll:
                self.table.scrollTo(self.model.index(rows[0], 0), QAbstractItemView.PositionAtCenter)

    def _scanned(self, new, changed):
        if changed:
            self.load_projects(self.pid)
            if new:
                self.statusBar().showMessage('%d個の新しい版を記録しました（%s）。' % (len(new), time.strftime('%H:%M:%S')), 60000)
                if not self.selected() and self.model.rows:
                    self.table.selectRow(0)
                if self.store.get('auto', False) and len(new) <= 20:       # フォルダー登録時の大量の版は対象にしない
                    self.link.calculate(new)

    def _importing(self, done, total):
        self.statusBar().showMessage('レンズデータを記録しています… %d / %d' % (done, total), 5000)

    # -------------------------------------------------------------- 詳細
    def pair(self):
        """比べる2つの版 (前, 後)。1つだけ選んでいるときは、元の版と比べる。"""
        s = [self.by_id[i] for i in self.selected()]
        if len(s) == 1:
            return self.by_id.get(s[0]['parent']), s[0]
        return (s[1], s[0]) if len(s) == 2 else (None, None)

    def _selected(self):
        if self.selecting:
            return
        s = self.selected()
        one = self.by_id[s[0]] if len(s) == 1 else None
        if self.memo_of != (one['id'] if one else None):
            self.save_memo()
            self.memo_of = one['id'] if one else None
            self.selecting = True
            self.memo.setPlainText(one['memo'] if one else '')
            self.selecting = False
        self.memo.setEnabled(one is not None)
        self.state.setEnabled(bool(s))
        self.state.setCurrentIndex(st.STATES.index(one['state']) if one else 0)
        self.a_view.setEnabled(1 <= len(s) <= 8)
        self.a_compare.setEnabled(2 <= len(s) <= 8 or bool(one and one['parent']))
        self.a_calc.setEnabled(bool(s))
        self.a_report.setEnabled(len(s) >= 2 or bool(one and one['parent']))
        if self.trend:
            self.trend.refresh()
        if one:
            p = self.by_id.get(one['parent'])
            here = self.model.heads.get(one['id'], [])
            t = ['<b>No.%d　%s</b>' % (one['no'], html.escape(one['name'])), '更新日時: ' + when(one['time']),
                 '元の版: ' + ('No.%d（%s）' % (p['no'], st.HOW[one['how']]) if p else st.HOW['root'])]
            old = [q for q in one['copies'] if not q['name'].lower().endswith('.zos') and not any(st.key(q['path']) == st.key(h) for h in here)]
            t += ['同じレンズの別ファイル: ' + html.escape(q['name']) for q in old[:2]]
            folders = self.store.folders(self.pid)
            spots = sorted((st.place(folders, q) for q in here), key=lambda s: (s[1].count(os.sep), s[1].lower()))
            roots = {r for r, _ in spots}
            if here:
                only = len(roots) == 1 and '' not in roots
                t.append('この版と同じ内容のファイル: %d個%s' % (len(here), '（「%s」の中）' % html.escape(spots[0][0]) if only else ''))
                n = len(here) if len(here) <= 5 else 4
                t += ['　・' + html.escape(p if only or not r else os.path.join(r, p)) for r, p in spots[:n]] + (['　　ほか%d個' % (len(here) - n)] if len(here) > n else [])
            self.info.setToolTip('\n'.join(here) if here else one['path'])
            if not here:
                t.append('<span style="color:#666">今この内容のファイルはありません<br>記録した場所: %s</span>' % html.escape(os.path.join(*st.place(folders, one['path']))))
            if one['doubt']:
                t.append('<span style="color:#c62828">元の版の候補がほかにもあります。右クリックの「元の版を確認…」で選べます。</span>')
            lens = self.store.lens(one['sha'])
            if lens and lens.get('unread'):
                t.append('<span style="color:#c62828">差分と断面図に反映していない命令: %s</span>' % html.escape(' ; '.join(lens['unread'][:4]) + (' …' if len(lens['unread']) > 4 else '')))
            if one['sha'] in self.link.failed:
                t.append('<span style="color:#b3261e">計算エラー: %s</span>' % html.escape(self.link.failed[one['sha']]))
            self.info.setText('<br>'.join(t))
        else:
            self.info.setToolTip('')
            self.info.setText('%d個の版を選択しています。' % len(s) if s else '版を選んでください。')
        a, b = self.pair()
        name = lambda v: 'No.%d %s' % (v['no'], v['name'])
        self.pair_label.setText('%s　→　%s' % (name(a), name(b)) if a else name(b) + '（系統の始まり）' if b else
                                '2つ選ぶと、その2つの版を比べます。' if len(s) != 2 else '')
        n = max([self.store.lens(v['sha'])['configs'] for v in (a, b) if v and self.store.lens(v['sha'])] or [1])
        if self.zoom.count() != n:
            self.zoom.blockSignals(True)
            self.zoom.clear()
            self.zoom.addItems(['ズームポジション %d' % (i + 1) for i in range(n)])
            self.zoom.blockSignals(False)
        self.zoom.setVisible(n > 1)
        self._show_tab()

    def _show_tab(self):
        """見えているタブだけを作る。"""
        a, b = self.pair()
        i = self.tabs.currentIndex()
        self.only.setVisible(i == 0)
        if i == 0:
            self._keep(self.surface_view, self._surfaces(a, b) if b else '')
        elif i == 1:
            self._sections(a, b)
        elif i == 2:
            self._keep(self.perf_view, self._performance(a, b) if b else '')
        else:
            self._keep(self.text_view, self._text(a, b) if b else '')

    @staticmethod
    def _keep(view, text):
        """内容が変わったときだけ入れ替える（スクロール位置を保つ）。"""
        if getattr(view, 'shown', None) != text:
            view.shown = text
            view.setHtml(text)

    CSS = '<style>td,th{padding:3px 9px;white-space:nowrap} th{background:#f0f0f0;text-align:left} .c{background:#fdebdf} .n{background:#dff3e2} ' \
          '.d{background:#f7d9d7} .s{color:#666}</style>'

    def _surfaces(self, a, b):
        a, b = self.store.match(a, b)
        new, old, esc = self.store.lens(b['sha']), self.store.lens(a['sha']) if a else None, html.escape
        if new is None:
            return self.CSS + '<p>%s</p>' % esc(b['summary'] or '')
        cols = lensdata.COLUMNS
        row = lambda cls, cells: '<tr%s>%s</tr>' % (' class="%s"' % cls if cls else '', ''.join(cells))
        td = lambda t, cls='': '<td%s>%s</td>' % (' class="%s"' % cls if cls else '', esc(t))
        head = lambda names: '<tr>%s</tr>' % ''.join('<th>%s</th>' % esc(n) for n in names)
        out = [self.CSS]
        if old is None:
            if a:
                out.append('<p>前の版の中身が分からないため、この版の面データだけを表示します。</p>')
            out.append('<table cellspacing="0" border="0">' + head(['面'] + cols))
            out += [row('', [td('S%d' % i)] + [td(t) for t in lensdata.cells(s)]) for i, s in enumerate(new['surfaces'])]
            return ''.join(out) + '</table>'
        d = lensdata.diff(old, new)
        if d['system']:
            cut = lambda t: t if len(t) < 90 else t[:88] + '…'
            out.append('<table cellspacing="0">' + head(['系の設定', '前', '後']))
            out += [row('', [td(n), td(cut(x), 'c'), td(cut(y), 'c')]) for n, x, y in d['system']]
            out.append('</table><br>')
        body = []
        for i, j, c in d['surfaces']:
            if self.only.isChecked() and i is not None and j is not None and not c:
                continue
            no = lambda k: '—' if k is None else 'S%d' % k
            if j is None:
                body.append(row('d', [td(no(i)), td('削除')] + [td(t) for t in lensdata.cells(old['surfaces'][i])]))
            elif i is None:
                body.append(row('n', [td('追加'), td(no(j))] + [td(t) for t in lensdata.cells(new['surfaces'][j])]))
            else:
                now = lensdata.cells(new['surfaces'][j])
                body.append(row('', [td(no(i)), td(no(j))] + [td(c.get(k, t), 'c' if k in c else 's') for k, t in zip(cols, now)]))
        if body:
            out.append('<table cellspacing="0">' + head(['前', '後'] + cols) + ''.join(body) + '</table>')
        elif not d['system']:
            out.append('<p>%s</p>' % esc(lensdata_same(self, a, b)))
        return ''.join(out)

    def _sections(self, a, b):
        self.sections.set(self.section_items(a, b, max(0, self.zoom.currentIndex())))

    def section_items(self, a, b, z):
        items = []
        a, b = self.store.match(a, b)
        la, lb = (self.store.lens(v['sha']) if v else None for v in (a, b))
        ma, mb = set(), set()
        if la and lb:
            for i, j, c in lensdata.diff(la, lb)['surfaces']:
                hit = i is None or j is None or any(k != 'その他' or not t.startswith('備考') for k, t in c.items())
                if hit and i is not None:
                    ma.add(i)
                if hit and j is not None:
                    mb.add(j)
            if len(mb) > 0.8 * len(lb['surfaces']):         # ほぼ全面の変更では、色分けの意味がない
                ma, mb = set(), set()
        for v, l, m in ((a, la, ma), (b, lb, mb)):
            if v:
                items.append(('No.%d %s' % (v['no'], v['name']) + ('　（橙: 変更したレンズ）' if m else ''), lensdata.section(l, z) if l else [], m))
        return items

    def _performance(self, a, b):
        c = self.link.conditions
        perf = self.model.perf
        A, B = perf.get(a['sha'], {}) if a else {}, perf.get(b['sha'], {})
        if not A and not B:
            return self.CSS + '<p>まだ計算していません。「性能を計算」を押すと、OpticStudioで計算します。結果はLensHistoryを閉じると消えます。</p>'
        out = [self.CSS]
        missing = [v for v, m in ((a, A), (b, B)) if v and not m]
        if missing:
            out.append('<p>No.%d は未計算です。</p>' % missing[0]['no'])
        items = [('焦点距離', 'efl', 6), ('近軸Fナンバー', 'fno', 5), ('画角 2ω (°)', 'angle', 5), ('最大像高', 'height', 5), ('全長', 'total', 6),
                 ('バックフォーカス', 'bf', 6), ('歪曲収差 最大 (%)', 'dist', 4), ('横収差 最大 (µm)', 'fan', 4)]
        get = lambda k: lambda m: m.get(k)
        rows = [(n, get(k), d, k) for n, k, d in items]
        goals = self.goal_list()
        for i, f in enumerate(c['freqs']):
            for n, k in (('平均', 'mean'), ('最小', 'low'), ('軸上', 'axis')):
                rows.append(('MTF %g本/mm %s' % (f, n), lambda m, i=i, k=k: m['mtf'][i][k] if m.get('mtf') else None, 3, 'mtf:%g:%s' % (f, k)))
        for z in sorted(set(A) | set(B)):
            m = B.get(z) or A.get(z)
            out.append('<table cellspacing="0"><tr><th>ズーム %d%s</th>%s</tr>' % (z, ' ' + html.escape(m.get('label') or ''), ''.join(
                '<th>%s</th>' % t for t in (['No.%d' % a['no'], 'No.%d' % b['no'], '差'] if a else ['No.%d' % b['no']]) + (['目標'] if goals else []))))
            for n, f, d, key in rows:
                x, y = f(A[z]) if z in A else None, f(B[z]) if z in B else None
                if x is None and y is None:
                    continue
                t = lambda v: '—' if v is None else '%.3f' % v if n.startswith('MTF') else lensdata.num(v, d)
                cells = [t(x), t(y), '' if x is None or y is None else '%+.3f' % (y - x) if n.startswith('MTF') else '%+.4g' % (0 if lensdata.same(x, y, 1e-8) else y - x)] if a else [t(y)]
                mine = [g for g in goals if g['key'] == key and g['zoom'] in (0, z)]
                bad = [any(v is not None and not targets.inside(v, g) for g in mine) for v in ((x, y) if a else (y,))] + [False]
                out.append('<tr><td>%s</td>%s%s</tr>' % (n, ''.join('<td align="right"%s>%s</td>' % (' class="d"' if k else '', ('✗ ' if k else '') + q) for q, k in zip(cells, bad)),
                                                         '<td>%s</td>' % ', '.join(map(targets.limit_text, mine)) if goals else ''))
            out.append('</table>')
            for v, q in ((a, A), (b, B)):
                for k in ('error', 'no_mtf'):
                    if v and q.get(z, {}).get(k):
                        out.append('<p class="s">No.%d: %s</p>' % (v['no'], ('MTFを計算できませんでした: ' if k == 'no_mtf' else '') + html.escape(q[z][k])))
            out.append('<br>')
        out.append('<p class="s">サンプリング %s。MTFの平均と最小は、軸上から最大像高までのM・S方向から求めています。</p>' % c['sampling'][2:])
        return ''.join(out)

    def _text(self, a, b):
        if not a:
            return self.CSS + '<p>比べる版がありません。</p>'
        a, b = self.store.match(a, b)
        x, y = self.store.text(a['sha']), self.store.text(b['sha'])
        if x is None or y is None or os.path.splitext(a['name'])[1].lower() != os.path.splitext(b['name'])[1].lower():
            return self.CSS + '<p>テキスト差分は、同じ形式の .zmx どうしか .seq どうしで表示します。</p>'
        out, limit = [], 3000
        for n, line in enumerate(difflib.unified_diff(x.splitlines(), y.splitlines(), 'No.%d' % a['no'], 'No.%d' % b['no'], lineterm='', n=1)):
            if n > limit:
                out.append('…（以下省略）')
                break
            color = {'+': '#dff3e2', '-': '#f7d9d7', '@': '#eef2f7'}.get(line[:1])
            out.append('<span style="background:%s">%s</span>' % (color, html.escape(line)) if color else html.escape(line))
        return '<pre style="font-family:Consolas,MS Gothic">%s</pre>' % ('\n'.join(out) or '違いはありません。')

    # -------------------------------------------------------------- 操作
    def save_memo(self):
        self.memo_timer.stop()
        v = self.by_id.get(self.memo_of)
        text = self.memo.toPlainText()
        if v and v['memo'] != text:
            v['memo'] = text
            self.store.update(v['id'], memo=text)
            self.table.viewport().update()

    def _state_changed(self, i):
        for vid in self.selected():
            self.store.update(vid, state=st.STATES[i])
        self.reload()

    def guard(self, f):
        """LensViewer側の問題を、画面を止めずに知らせる。"""
        QApplication.setOverrideCursor(Qt.WaitCursor)
        error = None
        try:
            return f()
        except Exception as e:
            traceback.print_exc()
            error = str(e)
        finally:
            QApplication.restoreOverrideCursor()
        QMessageBox.critical(self, 'エラー', error)
        return None

    def view(self, compare):
        s = self.selected()
        if compare and len(s) == 1 and self.by_id[s[0]]['parent']:
            s = [self.by_id[s[0]]['parent']] + s     # 1つだけなら、元の版と比べる
        elif compare:
            s = s[::-1]
        if not 1 <= len(s) <= 8:
            self.statusBar().showMessage('一度に開けるのは8個までです。', 8000)
            return
        self.guard(lambda: self.link.show(s, compare))

    def calculate(self, vids=None):
        s = vids or self.selected()
        if len(s) > 20 and QMessageBox.question(self, '性能を計算', '%d個の版を計算します。MTFは1ポジションに数十秒かかるレンズもあります。\n続けますか？' % len(s)) != QMessageBox.Yes:
            return
        if self.guard(lambda: self.link.calculate(s)) == 0:
            self.statusBar().showMessage('選んだ版は計算済みか、計算待ちです。', 8000)

    def conditions(self):
        d = ConditionDialog(self)
        if d.exec_() == QDialog.Accepted:
            self.store.set('conditions', d.value)
            self.store.set('auto', d.auto.isChecked())
            self.reload()

    def _menu(self, pos):
        s = self.selected()
        if not s:
            return
        one = self.by_id[s[0]] if len(s) == 1 else None
        m = QMenu(self)
        for a in (self.a_view, self.a_compare, self.a_calc):
            m.addAction(a)
        m.addSeparator()
        if one:
            m.addAction('この版をファイルに書き出す…', lambda: self.export(one))
            m.addAction('元のファイルをこの版に戻す…', lambda: self.restore(one))
            m.addAction('保存場所を開く', lambda: self.reveal(one))
            m.addSeparator()
            m.addAction('元の版を確認…', lambda: self.reparent(one))
        hide = not all(self.by_id[i]['hidden'] for i in s)
        m.addAction('一覧から隠す' if hide else '隠すのをやめる', lambda: self.hide_versions(s, hide))
        m.exec_(self.table.viewport().mapToGlobal(pos))

    def hide_versions(self, vids, hide):
        for i in vids:
            self.store.update(i, hidden=int(hide))
        self.reload()

    def reveal(self, v):
        d = os.path.dirname((self.model.heads.get(v['id']) or [v['path']])[0])
        try:
            os.startfile(d)
        except OSError:
            self.statusBar().showMessage('フォルダーが見つかりません: ' + d, 8000)

    def reparent(self, v):
        d = ParentDialog(self, v)
        if d.exec_() != QDialog.Accepted:
            return
        try:
            self.store.set_parent(v['id'], d.value)
        except ValueError as e:
            QMessageBox.warning(self, '元の版を確認', str(e))
        self.reload()

    def reguess(self, pid):
        bar = QProgressDialog('系統を推定し直しています…', '中止', 0, 0, self)
        bar.setWindowModality(Qt.WindowModal)
        bar.setMinimumDuration(500)

        def progress(done, total):
            bar.setMaximum(total)
            bar.setValue(done)
            return not bar.wasCanceled()
        n = self.store.reguess(pid, progress)
        bar.reset()
        self.reload()
        self.statusBar().showMessage('%d個の版の「元の版」が変わりました。手動で指定した版と、上書き保存のつながりは変えていません。' % n, 20000)

    # ---------------------------------------------------- 目標・グラフ・報告書
    def goal_list(self):
        return self.store.get('targets:%d' % self.pid, []) if self.pid else []

    def edit_goals(self):
        if not self.need_project():
            return
        d = GoalDialog(self)
        if d.exec_() == QDialog.Accepted:
            self.store.set('targets:%d' % self.pid, d.value)
            self.reload()

    def show_trend(self):
        if not self.trend:
            self.trend = TrendWindow(self)
        self.trend.show()
        self.trend.raise_()
        self.trend.refresh()

    def make_report(self):
        s = [self.by_id[i] for i in self.selected()][::-1]
        if len(s) == 1 and s[0]['parent'] in self.by_id:
            s.insert(0, self.by_id[s[0]['parent']])
        if not 2 <= len(s) <= 20:
            QMessageBox.information(self, '報告書', '版を2〜20個選んでください。1つだけ選ぶと、元の版と比べます。')
            return
        ReportDialog(self, s).exec_()

    def export(self, v):
        name, ext = os.path.splitext(v['name'])
        members = [m for m in [v] + v['copies'] if m is v or not m['name'].lower().endswith('.zos')]
        kinds = [st.extension(m['name']) for m in members]
        filters = ['%s (*%s)' % (m['name'], e) for m, e in zip(members, kinds)]
        path, chosen = QFileDialog.getSaveFileName(self, 'No.%d を書き出す' % v['no'], os.path.join(os.path.dirname(v['path']), '%s_No%d%s' % (name, v['no'], ext)),
                                              ';;'.join(filters))
        if path:
            path = os.path.normpath(path if os.path.splitext(path)[1].lower() in kinds else path + ext)
            m = members[filters.index(chosen)] if chosen in filters else v
            sha = m['sha'] if st.extension(m['name']) == st.extension(path) else None
            tracked = [f for f in self.store.files(self.pid) if st.key(f['path']) == st.key(path)]
            if tracked and os.path.exists(path) and self.record(self.pid, path) is None:
                return                          # 上書きされる内容を記録できなければ、書き込まない
            self._write(v, path, sha)

    def _write(self, v, path, sha=None):
        try:
            self.store.write(v['id'], path, sha)
        except OSError as e:
            QMessageBox.critical(self, '書き込めません', '%s\n%s' % (path, e.strerror))
            return
        # 版の中身そのものなので、必ず同じ版に記録される
        self.record(self.pid, path)
        self.reload()
        self.statusBar().showMessage('No.%d を書き出しました: %s' % (v['no'], path), 15000)

    def restore(self, v):
        """元のファイルの中身をこの版に戻す。まとめたファイルは、それぞれの中身に戻す。今の中身は先に版として記録する。"""
        paths = [v['path']] + [q['path'] for q in v['copies'] if os.path.exists(q['path']) and not q['name'].lower().endswith('.zos')]
        exist, now = [p for p in paths if os.path.exists(p)], set()
        for p in exist:
            i = self.record(self.pid, p)
            if i is None:
                return
            now.add(i)
        if exist:
            self.reload()
            if now == {v['id']}:
                QMessageBox.information(self, 'この版に戻す', 'ファイルはすでにこの版の内容です。')
                return
        elif not os.path.isdir(os.path.dirname(paths[0])):
            QMessageBox.warning(self, 'この版に戻す', '保存先のフォルダーがありません。「ファイルに書き出す」を使ってください。\n' + paths[0])
            return
        names, nos = '\n'.join(paths), '、'.join('No.%d' % self.by_id[i]['no'] for i in sorted(now))
        text = '次のファイルの中身を No.%d に戻します。\n%s' % (v['no'], names)
        text += '\n\n今の中身は %s として記録してあるので、あとで戻せます。' % nos if exist else '\n\nこのファイルは今ないので、作り直します。'
        b = QMessageBox(QMessageBox.Question, 'この版に戻す', text + '\n\nOpticStudioやCODE Vで開いているときは、先に閉じてください。', parent=self)
        ok = b.addButton('戻す', QMessageBox.AcceptRole)
        b.addButton('キャンセル', QMessageBox.RejectRole)
        b.exec_()
        if b.clickedButton() is ok:
            for p in paths:
                self._write(v, p)

    # ------------------------------------------------------------ イベント
    def dragEnterEvent(self, e):
        p = [u.toLocalFile() for u in e.mimeData().urls()]
        if p and all(os.path.isdir(q) or os.path.splitext(q)[1].lower() in lensdata.EXTENSIONS for q in p):
            e.acceptProposedAction()

    def dropEvent(self, e):
        p = [os.path.normpath(u.toLocalFile()) for u in e.mimeData().urls()]
        dirs, files = [q for q in p if os.path.isdir(q)], [q for q in p if not os.path.isdir(q)]
        # ドロップ元のエクスプローラーを待たせないよう、処理は後で行う
        QTimer.singleShot(0, lambda: ([self.add_folder(d) for d in dirs], self.add_files(files) if files else None))

    def closeEvent(self, e):
        self.save_memo()
        self.watcher.stop()
        if self.trend:
            self.trend.close()
        self.hide()
        self.link.close()
        self.store.clear_session()
        self.store.close()
        e.accept()
        QApplication.quit()


def lensdata_same(main, a, b):
    """面データに違いがないときの説明"""
    a, b = main.store.match(a, b)
    lens, old = main.store.lens(b['sha']), main.store.lens(a['sha'])
    t = lensdata.summarize(lensdata.diff(old, lens), old, lens)
    return b['summary'] if b['parent'] == a['id'] and b['summary'] else t


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--library', default=os.path.join(HERE, 'library'), help='履歴の保管先')
    args = ap.parse_args()
    QApplication.setAttribute(Qt.AA_EnableHighDpiScaling)
    app = QApplication(sys.argv[:1])
    setting = os.path.join(HERE, 'lens_viewer_dir.txt')
    saved = open(setting, encoding='utf-8').read().strip() if os.path.exists(setting) else ''
    viewer = link.find_viewer(saved)
    while not viewer:
        d = QFileDialog.getExistingDirectory(None, 'LensViewerのフォルダー（lens_viewer.py のある場所）を選んでください')
        if not d:
            return 1
        viewer = link.find_viewer(d)
        if viewer:
            with open(setting, 'w', encoding='utf-8') as f:
                f.write(viewer)
    link.use_viewer(viewer)
    from PyQt5.QtCore import QLockFile
    os.makedirs(args.library, exist_ok=True)
    lock = QLockFile(os.path.join(args.library, 'running.lock'))
    lock.setStaleLockTime(0)
    if not lock.tryLock(200):                   # 2つ同時に動くと、同じ版を二重に記録する
        QMessageBox.information(None, 'LensHistory', 'LensHistoryはすでに起動しています。')
        return 1
    w = MainWindow(args.library)

    def report(*error):                         # 想定外のエラーでも終了せず、記録して知らせる
        with open(os.path.join(args.library, 'error.log'), 'a', encoding='utf-8') as f:
            f.write(time.strftime('%Y-%m-%d %H:%M:%S\n') + ''.join(traceback.format_exception(*error)) + '\n')
        w.statusBar().showMessage('エラーが起きました: %s（詳細は %s の error.log）' % (error[1], args.library), 30000)
    sys.excepthook = report
    w.show()
    return app.exec_()


if __name__ == '__main__':
    sys.exit(main())
