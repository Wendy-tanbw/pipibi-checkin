#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
pipibi 培训系统 - 共享后端
零依赖：Python 标准库 http.server + sqlite3
功能：统一访问密码、会话令牌、用户/班级/学生/签到/成长/通知 数据同步、静态文件服务
数据从零开始：首次启动自动建空库 + 管理员账号
"""
import os, sys, json, time, uuid, hashlib, sqlite3, threading, gzip, hmac, secrets, copy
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

# ---------- 密码哈希（PBKDF2-HMAC-SHA256，标准库实现） ----------
# 格式：pbkdf2_sha256$迭代次数$salt(hex)$digest(hex)
# 旧库里是明文，首次成功登录后自动升级为哈希；verify_password 同时兼容两种格式。
PBKDF2_ITER = 210000

def hash_password(password, iterations=PBKDF2_ITER):
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac('sha256', str(password if password is not None else '').encode('utf-8'), salt, iterations)
    return 'pbkdf2_sha256$%d$%s$%s' % (iterations, salt.hex(), digest.hex())

def verify_password(stored, password):
    """返回 (是否通过, 是否需要升级为哈希)。登记密码一律不在日志/响应中回显。"""
    pw = '' if password is None else str(password)
    if not stored:
        return False, False
    if isinstance(stored, str) and stored.startswith('pbkdf2_sha256$'):
        try:
            _, it, salt_hex, digest_hex = stored.split('$', 3)
            calc = hashlib.pbkdf2_hmac('sha256', pw.encode('utf-8'), bytes.fromhex(salt_hex), int(it))
            return hmac.compare_digest(calc.hex(), digest_hex), False
        except Exception:
            return False, False
    # 兼容旧明文密码：常数时间比较，成功则标记为需要升级
    ok = hmac.compare_digest(str(stored), pw)
    return ok, ok

def normalize_pw(u):
    """把用户对象里的明文 password 升级为哈希（供快照写入前调用）。"""
    if isinstance(u, dict) and u.get('password'):
        u['password'] = hash_password(u['password'])
    return u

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
    c.execute('''CREATE TABLE IF NOT EXISTS sessions (
        token TEXT PRIMARY KEY, uid TEXT, role TEXT, name TEXT, created_at INTEGER, last_at INTEGER)''')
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
                  ('a1', 'admin', CFG['admin_name'], CFG['admin_account'], hash_password(CFG['admin_password'])))
        c.execute("INSERT INTO meta(k,v) VALUES('initialized',?)", (str(int(time.time())),))
    conn.commit()
    conn.close()

# ---------- 会话令牌：绑定用户身份，重启后仍有效 ----------
TOKEN_LOCK = threading.Lock()
TOKEN_TTL = 30 * 86400

def new_token(uid, role, name):
    """签发绑定用户身份的随机令牌；旧版裸时间戳令牌一律不再接受。"""
    t = secrets.token_urlsafe(32)
    now = int(time.time())
    with TOKEN_LOCK:
        conn = db()
        conn.execute('INSERT INTO sessions(token,uid,role,name,created_at,last_at) VALUES(?,?,?,?,?,?)',
                     (t, uid, role, name, now, now))
        conn.commit()
        conn.close()
    return t

def check_token(t):
    """校验令牌并返回身份 {uid, role, name}，失败返回 None。"""
    if not t or not isinstance(t, str) or len(t) < 20:
        return None
    now = int(time.time())
    with TOKEN_LOCK:
        conn = db()
        row = conn.execute('SELECT * FROM sessions WHERE token=?', (t,)).fetchone()
        if not row or now - int(row['last_at'] or 0) > TOKEN_TTL:
            if row:
                conn.execute('DELETE FROM sessions WHERE token=?', (t,))
                conn.commit()
            conn.close()
            return None
        conn.execute('UPDATE sessions SET last_at=? WHERE token=?', (now, t))
        conn.commit()
        conn.close()
        return {'uid': row['uid'], 'role': row['role'], 'name': row['name']}

def revoke_token(t):
    if not t:
        return
    with TOKEN_LOCK:
        conn = db()
        conn.execute('DELETE FROM sessions WHERE token=?', (t,))
        conn.commit()
        conn.close()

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
        self.ident = check_token(tok)
        self.token = tok
        return self.ident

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
            ident = self._auth()
            if not ident:
                return self._json({'ok': False, 'error': 'unauthorized'}, 401)
            return self.api_get(path, parse_qs(p.query), ident)
        return self.serve_static(path)

    def do_POST(self):
        p = urlparse(self.path)
        path = p.path
        data = self._read_json()
        if path == '/api/login':
            return self.api_login(data)
        if path == '/api/logout':
            tok = (self.headers.get('Authorization', '')[7:].strip()
                   if self.headers.get('Authorization', '').lower().startswith('bearer ') else None)
            if not tok:
                tok = parse_qs(p.query).get('token', [None])[0]
            revoke_token(tok)
            return self._json({'ok': True})
        if path.startswith('/api/'):
            ident = self._auth()
            if not ident:
                return self._json({'ok': False, 'error': 'unauthorized'}, 401)
            return self.api_post(path, data, ident)
        return self._json({'ok': False, 'error': 'not found'}, 404)

    def api_login(self, data):
        """真正的账号密码校验：只认 users 表，失败一律 401，不泄漏账号是否存在。"""
        account = str(data.get('account') or '').strip()
        password = data.get('password')
        if not account or password is None or str(password) == '':
            return self._json({'ok': False, 'error': 'invalid credentials'}, 401)
        conn = db()
        c = conn.cursor()
        # 管理员/老师按 account 精确匹配；学生按手机号优先，兼容姓名/学号
        row = c.execute('SELECT * FROM users WHERE account=?', (account,)).fetchone()
        if not row:
            row = c.execute("SELECT * FROM users WHERE role='student' AND phone=?", (account,)).fetchone()
        if not row:
            row = c.execute('SELECT * FROM users WHERE phone=? OR student_id=?', (account, account)).fetchone()
        if not row:
            row = c.execute('SELECT * FROM users WHERE name=?', (account,)).fetchone()
        ok, need_upgrade = verify_password(row['password'], password) if row else (False, False)
        if not ok:
            conn.close()
            return self._json({'ok': False, 'error': 'invalid credentials'}, 401)
        if need_upgrade:
            # 明文密码首次登录成功即升级为哈希，原明文从库中消失
            c.execute('UPDATE users SET password=? WHERE id=?', (hash_password(password), row['id']))
            conn.commit()
        conn.close()
        token = new_token(row['id'], row['role'], row['name'])
        return self._json({
            'ok': True, 'token': token, 'role': row['role'],
            'user': {'id': row['id'], 'name': row['name'], 'roleType': None},
            'org_name': CFG['org_name']
        })

    # ---------- 数据可见范围 ----------
    @staticmethod
    def scope_for(c, ident):
        """按 token 身份算出可见班级/学生集合；管理员返回 all=True。"""
        role, uid = ident.get('role'), ident.get('uid')
        if role == 'admin':
            return {'all': True, 'classIds': None, 'studentIds': None}
        class_rows = [dict(r) for r in c.execute('SELECT id, teacher_id, assistant_id FROM classes')]
        if role == 'teacher':
            cids = set(r['id'] for r in class_rows
                       if r.get('teacher_id') == uid or r.get('assistant_id') == uid)
        elif role == 'student':
            me = c.execute('SELECT class_id FROM users WHERE id=?', (uid,)).fetchone()
            cids = set([me['class_id']]) if me and me['class_id'] else set()
        else:
            cids = set()
        if role == 'student':
            sids = set([uid])
        elif cids:
            marks = ','.join('?' * len(cids))
            sids = set(r['id'] for r in c.execute(
                "SELECT id FROM users WHERE role='student' AND class_id IN (%s)" % marks, tuple(cids)))
        else:
            sids = set()
        return {'all': False, 'classIds': cids, 'studentIds': sids}

    @staticmethod
    def filter_snapshot(out, ident, scope):
        """服务端下发前按角色裁剪数据，并彻底移除 password 字段。"""
        role, uid = ident.get('role'), ident.get('uid')
        def clean(u):
            u = dict(u)
            u.pop('password', None)
            u.pop('wx_openid', None)
            return u
        if scope.get('all'):
            out['users'] = [clean(u) for u in out.get('users', [])]
        else:
            cids, sids = scope['classIds'], scope['studentIds']
            users = []
            for u in out.get('users', []):
                ur = u.get('role')
                if ur == 'admin' or ur == 'teacher':
                    users.append(clean(u))          # 名单/排课需要老师姓名，但绝不带密码
                elif u.get('id') in sids:
                    users.append(clean(u))
            out['users'] = users
            out['classes'] = [c for c in out.get('classes', []) if c.get('id') in cids]
            out['records'] = [r for r in out.get('records', []) if r.get('student_id') in sids]
            out['growthPosts'] = [p for p in out.get('growthPosts', []) if p.get('student_id') in sids]
            out['albums'] = [a for a in out.get('albums', []) if a.get('student_id') in sids]
            out['lessonBuys'] = [b for b in out.get('lessonBuys', []) if b.get('student_id') in sids]
            out['notices'] = [n for n in out.get('notices', []) if (
                (n.get('target_role') == role and n.get('target_id') in ('', uid))
                or (role == 'teacher' and n.get('target_role') == 'student' and n.get('target_id') in sids)
            )]
            st = out.get('settings')
            if isinstance(st, dict) and isinstance(st.get('leaves'), list):
                st['leaves'] = [l for l in st['leaves'] if l.get('studentId') in sids]
            elif isinstance(st, dict):
                raw = st.get('leaves')
                if raw:
                    try:
                        leaves = json.loads(raw) if isinstance(raw, str) else raw
                        st['leaves'] = [l for l in leaves if l.get('studentId') in sids]
                    except Exception:
                        st['leaves'] = []
        return out

    # ---------- 业务 API ----------
    def api_get(self, path, q, ident):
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
            scope = self.scope_for(c, ident)
            out = self.filter_snapshot(out, ident, scope)
            conn.close()
            return self._json({'ok': True, 'data': out})
        if path == '/api/ping':
            conn.close()
            return self._json({'ok': True, 'ts': int(time.time())})
        conn.close()
        return self._json({'ok': False, 'error': 'not found'}, 404)

    def api_post(self, path, data, ident):
        conn = db()
        c = conn.cursor()
        role = ident.get('role')
        if role not in ('admin', 'teacher', 'student'):
            conn.close()
            return self._json({'ok': False, 'error': 'forbidden'}, 403)
        if path == '/api/password':
            # 修改密码只在服务端完成：旧密码哈希校验，新密码哈希入库
            old, new = data.get('old'), data.get('new')
            if not new or str(new) == '':
                conn.close()
                return self._json({'ok': False, 'error': 'new password required'}, 400)
            row = c.execute('SELECT password FROM users WHERE id=?', (ident.get('uid'),)).fetchone()
            ok, _ = verify_password(row['password'], old) if row else (False, False)
            if not ok:
                conn.close()
                return self._json({'ok': False, 'error': 'invalid credentials'}, 401)
            c.execute('UPDATE users SET password=? WHERE id=?',
                      (hash_password(new), ident.get('uid')))
            conn.commit(); conn.close()
            return self._json({'ok': True})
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
            # 只有管理员可以整库替换；老师/学生的推送先做服务端受控合并，
            # 防止篡改前端 db 后越权改账号、课时或他人班级数据
            payload = data if role == 'admin' else self.scoped_sync(c, ident, data)
            ok = self.apply_snapshot(c, payload)
            new_rev = cur_rev + 1
            c.execute("INSERT OR REPLACE INTO meta(k,v) VALUES('rev',?)", (str(new_rev),))
            conn.commit()
            conn.close()
            return self._json({'ok': ok, 'ts': new_rev})
        # 以下是细粒度写接口：学生一律禁止；老师仅允许写自己班签到
        if role == 'student':
            conn.close()
            return self._json({'ok': False, 'error': 'forbidden'}, 403)

        if path == '/api/user':
            if role != 'admin':
                conn.close(); return self._json({'ok': False, 'error': 'forbidden'}, 403)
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
            if role != 'admin':
                conn.close(); return self._json({'ok': False, 'error': 'forbidden'}, 403)
            c.execute('DELETE FROM users WHERE id=?', (data.get('id'),))
            conn.commit(); conn.close()
            return self._json({'ok': True})
        if path in ('/api/class', '/api/class/delete'):
            if role != 'admin':
                conn.close(); return self._json({'ok': False, 'error': 'forbidden'}, 403)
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
        if path in ('/api/checkin', '/api/checkin/delete'):
            scope = self.scope_for(c, ident)
            sids = scope.get('studentIds') or set()
            # 老师只允许操作自己班学生的签到
            if role == 'teacher':
                check_ids = ([data.get('record', {}).get('studentId')] if path == '/api/checkin'
                             else list(data.get('ids') or []))
                rows = [dict(x) for x in c.execute('SELECT id, student_id FROM records')]
                by_id = {r['id']: r.get('student_id') for r in rows}
                targets = (check_ids if path == '/api/checkin'
                           else [by_id.get(i) for i in check_ids])
                if any(s not in sids for s in targets):
                    conn.close(); return self._json({'ok': False, 'error': 'forbidden'}, 403)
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
        if path.startswith('/api/growth') or path == '/api/album' or path.startswith('/api/notice'):
            if role != 'admin':
                conn.close(); return self._json({'ok': False, 'error': 'forbidden'}, 403)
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
                 'fav_by': 'favBy', 'media_count': 'mediaCount', 'post_ids': 'postIds',
                 'assistant_id': 'assistantId', 'target_role': 'targetRole', 'target_id': 'targetId',
                 'wx_openid': 'wxOpenid'}
        for sk, ck in alias.items():
            if merged.get(ck) in (None, '') and merged.get(sk) not in (None, ''):
                merged[ck] = merged[sk]
        merged.pop('extra', None)
        return merged

    @staticmethod
    def authoritative_state(c):
        """服务端权威全量状态（未过滤、未脱敏），用于非管理员的受控合并。"""
        settings = {}
        row = c.execute("SELECT v FROM meta WHERE k='settings'").fetchone()
        try:
            settings = json.loads(row['v']) if row else {}
        except Exception:
            settings = {}
        if not isinstance(settings, dict):
            settings = {}
        return {
            'users': [dict(r) for r in c.execute('SELECT * FROM users')],
            'classes': [dict(r) for r in c.execute('SELECT * FROM classes')],
            'records': [dict(r) for r in c.execute('SELECT * FROM records')],
            'notices': [dict(r) for r in c.execute('SELECT * FROM notices')],
            'growthPosts': [dict(r) for r in c.execute('SELECT * FROM growth_posts')],
            'albums': [dict(r) for r in c.execute('SELECT * FROM albums')],
            'lessonBuys': [dict(r) for r in c.execute('SELECT * FROM lesson_buys')],
            'settings': settings
        }

    @staticmethod
    def _as_front_rows(rows, kind):
        """把数据库行转成前端快照使用的 camelCase 结构。"""
        out = []
        for row in rows:
            r = dict(row)
            extra_raw = r.pop('extra', None)
            extra = {}
            if extra_raw:
                try:
                    extra = json.loads(extra_raw) if isinstance(extra_raw, str) else extra_raw
                except Exception:
                    extra = {}
            if kind == 'user':
                d = {
                    'id': r.get('id'), 'role': r.get('role'), 'name': r.get('name'),
                    'account': r.get('account'), 'password': r.get('password') or '',
                    'phone': r.get('phone') or '', 'studentId': r.get('student_id') or '',
                    'classId': r.get('class_id') or '', 'teacherId': r.get('teacher_id') or '',
                    'totalLessons': r.get('total_lessons') or 0, 'wxOpenid': r.get('wx_openid') or ''
                }
            elif kind == 'class':
                d = {'id': r.get('id'), 'name': r.get('name'), 'teacherId': r.get('teacher_id') or '',
                     'assistantId': r.get('assistant_id') or '', 'curriculumId': r.get('curriculum_id') or 'C1',
                     'classroom': r.get('classroom') or '', 'course': _course(r.get('course'))}
            elif kind == 'record':
                d = dict(r)
                for sk, ck in (('student_id', 'studentId'), ('student_name', 'studentName'),
                               ('unit_id', 'unitId'), ('teacher_id', 'teacherId'), ('class_id', 'classId'),
                               ('start_time', 'startTime'), ('end_time', 'endTime'), ('created_at', 'createdAt')):
                    d[ck] = d.pop(sk, extra.get(ck, ''))
            elif kind == 'post':
                d = {'id': r.get('id'), 'studentId': r.get('student_id') or '', 'date': r.get('date') or '',
                     'text': r.get('text') or '', 'author': r.get('author') or '',
                     'createdAt': r.get('created_at') or 0}
                try:
                    d['favBy'] = json.loads(r.get('fav_by') or '[]')
                except Exception:
                    d['favBy'] = []
            elif kind == 'album':
                d = {'id': r.get('id'), 'studentId': r.get('student_id') or '', 'title': r.get('title') or '',
                     'date': r.get('date') or '', 'mediaCount': r.get('media_count') or 0,
                     'createdAt': r.get('created_at') or 0}
                try:
                    d['postIds'] = json.loads(r.get('post_ids') or '[]')
                except Exception:
                    d['postIds'] = []
            elif kind == 'buy':
                d = {'id': r.get('id'), 'studentId': r.get('student_id') or '', 'lessons': r.get('lessons') or 0,
                     'kind': r.get('kind') or 'buy', 'note': r.get('note') or '', 'createdAt': r.get('created_at') or 0}
            else:
                d = dict(r)
            for k, v in extra.items():
                if k not in ('extra',) and d.get(k) in (None, '', 0, '0') and v not in (None, '', 0, '0'):
                    d[k] = v
            out.append(d)
        return out

    def scoped_sync(self, c, ident, data):
        """非管理员的受控合并：只接受角色范围内的改动，其余以服务端权威状态为准。

        客户端仍然推送整份 db，但这里不信任它的"全量"语义：
        - 账号/班级/课时流水/积分规则等，老师与学生一律无权改动；
        - 老师只能改自己班的签到、成长、请假审批与自己的通知已读；
        - 学生只能提交自己的请假与自己的通知已读。
        """
        role, uid = ident.get('role'), ident.get('uid')
        auth = self.authoritative_state(c)
        scope = self.scope_for(c, ident)
        cids, sids = scope.get('classIds') or set(), scope.get('studentIds') or set()

        merged = {
            'users': self._as_front_rows(auth['users'], 'user'),
            'classes': self._as_front_rows(auth['classes'], 'class'),
            'lessonBuys': self._as_front_rows(auth['lessonBuys'], 'buy'),
            'notices': auth['notices'],
            'records': self._as_front_rows(auth['records'], 'record'),
            'growthPosts': self._as_front_rows(auth['growthPosts'], 'post'),
            'albums': self._as_front_rows(auth['albums'], 'album'),
            'settings': copy.deepcopy(auth['settings'])
        }

        def idx(rows):
            return {str(r.get('id')): r for r in rows if isinstance(r, dict) and r.get('id')}

        in_rec = idx(data.get('records') or [])
        in_posts = idx(data.get('growthPosts') or [])
        in_albums = idx(data.get('albums') or [])
        cur_rec, cur_posts, cur_albums = idx(merged['records']), idx(merged['growthPosts']), idx(merged['albums'])

        if role == 'teacher':
            # 签到：范围内新增/更新；范围内的删除也允许（老师撤销自己的点名）
            keep = []
            for r in merged['records']:
                sid = str(r.get('studentId') or r.get('student_id') or '')
                if sid not in sids:
                    keep.append(r); continue
                rid = str(r.get('id'))
                if rid in in_rec:
                    keep.append(in_rec[rid])
            for rid, r in in_rec.items():
                sid = str(r.get('studentId') or r.get('student_id') or '')
                if rid not in cur_rec and sid in sids:
                    keep.append(r)
            merged['records'] = keep
            # 成长/相册同理
            for key, incoming, current in (('growthPosts', in_posts, cur_posts), ('albums', in_albums, cur_albums)):
                keep = []
                for r in merged[key]:
                    sid = str(r.get('studentId') or r.get('student_id') or '')
                    if sid not in sids:
                        keep.append(r); continue
                    rid = str(r.get('id'))
                    if rid in incoming:
                        keep.append(incoming[rid])
                for rid, r in incoming.items():
                    sid = str(r.get('studentId') or r.get('student_id') or '')
                    if rid not in current and sid in sids:
                        keep.append(r)
                merged[key] = keep
        # student 的 records/growthPosts/albums 完全不采纳

        # 通知：只接受"已读"标记变化，且只针对发给本人/本人班级的通知
        in_notice = idx(data.get('notices') or [])
        keep_notices = []
        for n in merged['notices']:
            nid = str(n.get('id'))
            incoming = in_notice.get(nid)
            allowed = (n.get('target_role') == role and n.get('target_id') in ('', uid)) or (
                role == 'teacher' and n.get('target_role') == 'student' and n.get('target_id') in sids)
            if allowed and incoming is not None:
                n = dict(n); n['read'] = 1 if incoming.get('read') else 0
            keep_notices.append(n)
        merged['notices'] = keep_notices

        # 请假：settings.leaves 只接受范围内条目；老师可改状态，学生只能新增/维护自己的申请
        leaves = None
        st_in = data.get('settings')
        if isinstance(st_in, dict) and 'leaves' in st_in:
            raw = st_in.get('leaves')
            try:
                leaves = json.loads(raw) if isinstance(raw, str) else raw
            except Exception:
                leaves = []
        if isinstance(leaves, list):
            cur_leaves = merged['settings'].get('leaves') or []
            if isinstance(cur_leaves, str):
                try: cur_leaves = json.loads(cur_leaves)
                except Exception: cur_leaves = []
            by_id = {str(l.get('id')): l for l in cur_leaves if isinstance(l, dict) and l.get('id')}
            keep_leaves = []
            for l in cur_leaves:
                if not isinstance(l, dict): continue
                sid = str(l.get('studentId') or '')
                if sid not in sids:
                    keep_leaves.append(l); continue
                inc = next((x for x in leaves if isinstance(x, dict) and str(x.get('id')) == str(l.get('id'))), None)
                if not inc:
                    keep_leaves.append(l); continue
                if role == 'teacher':
                    # 老师只能改审批状态/处理人，不能改请假内容
                    nl = dict(l)
                    for k in ('status', 'handledBy', 'handledAt'):
                        if k in inc: nl[k] = inc[k]
                    keep_leaves.append(nl)
                else:
                    keep_leaves.append(l)
            if role == 'student':
                known = set(by_id)
                for l in leaves:
                    if not isinstance(l, dict) or str(l.get('studentId') or '') != uid:
                        continue
                    if str(l.get('id')) not in known:
                        keep_leaves.append(l)
            merged['settings']['leaves'] = keep_leaves

        # 其余 settings 一律以服务端为准，恢复被客户端整体覆盖的字段
        for k, v in auth['settings'].items():
            if k == 'leaves':
                continue
            merged['settings'][k] = v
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
        # 密码哈希不能被客户端覆盖：新客户端快照里根本没有 password 字段，
        # 旧客户端可能还带着明文。这里按 id 保留库中已有哈希；新用户无密码则给默认密码。
        old_pw = {r['id']: r['password'] for r in c.execute('SELECT id, password FROM users')}
        c.execute('DELETE FROM users'); c.execute('DELETE FROM classes')
        c.execute('DELETE FROM records'); c.execute('DELETE FROM notices')
        c.execute('DELETE FROM growth_posts'); c.execute('DELETE FROM albums')
        if has_buys:
            c.execute('DELETE FROM lesson_buys')
        for u in users:
            uu = self._merge_extra(u)
            raw_pw = uu.get('password')
            if raw_pw:
                # 客户端明确带密码：明文就哈希，已是哈希则原样保留
                pw = raw_pw if str(raw_pw).startswith('pbkdf2_sha256$') else hash_password(raw_pw)
            else:
                pw = old_pw.get(uu.get('id')) or hash_password('123456')
            uu['password'] = pw
            c.execute('INSERT OR REPLACE INTO users(id,role,name,account,password,phone,student_id,class_id,teacher_id,total_lessons,wx_openid,extra) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
                      (uu.get('id'), uu.get('role'), uu.get('name'), uu.get('account'), pw,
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
