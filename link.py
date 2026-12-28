"""LensViewerとの連携。LensViewerをこのソフトの中で動かし、OpticStudioを1つだけ共有する。

OpticStudioの同時起動数には上限があるため、LensViewerを別に起動せず、その計算スレッドに性能計算も依頼する。
"""
import json
import math
import os
import sys
import time

from PyQt5.QtCore import QObject, QTimer, pyqtSignal

import lensdata

HERE = os.path.dirname(os.path.abspath(__file__))
IDLE = 180                      # この秒数使わなければ、OpticStudioを終了してライセンスを空ける
DEFAULT = dict(freqs=[10, 30, 50], sampling='S_64x64', mtf=True)


def find_viewer(saved=''):
    for d in (saved, os.environ.get('LENS_VIEWER_DIR', ''), os.path.join(HERE, '..', 'LensViewer')):
        if d and all(os.path.isfile(os.path.join(d, n)) for n in ('lens_viewer.py', 'seq_reader.py', 'bridge.py')):
            return os.path.normpath(os.path.abspath(d))
    return None


def use_viewer(folder):
    if folder not in sys.path:
        sys.path.append(folder)


def condition_key(c):
    return json.dumps([c['freqs'], c['sampling']])


def metrics(r):
    """bridgeの計算結果から、一覧と比較に使う指標を取り出す。"""
    s, p = r['system'], r.get('paraxial') or {}
    ok = lambda v: v if isinstance(v, (int, float)) and math.isfinite(v) else None
    m = dict(efl=ok(s['efl']), fno=ok(s['pfno']), unit=s['unit'], angle=ok(2 * p['omega']) if p else None)
    m.update({k: ok(p.get(k)) for k in ('height', 'total', 'bf', 'distance')})
    peak = lambda seq: max((abs(v) for v in seq if ok(v) is not None), default=None)
    if r.get('field'):
        m['dist'] = peak(r['field'][min(s['primary'], len(r['field'])) - 1]['y'][4])
    if r.get('fan'):
        m['fan'] = peak(v for q in r['fan'] for y in q['y'] for v in y)
    if r.get('mtf'):
        out = []
        for q in r['mtf']['series']:
            a = [[ok(v) for v in y] for y in q['y'][:2]]        # タンジェンシャル, サジタル
            v = [x for y in a for x in y if x is not None]
            out.append(dict(axis=a[1][0], edge=[a[0][-1], a[1][-1]], mean=sum(v) / len(v) if v else None, low=min(v) if v else None))
        m['mtf'] = out
    return m


