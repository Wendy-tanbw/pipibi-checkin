#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
pipibi 培训系统 - 共享后端
零依赖：Python 标准库 http.server + sqlite3
功能：统一访问密码、会话令牌、用户/班级/学生/签到/成长/通知 数据同步、静态文件服务
数据从零开始：首次启动自动建空库 + 管理员账号
"""
import os, sys, json, time, uuid, hashlib, sqlite3, threading, gzip
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs, unquote
from socketserver import ThreadingMixIn

BASE = os.path.dirname(os.path.abspath(__file__))
WWW = os.path.join(BASE, 'www')
DB_PATH = os.path.join(BASE, 'data.db')
CONFIG_PATH = os.path.join(BASE, 'config.json')
PORT = int(os.environ.get('PORT', '8000'))

# ---------- 配置：统一访问密码 ----------
DEFAULT_CONFIG = {
    "access_password": "pipibi2026",
    "org_name": "pipibi培训系统",
    "admin_account": "admin",
    "admin_password": "123456",
    "admin_name": "管理员"
}

def load_config():
    cfg = dict(DEFAULT_CONFIG)
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, 'r', encoding='utf-8') as f:
                user = json.load(f)
            cfg.update(user)
        except Exception:
            pass
    else:
        with open(CONFIG_PATH, 'w', encoding='utf-8') as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
    return cfg

CFG = load_config()

# 静态文件内存缓存（gzip 后）：公网沙箱带宽很窄，避免重复读盘/压缩，并用 ETag 让浏览器二次访问走 304
STATIC_CACHE = {}
STATIC_CACHE_LOCK = threading.Lock()

# ---------- 数据库 ----------
def db():
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn

def _course(v):
    """把 classes.course 统一成 dict。
    历史上写入时对「已经是 JSON 字符串」的值又 dumps 了一次，导致库里出现
    多层嵌套的字符串（"\"{\\\"unitId\\\": ...}\""）。这里逐层剥到 dict 为止。"""
    for _ in range(4):
        if not isinstance(v, str):
            break
        s = v.strip()
        if not s:
            return {}
        try:
            v = json.loads(s)
        except Exception:
            return {}
    return v if isinstance(v, dict) else {}

def init_db():
    conn = db()
    c = conn.cursor()
    c.execute('''CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT)''')
    c.execute('''CREATE TABLE IF NOT EXISTS users (
        id TEXT PRIMARY KEY, role TEXT, name TEXT, account TEXT, password TEXT,
        phone TEXT, student_id TEXT, class_id TEXT, teacher_id TEXT,
        total_lessons REAL DEFAULT 0, wx_openid TEXT, extra TEXT)''')
    c.execute('''CREATE TABLE IF NOT EXISTS classes (
        id TEXT PRIMARY KEY, name TEXT, teacher_id TEXT, assistant_id TEXT, curriculum_id TEXT DEFAULT 'C1', course TEXT, sort INTEGER DEFAULT 0, classroom TEXT)''')
    # 旧库兼容：补齐新增列
    cols = [row[1] for row in c.execute('PRAGMA table_info(classes)').fetchall()]
    if 'assistant_id' not in cols:
        c.execute('ALTER TABLE classes ADD COLUMN assistant_id TEXT')
    if 'curriculum_id' not in cols:
        c.execute("ALTER TABLE classes ADD COLUMN curriculum_id TEXT DEFAULT 'C1'")
    if 'classroom' not in cols:
        c.execute('ALTER TABLE classes ADD COLUMN classroom TEXT')
    # 旧库兼容：classes.course 历史上被重复 dumps，统一收敛成单层 JSON
    for row in c.execute('SELECT id, course FROM classes').fetchall():
        raw = row['course']
        norm = json.dumps(_course(raw), ensure_ascii=False)
        if raw != norm:
            c.execute('UPDATE classes SET course=? WHERE id=?', (norm, row['id']))
    c.execute('''CREATE TABLE IF NOT EXISTS records (
        id TEXT PRIMARY KEY, student_id TEXT, student_name TEXT, date TEXT, subject TEXT,
        unit_id TEXT, lesson INTEGER, teacher TEXT, teacher_id TEXT, class_id TEXT,
        start_time TEXT, end_time TEXT, duration INTEGER, time TEXT, created_at INTEGER, extra TEXT)''')
    c.execute('''CREATE TABLE IF NOT EXISTS notices (
        id TEXT PRIMARY KEY, target_role TEXT, target_id TEXT, type TEXT, title TEXT,
        date TEXT, lines TEXT, read INTEGER DEFAULT 0, created_at INTEGER)''')
    c.execute('''CREATE TABLE IF NOT EXISTS growth_posts (
        id TEXT PRIMARY KEY, student_id TEXT, date TEXT, text TEXT, author TEXT,
        fav_by TEXT, created_at INTEGER)''')
    c.execute('''CREATE TABLE IF NOT EXISTS albums (
        id TEXT PRIMARY KEY, student_id TEXT, title TEXT, date TEXT, media_count INTEGER,
        post_ids TEXT, created_at INTEGER)''')
    # 购课流水：跨端同步课时明细，换设备后仍能看到「什么时候买了多少课时」
    c.execute('''CREATE TABLE IF NOT EXISTS lesson_buys (
        id TEXT PRIMARY KEY, student_id TEXT, lessons REAL, kind TEXT, note TEXT, created_at INTEGER)''')
    # 首次：建管理员
    row = c.execute("SELECT v FROM meta WHERE k='initialized'").fetchone()
    if not row:
        c.execute("INSERT INTO users(id,role,name,account,password) VALUES(?,?,?,?,?)",
                  ('a1', 'admin', CFG['admin_name'], CFG['admin_account'], CFG['admin_password']))
        c.execute("INSERT INTO meta(k,v) VALUES('initialized',?)", (str(int(time.time())),))
    conn.commit()
    conn.close()

# ---------- 会话令牌 ----------
TOKENS = {}
TOKEN_LOCK = threading.Lock()

def new_token():
    t = uuid.uuid4().hex
    with TOKEN_LOCK:
        TOKENS[t] = time.time()
    return t

def check_token(t):
    if not t:
        return False
    with TOKEN_LOCK:
        if t not in TOKENS:
            return False
        # 30 天过期
        if time.time() - TOKENS[t] > 30 * 86400:
            TOKENS.pop(t, None)
            return False
        TOKENS[t] = time.time()
        return True

# ---------- HTTP 处理 ----------
class Handler(BaseHTTPRequestHandler):
    server_version = 'PipibiServer/1.0'

    def log_message(self, fmt, *args):
        sys.stderr.write("[%s] %s\n" % (self.log_date_time_string(), fmt % args))

    def _json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Access-Control-Allow-Origin', '*')
        self.send_header('Access-Control-Allow-Headers', 'Content-Type, Authorization')
        self.send_header('Access-Control-Allow-Methods', 'GET, POST, OPTIONS')
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self):
        try:
            n = int(self.headers.get('Content-Length', '0'))
            if n <= 0:
                return {}
            return json.loads(self.rfile.read(n).decode('utf-8'))
        except Exception:
            return {}

    def _auth(self):
        q = parse_qs(urlparse(self.path).query)
        tok = q.get('token', [None])[0]
        if not tok:
            h = self.headers.get('Authorization', '')
            if h.lower().startswith('bearer '):
                tok = h[7:].strip()
        return check_token(tok)

    def do_OPTIONS(self):
        self._json({})

    def do_GET(self):
        p = urlparse(self.path)
        path = p.path
        if path == '/api/health':
            return self._json({'ok': True, 'org': CFG['org_name'], 'ts': int(time.time())})
        if path == '/api/config':
            return self._json({'ok': True, 'org_name': CFG['org_name']})
        if path.startswith('/api/'):
            if not self._auth():
                return self._json({'ok': False, 'error': 'unauthorized'}, 401)
            return self.api_get(path, parse_qs(p.query))
        return self.serve_static(path)

    def do_POST(self):
        p = urlparse(self.path)
        path = p.path
        data = self._read_json()
        if path == '/api/login':
            # 无需统一访问密码：打开即用，直接进入系统账号登录页
            return self._json({'ok': True, 'token': new_token(), 'org_name': CFG['org_name']})
        if path.startswith('/api/'):
            if not self._auth():
                return self._json({'ok': False, 'error': 'unauthorized'}, 401)
            return self.api_post(path, data)
        return self._json({'ok': False, 'error': 'not found'}, 404)

    # ---------- 业务 API ----------
    def api_get(self, path, q):
        conn = db()
        c = conn.cursor()
        if path == '/api/snapshot':
            # 一次性拉取全部数据
            rev_row = c.execute("SELECT v FROM meta WHERE k='rev'").fetchone()
            rev = int(rev_row['v']) if rev_row else 0
            out = {
                'users': [dict(r) for r in c.execute('SELECT * FROM users')],
                'classes': [dict(r) for r in c.execute('SELECT * FROM classes ORDER BY sort')],
                'records': [dict(r) for r in c.execute('SELECT * FROM records ORDER BY created_at')],
                'notices': [dict(r) for r in c.execute('SELECT * FROM notices ORDER BY created_at DESC')],
                'growthPosts': [dict(r) for r in c.execute('SELECT * FROM growth_posts ORDER BY created_at DESC')],
                'albums': [dict(r) for r in c.execute('SELECT * FROM albums ORDER BY created_at DESC')],
                'lessonBuys': [dict(r) for r in c.execute('SELECT * FROM lesson_buys ORDER BY created_at')],
                'ts': rev
            }
            # 全局设置（如老带新赠送规则）
            row = c.execute("SELECT v FROM meta WHERE k='settings'").fetchone()
            try:
                out['settings'] = json.loads(row['v']) if row else {}
            except Exception:
                out['settings'] = {}
            # 用户行的 extra 可能是历史遗留的套娃 JSON，出口统一摊平成一层：
            # 既避免老客户端只剥一层读不到 totalLessons，也让回传体积不再膨胀
            for u in out['users']:
                flat = self._merge_extra(u)
                flat.pop('extra', None)
                u['extra'] = json.dumps(flat, ensure_ascii=False)
            for cl in out['classes']:
                cl['assistantId'] = cl.pop('assistant_id', '') or ''
                cl['curriculumId'] = cl.pop('curriculum_id', '') or 'C1'
                cl['classroom'] = cl.pop('classroom', '') or ''
                cl['course'] = _course(cl.get('course'))
            for r in out['growthPosts']:
                r['favBy'] = json.loads(r.pop('fav_by') or '[]')
            for r in out['albums']:
                r['postIds'] = json.loads(r.pop('post_ids') or '[]')
                r['mediaCount'] = r.pop('media_count')
            conn.close()
            return self._json({'ok': True, 'data': out})
        if path == '/api/ping':
            conn.close()
            return self._json({'ok': True, 'ts': int(time.time())})
        conn.close()
        return self._json({'ok': False, 'error': 'not found'}, 404)

    def api_post(self, path, data):
        conn = db()
        c = conn.cursor()
        if path == '/api/sync':
            # CAS 条件写入：base_ts 必须等于当前 rev，否则说明别的设备刚写过，
            # 拒绝覆盖并返回冲突，让前端重新拉取→三方合并→重试，绝不整库覆盖别人
            rev_row = c.execute("SELECT v FROM meta WHERE k='rev'").fetchone()
            cur_rev = int(rev_row['v']) if rev_row else 0
            base_ts = data.get('base_ts')
            if base_ts is not None:
                try:
                    if int(base_ts) != cur_rev:
                        conn.close()
                        return self._json({'ok': False, 'conflict': True, 'ts': cur_rev}, 409)
                except Exception:
                    conn.close()
                    return self._json({'ok': False, 'conflict': True, 'ts': cur_rev}, 409)
            ok = self.apply_snapshot(c, data)
            new_rev = cur_rev + 1
            c.execute("INSERT OR REPLACE INTO meta(k,v) VALUES('rev',?)", (str(new_rev),))
            conn.commit()
            conn.close()
            return self._json({'ok': ok, 'ts': new_rev})
        if path == '/api/user':
            u = data.get('user', {})
            uu = self._merge_extra(u)   # 顺手剥掉可能残留的 extra 套娃，避免写库时再套一层
            c.execute('''INSERT INTO users(id,role,name,account,password,phone,student_id,class_id,teacher_id,total_lessons,wx_openid,extra)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(id) DO UPDATE SET role=excluded.role,name=excluded.name,account=excluded.account,
                password=excluded.password,phone=excluded.phone,student_id=excluded.student_id,
                class_id=excluded.class_id,teacher_id=excluded.teacher_id,total_lessons=excluded.total_lessons,
                wx_openid=excluded.wx_openid,extra=excluded.extra''',
                (uu.get('id'), uu.get('role'), uu.get('name'), uu.get('account'), uu.get('password'),
                 uu.get('phone', ''), uu.get('studentId', ''), uu.get('classId', ''), uu.get('teacherId', ''),
                 uu.get('totalLessons', 0), uu.get('wxOpenid', ''), json.dumps(uu, ensure_ascii=False)))
            conn.commit(); conn.close()
            return self._json({'ok': True})
        if path == '/api/user/delete':
            c.execute('DELETE FROM users WHERE id=?', (data.get('id'),))
            conn.commit(); conn.close()
            return self._json({'ok': True})
        if path == '/api/class':
            cl = data.get('class', {})
            course = cl.get('course') or {}
            c.execute('''INSERT INTO classes(id,name,teacher_id,assistant_id,curriculum_id,course,sort,classroom) VALUES(?,?,?,?,?,?,?,?)
                ON CONFLICT(id) DO UPDATE SET name=excluded.name,teacher_id=excluded.teacher_id,
                assistant_id=excluded.assistant_id,curriculum_id=excluded.curriculum_id,
                course=excluded.course,sort=excluded.sort,classroom=excluded.classroom''',
                (cl.get('id'), cl.get('name'), cl.get('teacherId',''), cl.get('assistantId',''),
                 cl.get('curriculumId') or 'C1', json.dumps(_course(course), ensure_ascii=False), cl.get('sort',0), cl.get('classroom','')))
            conn.commit(); conn.close()
            return self._json({'ok': True})
        if path == '/api/class/delete':
            c.execute('DELETE FROM classes WHERE id=?', (data.get('id'),))
            conn.commit(); conn.close()
            return self._json({'ok': True})
        if path == '/api/checkin':
            r = self._merge_extra(data.get('record', {}))
            c.execute('''INSERT INTO records(id,student_id,student_name,date,subject,unit_id,lesson,teacher,teacher_id,class_id,start_time,end_time,duration,time,created_at,extra)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(id) DO UPDATE SET student_name=excluded.student_name,duration=excluded.duration''',
                (r.get('id'), r.get('studentId'), r.get('studentName',''), r.get('date',''), r.get('subject',''),
                 r.get('unitId',''), r.get('lesson',0), r.get('teacher',''), r.get('teacherId',''), r.get('classId',''),
                 r.get('startTime',''), r.get('endTime',''), r.get('duration',60), r.get('time',''),
                 r.get('createdAt', int(time.time()*1000)), json.dumps(r, ensure_ascii=False)))
            conn.commit(); conn.close()
            return self._json({'ok': True})
        if path == '/api/checkin/delete':
            ids = data.get('ids') or []
            if ids:
                c.executemany('DELETE FROM records WHERE id=?', [(i,) for i in ids])
                conn.commit()
            conn.close()
            return self._json({'ok': True, 'deleted': len(ids)})
        if path == '/api/growth':
            p = data.get('post', {})
            c.execute('''INSERT INTO growth_posts(id,student_id,date,text,author,fav_by,created_at)
                VALUES(?,?,?,?,?,?,?)
                ON CONFLICT(id) DO UPDATE SET text=excluded.text,fav_by=excluded.fav_by''',
                (p.get('id'), p.get('studentId'), p.get('date',''), p.get('text',''), p.get('author',''),
                 json.dumps(p.get('favBy', []), ensure_ascii=False), p.get('createdAt', int(time.time()*1000))))
            conn.commit(); conn.close()
            return self._json({'ok': True})
        if path == '/api/growth/delete':
            c.execute('DELETE FROM growth_posts WHERE id=?', (data.get('id'),))
            conn.commit(); conn.close()
            return self._json({'ok': True})
        if path == '/api/album':
            a = data.get('album', {})
            c.execute('''INSERT INTO albums(id,student_id,title,date,media_count,post_ids,created_at)
                VALUES(?,?,?,?,?,?,?)
                ON CONFLICT(id) DO UPDATE SET title=excluded.title,media_count=excluded.media_count''',
                (a.get('id'), a.get('studentId'), a.get('title',''), a.get('date',''),
                 a.get('mediaCount',0), json.dumps(a.get('postIds',[])), a.get('createdAt', int(time.time()*1000))))
            conn.commit(); conn.close()
            return self._json({'ok': True})
        if path == '/api/notice':
            n = data.get('notice', {})
            c.execute('''INSERT INTO notices(id,target_role,target_id,type,title,date,lines,read,created_at)
                VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET read=excluded.read''',
                (n.get('id'), n.get('targetRole',''), n.get('targetId',''), n.get('type',''), n.get('title',''),
                 n.get('date',''), json.dumps(n.get('lines',[]), ensure_ascii=False), n.get('read',0) and 1 or 0,
                 n.get('createdAt', int(time.time()*1000))))
            conn.commit(); conn.close()
            return self._json({'ok': True})
        if path == '/api/notice/readall':
            c.execute('UPDATE notices SET read=1 WHERE target_role=? AND (target_id=? OR target_id=?)',
                      (data.get('role',''), data.get('id',''), ''))
            conn.commit(); conn.close()
            return self._json({'ok': True})
        conn.close()
        return self._json({'ok': False, 'error': 'not found'}, 404)

    @staticmethod
    def _unwrap_extra(raw, max_depth=6):
        """历史数据里 extra 会被层层套娃（每轮同步把上一轮的 extra 字符串又包进新的 extra），
        最外层往往是后来写坏的 0/空值，真实值藏在最里层。
        这里递归剥到底，再按「外层优先、但空值/0 让位给内层」摊平，
        并且**不保留 extra 键本身** —— 否则下一轮同步会再套一层，越滚越深。"""
        layers = []
        cur = raw
        for _ in range(max_depth):
            if isinstance(cur, str):
                s = cur.strip()
                if not s.startswith('{'):
                    break
                try:
                    cur = json.loads(s)
                except Exception:
                    break
            if not isinstance(cur, dict):
                break
            layers.append(cur)
            nxt = cur.get('extra')
            if nxt in (None, ''):
                break
            cur = nxt

        def _has(v):
            return v not in (None, '', 0, '0') and v is not False

        out = {}
        for layer in reversed(layers):
            for k, v in layer.items():
                if k == 'extra':
                    continue
                if not _has(v) and _has(out.get(k)):
                    continue
                out[k] = v
        return out

    @classmethod
    def _merge_extra(cls, row):
        """行里列可能为空（历史数据被 snake_case 覆盖过），统一用 extra 里的 camelCase 补全"""
        if not isinstance(row, dict):
            return {}
        merged = cls._unwrap_extra(row.get('extra'))
        for k, v in row.items():
            if k == 'extra':
                continue
            if v not in (None, ''):
                merged[k] = v
        # snake_case → camelCase 兜底
        alias = {'student_id': 'studentId', 'class_id': 'classId', 'teacher_id': 'teacherId',
                 'student_name': 'studentName', 'unit_id': 'unitId', 'start_time': 'startTime',
                 'end_time': 'endTime', 'created_at': 'createdAt', 'total_lessons': 'totalLessons',
                 'fav_by': 'favBy', 'media_count': 'mediaCount', 'post_ids': 'postIds'}
        for sk, ck in alias.items():
            if merged.get(ck) in (None, '') and merged.get(sk) not in (None, ''):
                merged[ck] = merged[sk]
        merged.pop('extra', None)
        return merged

    def apply_snapshot(self, c, data):
        """全量替换数据（供首次初始化/重置）"""
        users = data.get('users') or []
        classes = data.get('classes') or []
        records = data.get('records') or []
        notices = data.get('notices') or []
        posts = data.get('growthPosts') or []
        albums = data.get('albums') or []
        # 旧版前端不认识 lessonBuys，不会带这个字段。若此时照样清表，
        # 升级瞬间所有购课流水就会被抹掉，所以只在字段存在时才整体替换
        has_buys = 'lessonBuys' in data
        buys = data.get('lessonBuys') or []
        if not isinstance(users, list) or not isinstance(classes, list):
            return False
        c.execute('DELETE FROM users'); c.execute('DELETE FROM classes')
        c.execute('DELETE FROM records'); c.execute('DELETE FROM notices')
        c.execute('DELETE FROM growth_posts'); c.execute('DELETE FROM albums')
        if has_buys:
            c.execute('DELETE FROM lesson_buys')
        for u in users:
            uu = self._merge_extra(u)
            c.execute('INSERT OR REPLACE INTO users(id,role,name,account,password,phone,student_id,class_id,teacher_id,total_lessons,wx_openid,extra) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
                      (uu.get('id'), uu.get('role'), uu.get('name'), uu.get('account'), uu.get('password'),
                       uu.get('phone',''), uu.get('studentId',''), uu.get('classId',''), uu.get('teacherId',''),
                       uu.get('totalLessons',0), uu.get('wxOpenid',''), json.dumps(uu, ensure_ascii=False)))
        for i, cl in enumerate(classes):
            cc = self._merge_extra(cl)
            c.execute('INSERT OR REPLACE INTO classes(id,name,teacher_id,assistant_id,curriculum_id,course,sort,classroom) VALUES(?,?,?,?,?,?,?,?)',
                      (cc.get('id'), cc.get('name'), cc.get('teacherId',''), cc.get('assistantId',''),
                       cc.get('curriculumId') or 'C1', json.dumps(_course(cc.get('course')), ensure_ascii=False), cc.get('sort', i), cc.get('classroom','')))
        for r in records:
            rr = self._merge_extra(r)
            c.execute('INSERT OR REPLACE INTO records(id,student_id,student_name,date,subject,unit_id,lesson,teacher,teacher_id,class_id,start_time,end_time,duration,time,created_at,extra) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                      (rr.get('id'), rr.get('studentId'), rr.get('studentName',''), rr.get('date',''), rr.get('subject',''),
                       rr.get('unitId',''), rr.get('lesson',0), rr.get('teacher',''), rr.get('teacherId',''), rr.get('classId',''),
                       rr.get('startTime',''), rr.get('endTime',''), rr.get('duration',60), rr.get('time',''),
                       rr.get('createdAt', int(time.time()*1000)), json.dumps(rr, ensure_ascii=False)))
        for n in notices:
            c.execute('INSERT OR REPLACE INTO notices(id,target_role,target_id,type,title,date,lines,read,created_at) VALUES(?,?,?,?,?,?,?,?,?)',
                      (n.get('id'), n.get('targetRole',''), n.get('targetId',''), n.get('type',''), n.get('title',''),
                       n.get('date',''), json.dumps(n.get('lines',[]), ensure_ascii=False), n.get('read',0) and 1 or 0,
                       n.get('createdAt', int(time.time()*1000))))
        for p in posts:
            pp = self._merge_extra(p)
            c.execute('INSERT OR REPLACE INTO growth_posts(id,student_id,date,text,author,fav_by,created_at) VALUES(?,?,?,?,?,?,?)',
                      (pp.get('id'), pp.get('studentId'), pp.get('date',''), pp.get('text',''), pp.get('author',''),
                       json.dumps(pp.get('favBy', []), ensure_ascii=False), pp.get('createdAt', int(time.time()*1000))))
        for a in albums:
            c.execute('INSERT OR REPLACE INTO albums(id,student_id,title,date,media_count,post_ids,created_at) VALUES(?,?,?,?,?,?,?)',
                      (a.get('id'), a.get('studentId'), a.get('title',''), a.get('date',''), a.get('mediaCount',0),
                       json.dumps(a.get('postIds',[])), a.get('createdAt', int(time.time()*1000))))
        for b in (buys if has_buys else []):
            if not isinstance(b, dict) or not b.get('id'):
                continue
            c.execute('INSERT OR REPLACE INTO lesson_buys(id,student_id,lessons,kind,note,created_at) VALUES(?,?,?,?,?,?)',
                      (b.get('id'), b.get('studentId', '') or b.get('student_id', ''),
                       b.get('lessons', 0) or 0, b.get('kind', 'buy') or 'buy',
                       b.get('note', '') or '', b.get('createdAt', 0) or b.get('created_at', 0) or 0))
        settings = data.get('settings')
        if isinstance(settings, dict):
            c.execute("INSERT OR REPLACE INTO meta(k,v) VALUES('settings',?)",
                      (json.dumps(settings, ensure_ascii=False),))
        return True

    def serve_static(self, path):
        if path == '/' or path == '':
            path = '/index.html'
        # 安全：禁止路径穿越
        rel = unquote(path).lstrip('/')
        full = os.path.normpath(os.path.join(WWW, rel))
        if not full.startswith(WWW):
            return self._json({'ok': False, 'error': 'forbidden'}, 403)
        if not os.path.isfile(full):
            return self._json({'ok': False, 'error': 'not found'}, 404)
        ext = os.path.splitext(full)[1].lower()
        mime = {'.html': 'text/html; charset=utf-8', '.png': 'image/png', '.jpg': 'image/jpeg',
                '.jpeg': 'image/jpeg', '.gif': 'image/gif', '.css': 'text/css; charset=utf-8',
                '.js': 'application/javascript; charset=utf-8', '.json': 'application/json; charset=utf-8',
                '.ico': 'image/x-icon'}.get(ext, 'application/octet-stream')
        try:
            accept = self.headers.get('Accept-Encoding', '')
            can_gzip = (ext in ('.html', '.css', '.js', '.json', '.svg')) and 'gzip' in accept
            # 缓存键带上 mtime/size：文件更新后自动失效，避免改完前端还要重启服务
            try:
                _st = os.stat(full)
                gz_key = (full, can_gzip, _st.st_mtime, _st.st_size)
            except OSError:
                gz_key = (full, can_gzip)
            # 缓存：静态文件读盘+gzip 只做一次；etag 让浏览器二次访问走 304，公网沙箱带宽很窄，这点很关键
            with STATIC_CACHE_LOCK:
                cached = STATIC_CACHE.get(gz_key)
            if cached is None:
                with open(full, 'rb') as f:
                    body = f.read()
                if can_gzip and len(body) > 1024:
                    body = gzip.compress(body, compresslevel=6)
                etag = hashlib.md5(body).hexdigest()
                cached = (body, etag)
                with STATIC_CACHE_LOCK:
                    STATIC_CACHE[gz_key] = cached
            body, etag = cached
            req_etag = self.headers.get('If-None-Match', '')
            if req_etag and req_etag == etag:
                self.send_response(304)
                self.send_header('ETag', etag)
                self.send_header('Cache-Control', 'public, max-age=60, must-revalidate')
                self.send_header('Vary', 'Accept-Encoding')
                self.end_headers()
                return
            self.send_response(200)
            self.send_header('Content-Type', mime)
            self.send_header('Content-Length', str(len(body)))
            if can_gzip:
                self.send_header('Content-Encoding', 'gzip')
            self.send_header('ETag', etag)
            self.send_header('Vary', 'Accept-Encoding')
            self.send_header('Cache-Control', 'public, max-age=60, must-revalidate')
            self.end_headers()
            self.wfile.write(body)
        except Exception as e:
            self._json({'ok': False, 'error': str(e)}, 500)

def main():
    init_db()
    srv = ThreadingHTTPServer(('0.0.0.0', PORT), Handler)
    print('=' * 50)
    print('pipibi 培训系统后端已启动')
    print('本机访问: http://127.0.0.1:%d/' % PORT)
    print('局域网访问: http://<本机IP>:%d/' % PORT)
    print('数据文件: %s' % DB_PATH)
    print('=' * 50)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print('\n已停止')
        srv.shutdown()

if __name__ == '__main__':
    main()
