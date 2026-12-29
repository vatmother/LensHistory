"""履歴の保管庫 (SQLite 1ファイル)。レンズファイルの中身を版として丸ごと保存し、元のファイルには触れない。"""
import difflib
import fnmatch
import hashlib
import heapq
import json
import os
import re
import sqlite3
import threading
import time
import zlib

import numpy as np

import lensdata

SCHEMA = '''
create table if not exists meta(key text primary key, value text);
create table if not exists projects(id integer primary key, name text not null);
create table if not exists folders(id integer primary key, project integer, path text, recursive integer, pattern text, exclude text default '[]');
create table if not exists blobs(sha text primary key, ext text, size integer, data blob);
create table if not exists lenses(sha text primary key, data blob, error text);
create table if not exists versions(id integer primary key, project integer, no integer, sha text, name text, path text, time real,
    parent integer, how text, summary text, memo text default '', state text default '', hidden integer default 0, doubt integer default 0);
create table if not exists files(project integer, path text, version integer, mtime real, size integer, missing integer default 0,
    primary key(project, path));
create table if not exists perf(sha text, cond text, config integer, data text, primary key(sha, cond, config));
create table if not exists copies(project integer, version integer, sha text, name text, path text, time real, primary key(project, sha));
create index if not exists versions_project on versions(project, sha);
'''
STATES = ['', '採用', '候補', '保留', '没']
HOW = {'file': '同じファイルの前の版', 'content': '面データが最も近い版（推定）', 'name': 'ファイル名が似ている版（推定）', 'user': '手動で指定', 'root': 'なし（系統の始まり）'}
NEAR = 0.3                  # 1面あたりの違いがこれ以下なら、同じ系統とみなす
DOUBT = 0.02                # 次の候補との差がこの割合より小さければ「要確認」にする
RECENT = 400                # 親を探す範囲（新しい順）


def key(path):
    return os.path.normcase(os.path.abspath(path))


def stem(name):
    """版番号や日付らしい部分を除いたファイル名"""
    s = os.path.splitext(name)[0].lower()
    return re.sub(r'(final|copy|コピー|old|new|rev|ver|v)?[\d\s_\-.()（）]+', '', s) or s


def name_cost(old, new):
    """ファイル名から見た離れ具合。0 = 連番の次や同じ名前、1 = 無関係"""
    a, b = (re.split(r'(\d+)', os.path.splitext(n)[0].lower()) for n in (old, new))
    if a[::2] == b[::2]:            # 数字以外が同じ
        d = [(int(x), int(y)) for x, y in zip(a[1::2], b[1::2]) if int(x) != int(y)]
        if not d:
            return 0.0
        if len(d) == 1:             # 番号が1か所だけ違う: 直前の番号ほど近い
            x, y = d[0]
            return 0.1 * min(1.0, (y - x - 1) / 10) if y > x else 0.4
        return 0.6
    if stem(old) == stem(new):
        return 0.4
    return 1 - 0.5 * difflib.SequenceMatcher(None, a[0] + ''.join(a[2::2]), b[0] + ''.join(b[2::2])).ratio()


def inside(path, folder):
    return key(path).startswith(key(folder).rstrip('\\/') + os.sep)


def name_patterns(text):
    return [p.strip().lower() for p in re.split('[;,]', text or '*') if p.strip()] or ['*']


def covers(folder, path):
    """登録したフォルダーの設定で、このファイルが対象になるか"""
    return (inside(path, folder['path']) and (folder['recursive'] or key(os.path.dirname(path)) == key(folder['path']))
            and not any(inside(path, os.path.join(folder['path'], e)) for e in folder['exclude'])
            and any(fnmatch.fnmatch(os.path.basename(path).lower(), p) for p in name_patterns(folder['pattern'])))


def place(folders, path):
    """登録したフォルダーから先のパス: (登録フォルダーの名前, その先)。登録フォルダーの外なら ('', 全体)"""
    roots = [f['path'] for f in folders if inside(path, f['path'])]
    if not roots:
        return '', path
    root = max(roots, key=len)
    return os.path.basename(root) or root, os.path.relpath(path, root)


def zmx_of(path):
    return os.path.splitext(path)[0] + '.zmx'


def skip_zos(files):
    """同じ場所に同じ名前の .zmx がある .zos を除く。files: [(パス, …)]"""
    have = {key(f[0]) for f in files}
    return [f for f in files if not f[0].lower().endswith('.zos') or key(zmx_of(f[0])) not in have]