class Link(QObject):
    changed = pyqtSignal()                  # 性能か進み具合が変わった
    message = pyqtSignal(str)

    def __init__(self, store):
        super().__init__()
        self.store = store
        self.viewer = None
        self.old = []                       # 終了待ちの計算スレッド
        self.queue, self.job = [], None     # 待っている計算, 実行中の計算
        self.got = {}                       # {sha: {ズーム番号: 結果}}  .zosの中身を作るために全ズーム分をためる
        self.failed = {}                    # {sha: エラー}
        self.total = 0
        self.used = time.time()
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._idle)
        self.timer.start(10000)

    @property
    def conditions(self):
        return dict(DEFAULT, **self.store.get('conditions', {}))

    # ------------------------------------------------------------ LensViewer
    def _open(self):
        """LensViewerの画面と計算スレッドを用意する（画面はまだ出さない）。"""
        if self.viewer:
            return self.viewer
        import lens_viewer as lv
        link = self

        class Viewer(lv.MainWindow):
            def closeEvent(self, e):
                """閉じても計算スレッドは残し、性能計算を続けられるようにする。"""
                try:
                    self._store()
                except OSError:
                    pass
                self.hide()
                self.sub.close()
                self.compare.close()
                for l in list(self.lenses):
                    self._stop(l)
                self.lenses = []
                self.select(None)
                e.ignore()

            def _stop_all(self):
                super()._stop_all()
                link._cancelled()
        self.viewer = Viewer()
        self.viewer.setWindowTitle('レンズ評価ビューア（LensHistoryから起動）')
        self.viewer.worker.done.connect(self._done)
        self.viewer.worker.failed.connect(self._failed)
        return self.viewer

    def show(self, vids, compare=False):
        """選んだ版をLensViewerで開く。"""
        paths = [self.store.checkout(v) for v in vids]
        v = self._open()
        self.used = time.time()
        v.show()
        v.raise_()
        last = v.last_dir
        v.load(*paths)
        v.last_dir = last                   # 「開く…」の最初のフォルダーを、写しの置き場所にしない
        if compare:
            v.compare.chosen = {l for l in v.lenses if l.path in paths}
            v.compare.set_lenses(list(v.lenses), v._titles())
            v.show_compare()

    # -------------------------------------------------------------- 性能計算
    def calculate(self, vids):
        """選んだ版の性能を計算する。計算済みのものは飛ばす。戻り値: 依頼した数"""
        c = self.conditions
        have = self.store.perf(condition_key(c))
        waiting = {j['sha'] for j in self.queue} | ({self.job['sha']} if self.job else set())
        n = 0
        for vid in vids:
            v = self.store.version(vid)
            if v['sha'] in waiting or self.complete(have.get(v['sha']), c) and self.store.lens(v['sha']) is not None:
                continue
            self.failed.pop(v['sha'], None)
            waiting.add(v['sha'])
            self.queue.append(dict(sha=v['sha'], vid=vid, name='No.%d %s' % (v['no'], v['name']), config=1, configs=None, part='main', cond=c))
            n += 1
        self.total += n
        self._next()
        return n

    @staticmethod
    def complete(perf, c):
        """全ズームの計算（MTFを使う設定ならMTFも）が済んでいるか"""
        if not perf:
            return False
        n = perf.get(1, {}).get('configs', 0)
        return all(i in perf and (not c['mtf'] or 'mtf' in perf[i] or perf[i].get('no_mtf')) for i in range(1, n + 1)) and n > 0

    def cancel(self):
        """待っている計算を取り消す。実行中の1件は終わるまで待つ。"""
        self.queue = []
        if self.job:
            self.job['last'] = True
        self.changed.emit()

    def _cancelled(self):
        self.queue, self.job, self.total = [], None, 0
        self.got.clear()
        self.changed.emit()

    def _next(self):
        if self.job or not self.queue:
            if not self.job:
                self.total = 0
            self.changed.emit()
            return
        j = self.queue.pop(0)
        try:
            v = self._open()
            if 'lens' not in j:
                import lens_viewer as lv
                j['lens'] = lv.Lens(self.store.checkout(j['vid']))
                j['load_id'] = 'history-%d' % j['lens'].id
        except Exception as e:
            self.failed[j['sha']] = str(e)
            self.queue, self.total = [], 0
            self.message.emit('LensViewerを利用できません: %s' % e)
            self.changed.emit()
            return
        self.job, self.used = j, time.time()
        import lens_viewer as lv
        c = j['cond']
        settings = dict(layout_rays=1, fan_rays=50, distortion='F_TanTheta', sampling=c['sampling'], field_density=10, freqs=c['freqs'],
                        group_breaks=None, override=None)
        j['lens'].wanted = j['config']
        parts = [p for p in lv.MAIN_PARTS if p not in ('rays', 'spherical')] if j['part'] == 'main' else ['mtf']
        v.worker.put(dict(lens=j['lens'], gen=j['lens'].gen, path=j['lens'].path, load_id=j['load_id'], settings=settings,
                          config=j['config'], parts=parts))
        self.changed.emit()

    def _done(self, job, info, r):
        j = self.job
        self.used = time.time()
        if not j or job['lens'] is not j['lens']:
            return
        self.job = None
        sha, c, n = j['sha'], j['config'], info['configs']
        key = condition_key(j['cond'])
        if j['part'] == 'main':
            m = metrics(r)
            m['configs'], m['label'] = n, info['labels'][c - 1]
            m['error'] = ' / '.join(r['errors'].values()) or r['system']['status']
            self.store.set_perf(sha, key, c, m)
            self.got.setdefault(sha, {})[c] = r
            if c == n:
                results = self.got.pop(sha)
                if self.store.lens(sha) is None and len(results) == n and all(q.get('surfaces') for q in results.values()):
                    self.store.set_lens(sha, lensdata.from_result(results))
        else:
            m = self.store.perf(key)[sha][c]
            m.update(mtf=metrics(r).get('mtf')) if r.get('mtf') else m.update(no_mtf=r['errors'].get('mtf') or '計算できませんでした')
            self.store.set_perf(sha, key, c, m)
        if not j.get('last'):
            if c < n:                       # 先に全ズームの近軸量と収差、続けて全ズームのMTF
                self.queue.insert(0, dict(j, config=c + 1))
            elif j['part'] == 'main' and j['cond']['mtf']:
                self.queue.insert(0, dict(j, config=1, part='mtf'))
        self._next()

    def _failed(self, job, text):
        j = self.job
        if job.get('fatal'):
            self.message.emit('OpticStudioを使えません: ' + text.replace('\n', ' '))
            self._cancelled()
        elif j and job.get('lens') is j['lens']:
            self.job = None
            self.failed[j['sha']] = text
            self.got.pop(j['sha'], None)
            self.message.emit('%s を計算できませんでした: %s' % (j['name'], text.replace('\n', ' ')))
            self._next()

    def status(self):
        if not self.job:
            return ''
        left = len({q['sha'] for q in self.queue} | {self.job['sha']})
        return '性能を計算中 %d / %d: %s（%s、ズーム %d）' % (self.total - left + 1, self.total, self.job['name'],
                                                 'MTF' if self.job['part'] == 'mtf' else '近軸量と収差', self.job['config'])

    # ------------------------------------------------------------------ 終了
    def _idle(self):
        self.old = [w for w in self.old if w.isRunning()]
        v = self.viewer
        if not v or self.job or v.isVisible() or v.sub.isVisible() or v.compare.isVisible() or v.busy:
            return
        if time.time() - self.used > IDLE:
            self.viewer = None
            v.worker.put(None)
            self.old.append(v.worker)
            v.deleteLater()

    def close(self):
        self.queue = []
        v = self.viewer
        if v:
            v._store()
            v.sub.close()
            v.compare.close()
            v.hide()
            v.worker.drop()
            if self.job or v.busy:
                v.worker.abort()            # 計算中なら待たずに終わらせる
            v.worker.put(None)
            self.old.append(v.worker)
        for w in self.old:
            w.wait(60000)