def extension(name):
    return os.path.splitext(name)[1].lower()


def pack(obj):
    return zlib.compress(json.dumps(obj, ensure_ascii=False).encode('utf-8'))


def unpack(data):
    return json.loads(zlib.decompress(data).decode('utf-8'))


class Store:
    def __init__(self, folder):
        self.folder = os.path.abspath(folder)
        os.makedirs(self.folder, exist_ok=True)
        self.lock = threading.RLock()       # 監視スレッドと画面の両方から使う
        self.db = sqlite3.connect(os.path.join(self.folder, 'history.db'), check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute('pragma journal_mode=wal')
        self.db.execute('pragma synchronous=normal')
        self.db.executescript(SCHEMA)
        if 'doubt' not in [r['name'] for r in self.db.execute('pragma table_info(versions)')]:      # 前の版のLensHistoryで作った保管庫
            self.db.execute('alter table versions add column doubt integer default 0')
            self.db.commit()
        if 'exclude' not in [r['name'] for r in self.db.execute('pragma table_info(folders)')]:
            self.db.execute("alter table folders add column exclude text default '[]'")
            self.db.commit()
        self.rev = 0                        # 登録フォルダーの設定を変えるたびに増やす。走査中の古い設定で記録しないため
        self.cache = {}                     # {sha: レンズの辞書}
        self.feats = {}                     # {sha: 類似度用の配列}
        self.cores = {}                     # {sha: 形式によらないレンズの中身}
        self._reparse()
        if self.get('grouping') != 2:       # 前の版のLensHistoryで別々に記録した、同じレンズをまとめる
            self._backup()
            for p in self.projects():
                self.tidy(p['id'])
            self.set('grouping', 2)
        if self.get('summary') != 2:        # 数値の桁数を変えたので、一覧の変更点も書き直す
            for v in self.q('select id from versions'):
                self.summarize(v['id'])
            self.set('summary', 2)

    def _backup(self):
        if self.q('select 1 from versions limit 1'):
            out = sqlite3.connect(os.path.join(self.folder, 'history_整理前_%s.db' % time.strftime('%Y%m%d_%H%M%S')))
            with self.lock:
                self.db.backup(out)
            out.close()

    def _reparse(self):
        """読み取り方を改良したときに、以前読めなかったファイルを読み直す。"""
        if self.get('parser') == lensdata.PARSER:
            return
        for r in self.q('select sha from lenses where data is null'):
            ext, data = self.data(r['sha'])
            try:
                lens = lensdata.parse(data, ext)
            except lensdata.LensError as e:
                self.x('update lenses set error=? where sha=?', str(e), r['sha'])
                continue
            if lens:
                self.x('delete from lenses where sha=?', r['sha'])
                self.set_lens(r['sha'], lens)
        self.set('parser', lensdata.PARSER)

    def q(self, sql, *a):
        with self.lock:
            return [dict(r) for r in self.db.execute(sql, a).fetchall()]

    def x(self, sql, *a):
        with self.lock, self.db:
            return self.db.execute(sql, a).lastrowid

    def close(self):
        with self.lock:
            self.db.close()

    # ------------------------------------------------------------ 設定・テーマ
    def get(self, k, default=None):
        r = self.q('select value from meta where key=?', k)
        return json.loads(r[0]['value']) if r else default

    def set(self, k, v):
        self.x('insert or replace into meta values(?,?)', k, json.dumps(v, ensure_ascii=False))

    def projects(self):
        return self.q('select p.*, (select count(*) from versions v where v.project=p.id) as count from projects p order by p.name')

    def add_project(self, name):
        return self.x('insert into projects(name) values(?)', name)

    def rename_project(self, pid, name):
        self.x('update projects set name=? where id=?', name, pid)

    def delete_project(self, pid):
        with self.lock, self.db:
            for t in ('versions', 'copies', 'files', 'folders'):
                self.db.execute('delete from %s where project=?' % t, (pid,))
            self.db.execute('delete from projects where id=?', (pid,))
            self.db.execute('delete from meta where key=?', ('targets:%d' % pid,))
            for t in ('blobs', 'lenses', 'perf'):
                self.db.execute('delete from %s where sha not in (select sha from versions union select sha from copies)' % t)

    def folders(self, pid=None):
        """exclude は、登録したフォルダーから見た除外フォルダーのパスの一覧"""
        rows = self.q('select * from folders' + (' where project=?' if pid else ''), *([pid] if pid else []))
        return [dict(r, exclude=json.loads(r['exclude'] or '[]')) for r in rows]

    def add_folder(self, pid, path, recursive=True, pattern='*', exclude=()):
        self.x('insert into folders(project,path,recursive,pattern,exclude) values(?,?,?,?,?)', pid, os.path.abspath(path), int(recursive), pattern or '*',
               json.dumps(list(exclude), ensure_ascii=False))

    def update_folder(self, fid, recursive, pattern, exclude):
        """登録したフォルダーの設定を変え、対象から外れたファイルの監視をやめる。記録した版は残す。
        戻り値: 外れた場所のファイルだけから記録した版のid（隠した版と、メモか状態のある版を除く）"""
        with self.lock:
            old = [f for f in self.folders() if f['id'] == fid][0]
            self.rev += 1
            self.x('update folders set recursive=?, pattern=?, exclude=? where id=?', int(recursive), pattern or '*', json.dumps(list(exclude), ensure_ascii=False), fid)
            now = self.folders(old['project'])
            gone = lambda p: covers(old, p) and not any(covers(f, p) for f in now)
            for r in self.files(old['project']):
                if gone(r['path']):
                    self.x('delete from files where project=? and path=?', old['project'], r['path'])
            live = {r['version'] for r in self.files(old['project'])}
            return [v['id'] for v in self.versions(old['project']) if v['id'] not in live and not (v['hidden'] or v['memo'] or v['state'])
                    and all(gone(m['path']) for m in [v] + v['copies'])]

    def remove_folder(self, fid):
        """監視をやめる。記録した版は残す。"""
        f = self.q('select * from folders where id=?', fid)[0]
        with self.lock, self.db:
            self.rev += 1
            self.db.execute('delete from folders where id=?', (fid,))
            rest = [r for r in self.folders(f['project'])]
            for r in self.q('select path from files where project=?', f['project']):
                if inside(r['path'], f['path']) and not any(covers(o, r['path']) for o in rest):
                    self.db.execute('delete from files where project=? and path=?', (f['project'], r['path']))

    # ------------------------------------------------------------------ 版
    def versions(self, pid):
        more = {}
        for c in self.q('select * from copies where project=? order by time', pid):
            more.setdefault(c['version'], []).append(c)
        return [dict(v, copies=more.get(v['id'], [])) for v in self.q('select * from versions where project=? order by id', pid)]

    def version(self, vid):
        r = self.q('select * from versions where id=?', vid)
        return dict(r[0], copies=self.q('select * from copies where version=? order by time', vid)) if r else None

    def find(self, sha):
        """中身がこのハッシュと同じ版の一覧（別の形式の写しを含む）"""
        return self.q('select * from versions where sha=? or id in (select version from copies where sha=?)', sha, sha)

    def match(self, a, b):
        """2つの版を比べるとき、できるだけ同じ形式の中身どうしになるように選ぶ。"""
        if not a or not b:
            return a, b
        A, B = ([v] + v.get('copies', []) for v in (a, b))
        rank = {'.zmx': 0, '.seq': 1}
        pairs = [(x['name'].lower() != y['name'].lower(), i + j, rank[extension(x['name'])], i, j) for i, x in enumerate(A) for j, y in enumerate(B)
                 if extension(x['name']) == extension(y['name']) in rank]
        if not pairs:
            return a, b
        _, _, _, i, j = min(pairs)              # 同じ名前、主な中身の順に優先する
        return tuple(dict(v, sha=m['sha'], name=m['name']) for v, m in ((a, A[i]), (b, B[j])))

    def files(self, pid):
        return self.q('select * from files where project=?', pid)

    def update(self, vid, **kw):
        for k, v in kw.items():
            assert k in ('memo', 'state', 'hidden')
            self.x('update versions set %s=? where id=?' % k, v, vid)

    def data(self, sha):
        r = self.q('select ext, data from blobs where sha=?', sha)[0]
        return r['ext'], zlib.decompress(r['data'])

    def text(self, sha):
        ext, data = self.data(sha)
        return lensdata.decode(data) if lensdata.is_text(ext) else None

    def lens(self, sha):
        """レンズの辞書。読めない形式や未計算の .zos なら None。"""
        if sha not in self.cache:
            r = self.q('select data from lenses where sha=?', sha)
            if len(self.cache) > 600:
                self.cache.clear()
            lens = unpack(r[0]['data']) if r and r[0]['data'] else None
            if lens:
                lens.setdefault('source', self.q('select ext from blobs where sha=?', sha)[0]['ext'])
            self.cache[sha] = lens
        return self.cache[sha]

    def lens_error(self, sha):
        r = self.q('select error from lenses where sha=?', sha)
        return r[0]['error'] if r else None

    def feat(self, sha):
        """類似度用の (面の特徴, 系の特徴)。中身が分からなければ None。"""
        if sha not in self.feats:
            l = self.lens(sha)
            if l is None:
                return None
            self.feats[sha] = lensdata.features(l), lensdata.system_features(l)
        return self.feats[sha]

    def core(self, sha):
        if sha not in self.cores:
            l = self.lens(sha)
            if l is None:
                return None
            self.cores[sha] = lensdata.core(l)
        return self.cores[sha]

    def twin(self, pid, sha, path, when, before=None):
        """同じレンズを別の形式か、別の名前の .seq で保存した版を探す。戻り値: 版 または None
        同じ形式の中身をすでに持つ版は対象にしない。ただし .seq は、名前が違えば光学データが同じかを調べる。"""
        ext, me, out = extension(path), self.core(sha), []
        rows = self.q('select * from versions v where project=? and (? is null or id<?) and lower(name) not like ? and not exists '
                      '(select 1 from copies c where c.version=v.id and lower(c.name) like ?) order by id desc', pid, before, before, '%' + ext, '%' + ext) if ext != '.seq' else self.q('select * from versions where project=? and (? is null or id<?) order by id desc', pid, before, before)
        members = {}
        for c in self.q('select version, sha, name from copies where project=?', pid) if ext == '.seq' else []:
            members.setdefault(c['version'], []).append(c)
        for v in rows:
            place = lambda: key(os.path.splitext(v['path'])[0]) == key(os.path.splitext(path)[0])
            other = self.core(v['sha'])
            if me is None or other is None:
                # .zos は計算するまで中身が分からない。あとから同じ名前で .zmx に書き出したときは、同じ版とみなす
                if ext == '.zmx' and extension(v['name']) == '.zos' and other is None and place():
                    return v
                continue
            r = lensdata.same_lens(me, other)
            if r is False:
                continue
            seqs = [m for m in [v] + members.get(v['id'], []) if ext == '.seq' == extension(m['name'])]
            if seqs:
                if any(m['name'].lower() == os.path.basename(path).lower() for m in seqs) or not lensdata.same_data(self.lens(seqs[0]['sha']), self.lens(sha)):
                    continue
                r = True
            if r or place():
                name = os.path.splitext(v['name'])[0].lower() == os.path.splitext(os.path.basename(path))[0].lower()
                out.append((not place(), not name, abs(v['time'] - when), -v['id'], v))
        return min(out, key=lambda o: o[:4])[4] if out else None

    def _join(self, v, sha, name, path, when):
        """版 v に、別の形式の中身を加える。中身を読めない .zos だけの版なら、読める方を主にする。"""
        first = (sha, name, path, when)
        if extension(v['name']) == '.zos':
            self.x('update versions set sha=?, name=?, path=?, time=? where id=?', sha, name, path, when, v['id'])
            first = (v['sha'], v['name'], v['path'], v['time'])
        self.x('insert or replace into copies values(?,?,?,?,?,?)', v['project'], v['id'], *first)
        if first[0] != sha:
            if v['how'] in ('name', 'root'):
                self._relink(self.version(v['id']))
            for q in [v['id']] + [c['id'] for c in self.q('select id from versions where parent=?', v['id'])]:
                self.summarize(q)

    def tidy(self, pid):
        """別々に記録した同じレンズを1つの版にまとめ、番号を詰める。戻り値: まとめた数"""
        n = 0
        for v in self.versions(pid):
            t = None
            if extension(v['name']) == '.zos':
                same = [q for q in self.versions(pid) if any(key(m['path']) == key(zmx_of(v['path'])) for m in [q] + q['copies']) and q['id'] != v['id']]
                t = min(same, key=lambda q: abs(q['time'] - v['time'])) if same else None
            if not t:
                t = self.twin(pid, v['sha'], v['path'], v['time'], before=v['id'])
            if t:
                self._fold(self.version(v['id']), self.version(t['id']))
                n += 1
        if n:
            for no, v in enumerate(self.versions(pid), 1):
                self.x('update versions set no=? where id=?', no, v['id'])
        return n

    def _fold(self, v, t):
        """版 v を版 t にまとめる。メモと状態は残す。"""
        if v['id'] in self.ancestors(t['id']):
            self.x('update versions set parent=?, how=?, doubt=? where id=?', v['parent'], v['how'], v['doubt'], t['id'])
        kids = [c['id'] for c in self.q('select id from versions where parent=? and id<>?', v['id'], t['id'])]
        memo = '\n'.join(dict.fromkeys(m for m in (t['memo'], v['memo']) if m))
        with self.lock, self.db:
            self.db.execute('update versions set memo=?, state=?, hidden=? where id=?', (memo, t['state'] or v['state'], int(t['hidden'] and v['hidden']), t['id']))
            for m in [v] + v['copies']:
                self.db.execute('insert or replace into copies values(?,?,?,?,?,?)', (v['project'], t['id'], m['sha'], m['name'], m['path'], m['time']))
            self.db.execute('update copies set version=? where version=?', (t['id'], v['id']))
            self.db.execute('update versions set parent=? where parent=?', (t['id'], v['id']))
            self.db.execute('update files set version=? where version=?', (t['id'], v['id']))
            self.db.execute('delete from versions where id=?', (v['id'],))
            # 同じレンズの計算結果は引き継ぐ
            a, b = self.core(v['sha']), self.core(t['sha'])
            if a and b and lensdata.same_lens(a, b) is not False:
                self.db.execute('insert or ignore into perf select ?, cond, config, data from perf where sha=?', (t['sha'], v['sha']))
        for i in [t['id']] + kids:
            q = self.version(i)
            if q['how'] == 'name' or q['how'] == 'root' and q['parent'] is None and i in kids:
                self._relink(q)
            self.summarize(i)

    def set_lens(self, sha, lens):
        """計算後に分かった .zos の中身を登録し、親の推定と変更点を作り直す。変わった版があれば True。"""
        if self.lens(sha) is not None:
            return False
        self.x('insert or replace into lenses values(?,?,null)', sha, pack(lens))
        self.cache.pop(sha, None)
        for v in self.q('select * from versions where sha=?', sha):
            if v['how'] in ('name', 'root'):
                self._relink(v)
            self.summarize(v['id'])
            for c in self.q('select id from versions where parent=?', v['id']):
                self.summarize(c['id'])
        return True

    def rank(self, pid, sha, name, when, before=None):
        """元の版の候補を、近い順に並べる: [(点数, 面データの違い, 版のid)]"""
        me = self.feat(sha)
        if me is None:
            return []
        rows = self.q('select id, sha, name, time from versions where project=? and time<=? and sha<>? and (? is null or id<?) '
                      'order by time desc, id desc limit ?', pid, when + 1, sha, before, before, RECENT)
        ext = self.q('select ext from blobs where sha=?', sha)
        alike = {c['version']: c['sha'] for c in self.q('select version, sha, name from copies where project=?', pid) if ext and extension(c['name']) == ext[0]['ext']}
        alike = {r['id']: alike[r['id']] for r in rows if r['id'] in alike and extension(r['name']) != ext[0]['ext']}
        pool = [(r, self.feat(alike.get(r['id'], r['sha']))) for r in rows]      # 同じ形式の中身があれば、それと比べる
        pool = [(r, f) for r, f in pool if f is not None]
        found = []
        equal = [(r, f) for r, f in pool if len(f[0]) == len(me[0])]
        if equal:
            c = lensdata.costs(np.stack([f[0] for _, f in equal]), me[0][None]).mean(axis=1)
            found = [(float(d), r, f) for d, (r, f) in zip(c, equal)]
        if not found or min(d for d, _, _ in found) > 0.05:     # 面数の違う版は、近い版がないときだけ調べる
            found += [(lensdata.distance(f[0], me[0]), r, f) for r, f in
                      [q for q in pool if 0 < abs(len(q[1][0]) - len(me[0])) <= 12][:40]]
        out = [(round(d + lensdata.system_cost(f[1], me[1]), 12), name_cost(r['name'], name), -r['time'], -r['id'], d) for d, r, f in found]
        return [(s, d, -i) for s, _, _, i, d in sorted(out) if d <= NEAR]     # 同点なら、名前が近い方、新しい方

    def guess(self, pid, sha, name, when, before=None):
        """新しく現れたファイルの元になった版を推定する。戻り値: (版のid または None, 根拠, 確認が必要か)"""
        near = self.rank(pid, sha, name, when, before)
        if near:
            best = near[0]
            return best[2], 'content', int(any(s - best[0] < DOUBT * best[0] for s, _, _ in near[1:]))
        known = self.feat(sha) is not None
        rows = self.q('select id, sha, name from versions where project=? and time<=? and sha<>? and (? is null or id<?) '
                      'order by time desc, id desc limit ?', pid, when + 1, sha, before, before, RECENT)
        rows = [(name_cost(r['name'], name), k, r['id']) for k, r in enumerate(rows)
                if stem(r['name']) == stem(name) and not (known and self.feat(r['sha']) is not None)]
        return (min(rows)[2], 'name', 0) if rows else (None, 'root', 0)

    def _relink(self, v):
        p, how, doubt = self.guess(v['project'], v['sha'], v['name'], v['time'], before=v['id'])
        self.x('update versions set parent=?, how=?, doubt=? where id=?', p, how, doubt, v['id'])

    def reguess(self, pid, progress=lambda done, total: True):
        """推定でつないだ版を、今の方法で推定し直す。上書き保存と手動の指定は変えない。戻り値: 元の版が変わった数"""
        rows, n = self.q("select * from versions where project=? and how in ('content','name','root') order by id", pid), 0
        for i, v in enumerate(rows):
            if not progress(i, len(rows)):
                break
            self._relink(v)
            if self.version(v['id'])['parent'] != v['parent']:
                n += 1
                self.summarize(v['id'])
        return n

    def summarize(self, vid):
        """親との違いを1行にして保存する。"""
        v = self.version(vid)
        p = self.version(v['parent']) if v['parent'] else None
        p, v = self.match(p, v)
        lens = self.lens(v['sha'])
        if lens is None:
            t = self.lens_error(v['sha'])
            t = '中身を読めません: ' + t.replace('\n', ' ') if t else '「性能を計算」を実行すると、変更点を表示します'
        elif p is None:
            t = lensdata.outline(lens)
        else:
            old = self.lens(p['sha'])
            if old is None:
                t = '前の版が未計算のため、変更点を表示できません'
            else:
                t = lensdata.summarize(lensdata.diff(old, lens), old, lens)
                a, b = self.text(p['sha']), self.text(v['sha'])
                if t == '光学データの変更なし' and a is not None and b is not None and p['name'][-4:].lower() == v['name'][-4:].lower():
                    k = lensdata.text_changes(a, b)
                    t += '（変わった行: %s）' % ', '.join(k) if k else ''
        self.x('update versions set summary=? where id=?', t, vid)

    def ancestors(self, vid):
        out = []
        while vid and vid not in out:
            out.append(vid)
            vid = self.version(vid)['parent']
        return out

    def set_parent(self, vid, parent):
        if parent and vid in self.ancestors(parent):
            raise ValueError('自分自身や、自分から派生した版は、元の版にできません。')
        self.x('update versions set parent=?, how=?, doubt=0 where id=?', parent, 'user', vid)
        self.summarize(vid)

    def record(self, pid, path, data, mtime):
        """ファイルの今の中身を記録する。戻り値: (版のid, 新しい版か)"""
        path = os.path.abspath(path)
        sha, ext, name = hashlib.sha256(data).hexdigest(), os.path.splitext(path)[1].lower(), os.path.basename(path)
        with self.lock:
            if not self.q('select 1 from blobs where sha=?', sha):
                self.x('insert into blobs values(?,?,?,?)', sha, ext, len(data), zlib.compress(data))
            if not self.q('select 1 from lenses where sha=?', sha):
                try:
                    lens, error = lensdata.parse(data, ext), None
                except lensdata.LensError as e:
                    lens, error = None, str(e)
                if lens or error:
                    self.x('insert into lenses values(?,?,?)', sha, pack(lens) if lens else None, error)
                    self.cache.pop(sha, None)
            old = [v for v in self.find(sha) if v['project'] == pid]
            head = self.q('select version from files where project=? and path=? collate nocase', pid, path)
            if old:
                vid, new = old[0]['id'], False      # 以前の内容と同じ。複製か、元に戻したもの
                twin = None
            else:
                twin = self.twin(pid, sha, path, mtime)
            if twin:                                # 同じレンズの別の形式。番号は進めない
                self._join(twin, sha, name, path, mtime)
                vid, new = twin['id'], False
            elif not old:
                parent, how, doubt = (head[0]['version'], 'file', 0) if head else self.guess(pid, sha, name, mtime)
                no = self.q('select coalesce(max(no),0)+1 as n from versions where project=?', pid)[0]['n']
                vid, new = self.x('insert into versions(project,no,sha,name,path,time,parent,how,doubt) values(?,?,?,?,?,?,?,?,?)',
                                  pid, no, sha, name, path, mtime, parent, how, doubt), True
                self.summarize(vid)
            with self.db:
                self.db.execute('delete from files where project=? and path=? collate nocase', (pid, path))
                self.db.execute('insert into files values(?,?,?,?,?,0)', (pid, path, vid, mtime, len(data)))
            return vid, new

    # ---------------------------------------------------------------- 書き出し
    def checkout(self, vid):
        """LensViewerで開くための写し。タイトルで版が分かるように番号を付ける。"""
        v = self.version(vid)
        d = os.path.join(self.folder, 'open', str(v['project']))
        os.makedirs(d, exist_ok=True)
        path = os.path.join(d, 'No%d_%s' % (v['no'], v['name']))
        data = self.data(v['sha'])[1]
        try:
            with open(path, 'rb') as f:
                if f.read() == data:
                    return path
        except OSError:
            pass
        with open(path, 'wb') as f:
            f.write(data)
        return path

    def clear_session(self):
        """性能の計算結果と、LensViewerで開くための写しを消す。終了時と、前回の異常終了に備えて起動時に呼ぶ。"""
        self.x('delete from perf')
        for d, _, names in os.walk(os.path.join(self.folder, 'open'), topdown=False):
            for n in names:
                p = os.path.join(d, n)
                try:
                    if not re.match(r'No\d+_', n):
                        continue                    # checkout が作ったものではない
                    if extension(n) in lensdata.EXTENSIONS:
                        with open(p, 'rb') as f:
                            if not self.q('select 1 from blobs where sha=?', hashlib.sha256(f.read()).hexdigest()):
                                continue            # 写しを直接編集して保存したもの。ほかに控えがない
                    os.remove(p)
                except OSError:
                    pass                            # まだ開かれている。次の起動時に消す
            try:
                os.rmdir(d)                         # 空のときだけ消える
            except OSError:
                pass

    def write(self, vid, path, sha=None):
        """版の中身を path へ書く。sha で中身を指定しなければ、場所・名前・拡張子の順に合うものを使う。途中で失敗しても、元のファイルが壊れないようにする。"""
        v = self.version(vid)
        if not sha:
            fit = lambda m: (extension(m['name']) != extension(path), key(m['path']) != key(path), m['name'].lower() != os.path.basename(path).lower())
            sha = min([v] + v['copies'], key=fit)['sha']
        tmp = path + '.lenshistory.tmp'
        try:
            with open(tmp, 'wb') as f:
                f.write(self.data(sha)[1])
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                os.remove(tmp)

    # ------------------------------------------------------------------ 性能
    def perf(self, cond):
        """{sha: {ズーム番号: 指標}}"""
        out = {}
        for r in self.q('select * from perf where cond=?', cond):
            out.setdefault(r['sha'], {})[r['config']] = json.loads(r['data'])
        return out

    def set_perf(self, sha, cond, config, data):
        self.x('insert or replace into perf values(?,?,?,?)', sha, cond, config, json.dumps(data))

    # ------------------------------------------------------------------ 走査
    def walk(self, path, recursive, pattern, stop=lambda: False, exclude=()):
        """フォルダーの中のレンズファイル: [(パス, 更新日時, サイズ)]"""
        out, pats, todo = [], name_patterns(pattern), [path]
        skip = {key(self.folder)} | {key(os.path.join(path, e)) for e in exclude}
        while todo and not stop():
            try:
                with os.scandir(todo.pop()) as it:
                    for e in it:
                        if e.is_dir(follow_symlinks=False):
                            if recursive and key(e.path) not in skip:
                                todo.append(e.path)
                        elif os.path.splitext(e.name)[1].lower() in lensdata.EXTENSIONS and any(fnmatch.fnmatch(e.name.lower(), p) for p in pats):
                            s = e.stat()
                            out.append((e.path, s.st_mtime, s.st_size))
            except OSError:
                pass                        # アクセスできないフォルダー、走査中に消えたファイル
        return skip_zos(out)

    def scan(self, progress=lambda done, total: None, stop=lambda: False):
        """登録したフォルダーとファイルを調べ、変わったものを記録する。戻り値: (新しい版のidの一覧, 何か変わったか, エラーの一覧)"""
        new, changed, errors, rev = [], False, [], self.rev
        for pid in [p['id'] for p in self.q('select id from projects')]:
            known = {key(f['path']): f for f in self.files(pid)}
            found = {}
            for d in self.folders(pid):
                for p, t, n in self.walk(d['path'], d['recursive'], d['pattern'], stop, d['exclude']):
                    found[key(p)] = (p, t, n)
            for k, f in known.items():
                if k not in found:
                    try:
                        s = os.stat(f['path'])
                        found[k] = (f['path'], s.st_mtime, s.st_size)
                    except FileNotFoundError:
                        if not f['missing']:
                            self.x('update files set missing=1 where project=? and path=?', pid, f['path'])
                            changed = True
                    except OSError:
                        pass                # 一時的に見えないだけかもしれない
            for k in set(found) - {key(f[0]) for f in skip_zos(list(found.values()))}:
                f = found.pop(k)                    # .zmx があとからできた .zos も、以後は見ない
                self.x('delete from files where project=? and path=? collate nocase', pid, f[0])
                changed = True
            # 保存の途中を拾わないよう、更新から2秒たったものだけを読む
            now = time.time()
            todo = [(t, p, n) for k, (p, t, n) in found.items()
                    if (k not in known or known[k]['missing'] or (known[k]['mtime'], known[k]['size']) != (t, n)) and not 0 <= now - t < 2]
            todo.sort()                     # 古い順に記録して、親が先に入るようにする
            for i, (t, p, n) in enumerate(todo):
                if stop():
                    return new, changed, errors
                try:
                    with open(p, 'rb') as f:
                        data = f.read()
                    if len(data) != n or not data:
                        continue            # 書き込み中。次の回で読む
                    with self.lock:
                        if self.rev != rev:         # 走査中に設定が変わった。次の回でやり直す
                            return new, changed, errors
                        vid, is_new = self.record(pid, p, data, t)
                except OSError as e:
                    errors.append('%s: %s' % (p, e.strerror))
                    continue
                changed = True
                if is_new:
                    new.append(vid)
                progress(i + 1, len(todo))
        return new, changed, errors


# ------------------------------------------------------------------ 系統図の配置
def layout(versions, shown):
    """新しい順の並びと、系統図の列を決める。shown に含まれない版は飛ばし、その先の版につなぐ。
    戻り値: [{v, lane, tip, parent, before, after}]  before / after はその行の上端と下端で各列が待っている版"""
    by_id = {v['id']: v for v in versions}

    def visible(p):
        seen = set()
        while p and p in by_id and p not in shown and p not in seen:
            seen.add(p)
            p = by_id[p]['parent']
        return p if p in shown and p in by_id else None
    parent = {i: visible(by_id[i]['parent']) for i in shown if i in by_id}
    kids = dict.fromkeys(parent, 0)
    for p in parent.values():
        if p:
            kids[p] += 1
    heap = [(-by_id[i]['time'], -i) for i, n in kids.items() if not n]
    heapq.heapify(heap)
    rows, lanes = [], []                # lanes[k]: その列が次に待っている版
    while heap:
        _, i = heapq.heappop(heap)
        i = -i
        tip = i not in lanes
        if not tip:
            lane = lanes.index(i)
        else:
            lane = lanes.index(None) if None in lanes else len(lanes)
            lanes[lane:lane + 1] = [i]
        before = list(lanes)
        p = parent[i]
        for k, w in enumerate(lanes):
            if w == i:
                lanes[k] = None
        lanes[lane] = p
        if p:
            kids[p] -= 1
            if not kids[p]:
                heapq.heappush(heap, (-by_id[p]['time'], -p))
        while lanes and lanes[-1] is None:
            lanes.pop()
        rows.append(dict(v=by_id[i], lane=lane, tip=tip, parent=p, before=before, after=list(lanes)))
    return rows
