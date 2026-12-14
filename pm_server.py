#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""PM System Flask Server"""

from flask import Flask, jsonify, request, send_file
import sqlite3
from datetime import datetime, timedelta
import subprocess
import os
import hashlib
import secrets
import re
import json
from functools import wraps

# 版本号
APP_VERSION = '2.5.3'

# 前端文件目录
FRONTEND_DIR = os.environ.get('PM_FRONTEND_DIR', os.path.join(os.path.dirname(os.path.abspath(__file__)), 'frontend'))

app = Flask(__name__, static_folder=FRONTEND_DIR)
app.json.sort_keys = False
DB_PATH = os.environ.get('PM_DB_PATH', os.path.join(os.path.dirname(os.path.abspath(__file__)), 'data', 'pm.db'))
MEMOS_SCRIPT = os.environ.get('MEMOS_SCRIPT', '')

# 用户会话存储（简单实现）
USER_SESSIONS = {}
SESSION_EXPIRE_HOURS = 24

def get_db():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA journal_mode=WAL')
    conn.execute('PRAGMA busy_timeout=30000')
    conn.execute('PRAGMA synchronous=NORMAL')
    return conn

def ensure_task_start_date(tasks):
    """确保任务的start_date不为空：未设置时用created_at日期填充"""
    if isinstance(tasks, dict):
        tasks = [tasks]
    for t in tasks:
        if isinstance(t, dict) and not t.get('start_date'):
            created = t.get('created_at', '')
            if created:
                t['start_date'] = created[:10] if len(created) >= 10 else created
    return tasks

# ========== 用户认证系统 ==========

def init_user_table():
    """初始化用户表"""
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS pm_user (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            person_id INTEGER,
            username TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL,
            role TEXT DEFAULT 'user',
            last_login TIMESTAMP,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (person_id) REFERENCES person(id)
        )
    ''')
    # 项目查看者授权表
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS project_viewer (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id INTEGER NOT NULL,
            person_id INTEGER NOT NULL,
            granted_by INTEGER,
            granted_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(project_id, person_id),
            FOREIGN KEY (project_id) REFERENCES project(id),
            FOREIGN KEY (person_id) REFERENCES person(id)
        )
    ''')
    # 任务负责人变更历史表
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS task_assignee_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id INTEGER NOT NULL,
            old_assignee_id INTEGER,
            new_assignee_id INTEGER,
            old_assignee_name TEXT,
            new_assignee_name TEXT,
            reason TEXT,
            operator_id INTEGER,
            operator_name TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (task_id) REFERENCES task(id)
        )
    ''')
    # 任务截止日期变更历史表
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS task_due_date_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id INTEGER NOT NULL,
            old_due_date DATE,
            new_due_date DATE,
            reason TEXT,
            operator_id INTEGER,
            operator_name TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (task_id) REFERENCES task(id)
        )
    ''')
    conn.commit()
    conn.close()

def hash_password(password: str) -> str:
    """密码哈希（登录校验用，不可逆）"""
    return hashlib.sha256(password.encode()).hexdigest()


# ================================================================
# 密码可逆加密 —— 供管理员查看用户密码（2026-11-10）
# ================================================================
# ★ 为什么需要可逆加密：
#   sha256 散列不可逆，管理员**无法**查看用户密码。
#   需求方要求「管理员可以看到用户密码」+「重置密码可随机生成并显示」，
#   因此额外存一份可逆密文 password_enc（登录仍用 sha256 校验，不受影响）。
#
# ★ 安全设计：
#   - 主密钥放在服务器本地密钥文件（chmod 600），可用环境变量 PM_PW_KEY 覆盖
#   - 密钥文件、密文都**不入公开仓库**
#   - 只有 require_admin 的接口才返回明文，且写操作日志
import secrets as _secrets
import string as _string

_PW_KEY_PATH = os.environ.get(
    'PM_PW_KEY_FILE',
    os.path.join(os.path.expanduser('~'), '.copaw', 'secret', 'pm_pwkey.key')
)
_PW_KEY_CACHE = None


def get_pw_key():
    """取主密钥：环境变量优先，其次本地密钥文件；都没有则生成一个并保存"""
    global _PW_KEY_CACHE
    if _PW_KEY_CACHE is not None:
        return _PW_KEY_CACHE
    env = os.environ.get('PM_PW_KEY')
    if env:
        _PW_KEY_CACHE = env.encode() if isinstance(env, str) else env
        return _PW_KEY_CACHE
    try:
        os.makedirs(os.path.dirname(_PW_KEY_PATH), mode=0o700, exist_ok=True)
        if os.path.exists(_PW_KEY_PATH):
            with open(_PW_KEY_PATH, 'rb') as f:
                _PW_KEY_CACHE = f.read().strip()
        else:
            from cryptography.fernet import Fernet
            _PW_KEY_CACHE = Fernet.generate_key()
            with open(_PW_KEY_PATH, 'wb') as f:
                f.write(_PW_KEY_CACHE)
            os.chmod(_PW_KEY_PATH, 0o600)
            print(f"   已生成密码主密钥: {_PW_KEY_PATH}")
    except Exception as e:
        print(f"   ★ 密码密钥不可用（{e}），管理员查看密码功能将不可用")
        _PW_KEY_CACHE = b''
    return _PW_KEY_CACHE


def encrypt_password(password: str) -> str:
    """密码 → 可逆密文"""
    if not password:
        return ''
    key = get_pw_key()
    if not key:
        return ''
    try:
        from cryptography.fernet import Fernet
        return Fernet(key).encrypt(password.encode()).decode()
    except Exception as e:
        print(f"   ★ 密码加密失败: {e}")
        return ''


def decrypt_password(enc: str) -> str:
    """可逆密文 → 密码原文"""
    if not enc:
        return ''
    key = get_pw_key()
    if not key:
        return ''
    try:
        from cryptography.fernet import Fernet
        return Fernet(key).decrypt(enc.encode()).decode()
    except Exception:
        return ''


def generate_random_password(length: int = 12) -> str:
    """随机生成密码：大小写 + 数字 + 符号，避开易混字符(0O1lI)"""
    lower = ''.join(c for c in _string.ascii_lowercase if c not in 'oil')
    upper = ''.join(c for c in _string.ascii_uppercase if c not in 'OIL')
    digits = '23456789'
    symbols = '!@#$%&*?'
    pools = [lower, upper, digits, symbols]
    pwd = [_secrets.choice(p) for p in pools]
    allc = ''.join(pools)
    pwd += [_secrets.choice(allc) for _ in range(length - len(pools))]
    _secrets.SystemRandom().shuffle(pwd)
    return ''.join(pwd)


def ensure_password_enc_column():
    """给 pm_user 补 password_enc 列（可逆密文，供管理员查看）"""
    conn = get_db()
    cursor = conn.cursor()
    cols = [r['name'] for r in cursor.execute('PRAGMA table_info(pm_user)')]
    if 'password_enc' not in cols:
        cursor.execute('ALTER TABLE pm_user ADD COLUMN password_enc TEXT')
        conn.commit()
    conn.close()
    return 'password_enc' in cols

RATING_LABELS = {
    'insufficient': '不足',
    'normal': '正常',
    'excellent': '优秀',
    'outstanding': '卓越'
}

def get_rating_stats(cursor, start_date=None, end_date=None, include_all=False):
    """获取任务完成评价统计
    返回: {总体统计, 按人员统计, 按项目统计}
    ★ include_all=True（年报）：不排除保密项目 —— 老周要求年报含保密项目全部统计
    """
    date_filter = ''
    params = []
    if start_date and end_date:
        date_filter = 'AND t.completed_date >= ? AND t.completed_date <= ?'
        params = [start_date, end_date]
    # ★ 年报宽口径：去掉保密项目过滤
    conf_filter = '' if include_all else \
        ' AND t.project_id NOT IN (SELECT id FROM project WHERE COALESCE(confidential, 0) = 1) '
    
    # 总体评价分布
    cursor.execute(f'''
        SELECT rating, COUNT(*) as count
        FROM task t
        WHERE t.status = 'completed' AND t.rating IS NOT NULL AND t.rating != ''
          {conf_filter}
        {date_filter}
        GROUP BY rating
    ''', params)
    rating_dist = {RATING_LABELS.get(r['rating'], r['rating']): r['count'] for r in cursor.fetchall()}
    
    # 按人员评价统计
    cursor.execute(f'''
        SELECT per.name, t.rating, COUNT(*) as count
        FROM task t
        LEFT JOIN person per ON t.assignee_id = per.id
        WHERE t.status = 'completed' AND t.rating IS NOT NULL AND t.rating != ''
          {conf_filter}
        {date_filter}
        GROUP BY per.id, t.rating
    ''', params)
    person_ratings = {}
    for r in cursor.fetchall():
        name = r['name']
        if name not in person_ratings:
            person_ratings[name] = {'total_rated': 0, 'ratings': {}}
        label = RATING_LABELS.get(r['rating'], r['rating'])
        person_ratings[name]['ratings'][label] = r['count']
        person_ratings[name]['total_rated'] += r['count']
    
    # 按项目评价统计
    cursor.execute(f'''
        SELECT p.name as project_name, t.rating, COUNT(*) as count
        FROM task t
        LEFT JOIN project p ON t.project_id = p.id
        WHERE t.status = 'completed' AND t.rating IS NOT NULL AND t.rating != ''
          {conf_filter}
        {date_filter}
        GROUP BY p.id, t.rating
    ''', params)
    project_ratings = {}
    for r in cursor.fetchall():
        pname = r['project_name']
        if pname not in project_ratings:
            project_ratings[pname] = {'total_rated': 0, 'ratings': {}}
        label = RATING_LABELS.get(r['rating'], r['rating'])
        project_ratings[pname]['ratings'][label] = r['count']
        project_ratings[pname]['total_rated'] += r['count']
    
    return {
        'distribution': rating_dist,
        'by_person': person_ratings,
        'by_project': project_ratings
    }


def get_person_task_details(cursor, start_date, end_date=None, include_all=False):
    """按人归集报告期内负责任务的完整明细（供年/月/季报逐条展示）。

    ★ include_all=True（年报）：不排除保密项目（老周要求年报含保密项目全部统计）
    ★ 口径必须与 person_stats 完全一致，否则摘要数字与明细条数对不上：
      person_stats 的条件是
          t.status != 'cancelled'
          AND ((created_at 在期内) OR (completed_date 在期内) OR status IN ('in_progress','pending'))
          AND t.project_id NOT IN (机密项目)      ← 只排机密，【不排 archived】
      本函数照抄同一条件（2026-12-13 修正：原先多排除了 archived 项目，
      导致「完成 2 / 共 4 项」但明细只列 3 条）。

    返回: {姓名: [任务字典, ...]}
    任务字典字段：id / name / status / progress / priority / due_date /
                  completed_date / project_name / participant_names
    """
    end_str = end_date or '9999-12-31'
    conf_filter = '' if include_all else \
        ' AND t.project_id NOT IN (SELECT id FROM project WHERE COALESCE(confidential, 0) = 1) '
    cursor.execute(f"""
        SELECT t.id, t.name, t.status, t.progress, t.priority, t.due_date,
               t.completed_date, t.start_date, t.created_at,
               pj.name AS project_name,
               per.name AS assignee_name,
               (SELECT GROUP_CONCAT(pp.name, '、')
                  FROM task_participant tp
                  LEFT JOIN person pp ON tp.person_id = pp.id
                 WHERE tp.task_id = t.id) AS participant_names
        FROM task t
        LEFT JOIN project pj ON t.project_id = pj.id
        LEFT JOIN person per ON t.assignee_id = per.id
        WHERE t.status != 'cancelled'
          {conf_filter}
          AND ((t.created_at >= ? AND t.created_at <= ?)
               OR (t.completed_date >= ? AND t.completed_date <= ?)
               OR (t.status IN ('in_progress', 'pending')))
        ORDER BY t.status, t.due_date, t.id
    """, (start_date, end_str, start_date, end_str))
    out = {}
    for r in cursor.fetchall():
        row = dict(r)
        name = row.get('assignee_name') or '未分配'
        out.setdefault(name, []).append(row)
    return out


def get_person_delay_details(cursor, start_date, end_date=None, include_all=False):
    """按人归集报告期内【改期过】的任务明细（对应摘要里的「延期 N」）。

    ★ 延期次数来自 task_due_date_history（改期历史表），不是任务的状态字段，
      所以必须单独查，否则摘要挂着红色「延期 N」却找不到对应清单。
    ★ 口径必须与 person_delay_stats（摘要里的「延期 N」）完全一致：
      同一条 WHERE（不改期不计入、按 created_at 在期内），不加额外过滤。
      否则会出现「角标延期 29 vs 分组改期 18 次」这种读者看不懂的对不上。
      摘要的 delay_count = COUNT(h.id) = 改期总次数；
          delayed_tasks = COUNT(DISTINCT h.task_id) = 去重任务数；
      本函数返回 times = 改期次数、每个任务一行 → 标题「N 个任务 / 改期 M 次」可与角标对上。
    返回: {姓名: [{task_id, task_name, first_old_due_date, last_new_due_date, times, project_name}, ...]}
    ★ 日期取【首改 → 末改】：一个任务可能改期多次，中间链用箭头画不全，
      只画一次箭头又标「改期 N 次」会让读者对不上。
    """
    end_str = end_date or '9999-12-31'
    conf_filter = '' if include_all else \
        ' AND t.project_id NOT IN (SELECT id FROM project WHERE COALESCE(confidential, 0) = 1) '
    cursor.execute(f"""
        SELECT per.name AS assignee_name,
               h.task_id, t.name AS task_name,
               MIN(h.old_due_date) AS first_old_due_date,
               MAX(h.new_due_date) AS last_new_due_date,
               COUNT(*) AS times,
               pj.name AS project_name
        FROM task_due_date_history h
        LEFT JOIN task t ON h.task_id = t.id
        LEFT JOIN project pj ON t.project_id = pj.id
        LEFT JOIN person per ON t.assignee_id = per.id
        WHERE h.new_due_date > h.old_due_date
          AND h.created_at >= ? AND h.created_at <= ?
          AND t.status != 'cancelled'
          {conf_filter}
        GROUP BY per.id, h.task_id
        ORDER BY times DESC, last_new_due_date
    """, (start_date, end_str))
    out = {}
    for r in cursor.fetchall():
        row = dict(r)
        name = row.get('assignee_name') or '未分配'
        out.setdefault(name, []).append(row)
    return out


def get_participate_stats(cursor, start_date, end_date=None):
    """获取人员参与任务统计（不含已取消、机密项目）
    返回: list of dict, 每个dict包含 person_id, name, line, position, participate_count, participate_completed, participate_in_progress, participate_overdue
    """
    end_str = end_date or '9999-12-31'
    cursor.execute('''
        SELECT per.id as person_id, per.name, per.line, per.position,
               COUNT(DISTINCT CASE WHEN tp.id IS NOT NULL AND (t.id IS NULL OR t.status != 'cancelled') THEN tp.id END) as participate_count,
               COUNT(DISTINCT CASE WHEN t.status='completed' THEN tp.id END) as participate_completed,
               COUNT(DISTINCT CASE WHEN t.status='in_progress' THEN tp.id END) as participate_in_progress,
               COUNT(DISTINCT CASE WHEN t.status='pending' THEN tp.id END) as participate_pending,
               COUNT(DISTINCT CASE WHEN t.due_date < ? AND t.status='in_progress' THEN tp.id END) as participate_overdue
        FROM person per
        LEFT JOIN task_participant tp ON tp.person_id = per.id
        LEFT JOIN task t ON tp.task_id = t.id
            AND t.status != 'cancelled'
            AND t.project_id NOT IN (SELECT id FROM project WHERE COALESCE(confidential,0)=1)
        WHERE per.status = 'active'
        GROUP BY per.id
        HAVING participate_count > 0
        ORDER BY participate_count DESC
    ''', (start_date,))
    result = [dict(r) for r in cursor.fetchall()]
    # 修复None值
    for p in result:
        for k in ['line', 'position']:
            if p.get(k) is None:
                p[k] = ''
    return result


def merge_participate_into_person_stats(person_stats, participate_stats):
    """合并参与数据到负责人统计中（含去重计算）"""
    p_map = {p['person_id']: p for p in participate_stats}
    for ps in person_stats:
        pid = ps.get('person_id') or ps.get('id')
        p_data = p_map.get(pid, {})
        ps['participate_count'] = p_data.get('participate_count', 0)
        ps['participate_completed'] = p_data.get('participate_completed', 0)
        ps['participate_in_progress'] = p_data.get('participate_in_progress', 0)
        ps['participate_pending'] = p_data.get('participate_pending', 0)
        ps['participate_overdue'] = p_data.get('participate_overdue', 0)
        # 总任务数（参与数；简化去重）
        responsible = ps.get('task_count', ps.get('total_tasks', ps.get('responsible_count', 0)))
        ps['total_task_count'] = responsible + ps['participate_count']
        # 工作负荷分数（任务数 + 延期*2）
        ps['workload_score'] = ps['total_task_count'] + ps.get('delay_count', 0) * 2
    return person_stats

def generate_username(name: str, existing_names: set) -> str:
    """生成用户名（姓名拼音缩写）"""
    from pypinyin import lazy_pinyin, Style
    # 获取姓名拼音首字母
    pinyin_list = lazy_pinyin(name, style=Style.FIRST_LETTER)
    base_name = ''.join(pinyin_list).lower()
    
    # 检查是否重复
    if base_name not in existing_names:
        return base_name
    
    # 重复则加数字序号
    counter = 1
    while f"{base_name}{counter:02d}" in existing_names:
        counter += 1
    return f"{base_name}{counter:02d}"

def init_participant_table():
    """任务参与人中间表"""
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS task_participant (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id INTEGER NOT NULL,
            person_id INTEGER NOT NULL,
            role TEXT DEFAULT 'participant',
            added_by INTEGER,
            added_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (task_id) REFERENCES task(id) ON DELETE CASCADE,
            FOREIGN KEY (person_id) REFERENCES person(id),
            UNIQUE(task_id, person_id)
        )
    ''')
    cursor.execute('CREATE INDEX IF NOT EXISTS idx_task_participant_task ON task_participant(task_id)')
    cursor.execute('CREATE INDEX IF NOT EXISTS idx_task_participant_person ON task_participant(person_id)')
    conn.commit()
    conn.close()

def create_users_from_persons():
    """根据person表创建用户账号"""
    init_user_table()
    init_participant_table()
    conn = get_db()
    cursor = conn.cursor()
    
    # 获取已存在的用户名
    cursor.execute('SELECT username FROM pm_user')
    existing_names = set(row['username'] for row in cursor.fetchall())
    
    # 获取所有person
    cursor.execute('SELECT id, name FROM person WHERE status = "active"')
    persons = cursor.fetchall()
    
    # 默认密码
    default_password = os.environ.get('PM_DEFAULT_PASSWORD', 'changeme')
    password_hash = hash_password(default_password)
    password_enc = encrypt_password(default_password)
    
    created_count = 0
    for person in persons:
        # ★ 按 person_id 去重：同一名员工已有账号就跳过。
        #   【缺陷修复 2026-11-10】此前只按 username 去重，而 username 撞名时会自动加数字后缀，
        #   于是「每次同步都给同一批人再建一遍新账号」——服务器每次启动调一次，
        #   从 2026-05-22 累积 127 次，pm_user 涨到 5603 行（真实在册仅 45 人）。
        cursor.execute('SELECT id FROM pm_user WHERE person_id = ? LIMIT 1', (person['id'],))
        if cursor.fetchone():
            continue
        username = generate_username(person['name'], existing_names)
        try:
            cursor.execute('''
                INSERT INTO pm_user (person_id, username, password_hash, password_enc, role)
                VALUES (?, ?, ?, ?, 'user')
            ''', (person['id'], username, password_hash, password_enc))
            existing_names.add(username)
            created_count += 1
            print(f"创建账号: {username} -> {person['name']}")
        except sqlite3.IntegrityError:
            pass  # 用户已存在
    
    conn.commit()
    conn.close()
    return created_count

def create_user_for_person(cursor, person_id, name, existing_names=None):
    """为【单个】新建人员建立账号 —— 「新建人员即建号」，不再依赖全量同步。

    【设计修复 2026-11-10】
    此前 POST /api/persons 只插入 person，建号要靠 create_users_from_persons()
    全量同步；而全量同步会把 **全部** 人员重建一遍（username 撞名加后缀），
    于是「每新建 1 个人 → 凭空多出 45 个重复账号」，累积 127 次 = 5603 行。
    现在新建人员时只给这一个人建号，其余人员原账号一律不动。

    返回 (username, created)；已存在账号时返回 (None, False)。
    """
    if cursor.execute('SELECT id FROM pm_user WHERE person_id = ? LIMIT 1',
                      (person_id,)).fetchone():
        return None, False
    if existing_names is None:
        existing_names = set(r['username'] for r in cursor.execute('SELECT username FROM pm_user'))
    username = generate_username(name, existing_names)
    password_hash = hash_password(os.environ.get('PM_DEFAULT_PASSWORD', 'changeme'))
    cursor.execute('''
        INSERT INTO pm_user (person_id, username, password_hash, password_enc, role)
        VALUES (?, ?, ?, ?, 'user')
    ''', (person_id, username, password_hash, encrypt_password(password_hash)))
    return username, True


def generate_token():
    """生成会话token"""
    return secrets.token_hex(32)

def check_auth(f):
    """认证装饰器"""
    @wraps(f)
    def decorated(*args, **kwargs):
        token = request.headers.get('Authorization', '')
        if token.startswith('Bearer '):
            token = token[7:]
        
        if not token or token not in USER_SESSIONS:
            return jsonify({'success': False, 'error': '未登录或会话已过期'}), 401
        
        session = USER_SESSIONS[token]
        if datetime.now() > session['expire_time']:
            del USER_SESSIONS[token]
            return jsonify({'success': False, 'error': '会话已过期'}), 401
        
        request.current_user = session['user']
        return f(*args, **kwargs)
    return decorated

def require_admin(f):
    """管理员权限装饰器"""
    @wraps(f)
    def decorated(*args, **kwargs):
        user = getattr(request, 'current_user', None)
        if not user:
            return jsonify({'success': False, 'error': '未登录'}), 401
        if user.get('role') != 'admin':
            return jsonify({'success': False, 'error': '需要管理员权限'}), 403
        return f(*args, **kwargs)
    return decorated

def is_project_owner(project_id, person_id):
    """检查是否是项目负责人"""
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute('SELECT owner_id FROM project WHERE id = ?', (project_id,))
    row = cursor.fetchone()
    conn.close()
    return row and row['owner_id'] == person_id

def is_project_participant(project_id, person_id):
    """检查是否是项目参与者（owner或该项目有任务分配给该用户）"""
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute('''
        SELECT 1 FROM project p
        LEFT JOIN task t ON t.project_id = p.id
        WHERE p.id = ? AND (p.owner_id = ? OR t.assignee_id = ?)
        LIMIT 1
    ''', (project_id, person_id, person_id))
    result = cursor.fetchone()
    conn.close()
    return result is not None

def is_project_viewer(project_id, person_id):
    """检查是否是项目查看者（被授权查看该项目的用户）"""
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute('SELECT 1 FROM project_viewer WHERE project_id = ? AND person_id = ?', (project_id, person_id))
    result = cursor.fetchone()
    conn.close()
    return result is not None

def get_user_project_ids(person_id, is_admin=False):
    """获取用户可见的所有项目ID列表（参与+被授权查看的）"""
    if is_admin:
        return None  # None表示不过滤
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute('''
        SELECT DISTINCT p.id FROM project p
        LEFT JOIN task t ON t.project_id = p.id
        LEFT JOIN project_viewer pv ON pv.project_id = p.id
        WHERE p.owner_id = ? OR t.assignee_id = ? OR pv.person_id = ?
    ''', (person_id, person_id, person_id))
    result = [row['id'] for row in cursor.fetchall()]
    conn.close()
    return result

@app.route('/api/auth/login', methods=['POST'])
def login():
    """用户登录"""
    data = request.get_json(silent=True) or request.json or {}
    username = data.get('username', '').lower()
    password = data.get('password', '')
    
    if not username or not password:
        return jsonify({'success': False, 'error': '请输入用户名和密码'})
    
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute('''
        SELECT u.*, p.name as person_name
        FROM pm_user u
        LEFT JOIN person p ON u.person_id = p.id
        WHERE u.username = ?
    ''', (username,))
    user = cursor.fetchone()
    
    if not user:
        return jsonify({'success': False, 'error': '用户名不存在'})
    
    if user['password_hash'] != hash_password(password):
        return jsonify({'success': False, 'error': '密码错误'})
    
    # 更新最后登录时间
    cursor.execute('UPDATE pm_user SET last_login = ? WHERE id = ?', 
                   (datetime.now().strftime('%Y-%m-%d %H:%M:%S'), user['id']))
    conn.commit()
    conn.close()
    
    # 创建会话
    token = generate_token()
    USER_SESSIONS[token] = {
        'user': {
            'id': user['id'],
            'username': user['username'],
            'person_id': user['person_id'],
            'person_name': user['person_name'],
            'role': user['role']
        },
        'expire_time': datetime.now() + timedelta(hours=SESSION_EXPIRE_HOURS)
    }
    
    return jsonify({
        'success': True,
        'token': token,
        'user': USER_SESSIONS[token]['user']
    })

@app.route('/api/auth/logout', methods=['POST'])
def logout():
    """用户退出登录"""
    token = request.headers.get('Authorization', '')
    if token.startswith('Bearer '):
        token = token[7:]
    
    if token in USER_SESSIONS:
        del USER_SESSIONS[token]
    
    return jsonify({'success': True, 'message': '已退出登录'})

@app.route('/api/auth/me', methods=['GET'])
def get_current_user():
    """获取当前登录用户信息"""
    token = request.headers.get('Authorization', '')
    if token.startswith('Bearer '):
        token = token[7:]
    
    if not token or token not in USER_SESSIONS:
        return jsonify({'success': False, 'error': '未登录'})
    
    return jsonify({'success': True, 'user': USER_SESSIONS[token]['user']})

@app.route('/api/users', methods=['GET'])
@check_auth
def get_users():
    """获取所有用户列表（需要登录）"""
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute('''
        SELECT u.id, u.username, u.role, u.last_login, u.created_at, p.name as person_name
        FROM pm_user u
        LEFT JOIN person p ON u.person_id = p.id
        ORDER BY u.username
    ''')
    users = [dict(row) for row in cursor.fetchall()]
    conn.close()
    return jsonify({'success': True, 'users': users})

@app.route('/api/users/change-password', methods=['POST'])
@check_auth
def change_password():
    """修改密码"""
    data = request.get_json(silent=True) or request.json or {}
    old_password = data.get('old_password', '')
    new_password = data.get('new_password', '')
    
    # 密码强度验证
    if len(new_password) < 8:
        return jsonify({'success': False, 'error': '新密码长度至少8位'})
    if not re.search(r'[a-zA-Z]', new_password):
        return jsonify({'success': False, 'error': '新密码必须包含字母'})
    if not re.search(r'[0-9]', new_password):
        return jsonify({'success': False, 'error': '新密码必须包含数字'})
    if new_password == old_password:
        return jsonify({'success': False, 'error': '新密码不能与旧密码相同'})
    
    user = request.current_user
    conn = get_db()
    cursor = conn.cursor()
    
    # 验证旧密码
    cursor.execute('SELECT password_hash FROM pm_user WHERE id = ?', (user['id'],))
    row = cursor.fetchone()
    
    if row['password_hash'] != hash_password(old_password):
        return jsonify({'success': False, 'error': '原密码错误'})
    
    # 更新密码
    cursor.execute('UPDATE pm_user SET password_hash = ?, password_enc = ? WHERE id = ?',
                   (hash_password(new_password), encrypt_password(new_password), user['id'],))
    conn.commit()
    conn.close()
    
    # 记录操作日志
    add_log('user', user['id'], 'change_password', None, None, user.get('person_id'), user.get('person_name'))
    
    return jsonify({'success': True, 'message': '密码修改成功'})

@app.route('/favicon.ico')
def favicon():
    """favicon：避免每次页面加载都在日志里刷一条 404 Traceback"""
    return '', 204


@app.route('/api/users/init', methods=['POST'])
def init_users():
    """初始化用户账号（首次创建）"""
    count = create_users_from_persons()
    return jsonify({'success': True, 'message': f'成功创建 {count} 个用户账号', 'default_password': os.environ.get('PM_DEFAULT_PASSWORD', '***')})

# ========== 管理员 API ==========

@app.route('/api/admin/users/<int:user_id>/role', methods=['PUT'])
@check_auth
@require_admin
def update_user_role(user_id):
    """管理员：修改用户角色"""
    data = request.get_json(silent=True) or request.json or {}
    new_role = data.get('role', 'user')
    
    if new_role not in ['admin', 'user']:
        return jsonify({'success': False, 'error': '无效的角色'})
    
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute('UPDATE pm_user SET role = ? WHERE id = ?', (new_role, user_id))
    conn.commit()
    conn.close()
    
    return jsonify({'success': True, 'message': f'角色已更新为 {new_role}'})

@app.route('/api/admin/users/<int:user_id>/reset-password', methods=['POST'])
@check_auth
@require_admin
def admin_reset_password(user_id):
    """管理员：重置用户密码
    ★ 默认【随机生成】并把明文回显给管理员（需求方要求）；
      传 mode='default' 则重置为默认密码。"""
    data = request.get_json(silent=True) or {}
    mode = data.get('mode', 'random')
    if mode == 'random':
        try:
            length = int(data.get('length', 12))
        except Exception:
            length = 12
        length = max(8, min(32, length))
        new_password = generate_random_password(length)
    else:
        new_password = os.environ.get('PM_DEFAULT_PASSWORD', 'changeme')

    conn = get_db()
    cursor = conn.cursor()
    cursor.execute('SELECT u.username, u.person_id, p.name FROM pm_user u '
                   'LEFT JOIN person p ON p.id = u.person_id WHERE u.id = ?', (user_id,))
    row = cursor.fetchone()
    if not row:
        conn.close()
        return jsonify({'success': False, 'error': '用户不存在'}), 404

    enc = encrypt_password(new_password)
    cursor.execute('UPDATE pm_user SET password_hash = ?, password_enc = ? WHERE id = ?',
                   (hash_password(new_password), enc, user_id))
    conn.commit()
    conn.close()

    add_log('user', user_id, 'admin_reset_password', None, None,
            row['person_id'], row['name'])
    return jsonify({
        'success': True,
        'message': f'已重置 {row["username"]} 的密码',
        'username': row['username'],
        'password': new_password,          # ★ 明文回显，供管理员转告本人
        'mode': mode
    })


@app.route('/api/admin/users/<int:user_id>/password', methods=['GET'])
@check_auth
@require_admin
def admin_view_password(user_id):
    """管理员：查看用户密码明文
    ★ 密码以可逆密文(password_enc)存储，本接口解密后返回。"""
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute('SELECT u.username, u.password_hash, u.password_enc, u.person_id, p.name '
                   'FROM pm_user u LEFT JOIN person p ON p.id = u.person_id WHERE u.id = ?',
                   (user_id,))
    row = cursor.fetchone()
    conn.close()
    if not row:
        return jsonify({'success': False, 'error': '用户不存在'}), 404

    plain = decrypt_password(row['password_enc'] or '')
    recoverable = bool(plain)
    if not recoverable:
        # 老数据未迁移：若密码仍是默认口令则可推断，否则只能重置
        default_pw = os.environ.get('PM_DEFAULT_PASSWORD', 'changeme')
        if row['password_hash'] == hash_password(default_pw):
            plain = default_pw
            recoverable = True

    add_log('user', user_id, 'admin_view_password', None, None,
            row['person_id'], row['name'])
    return jsonify({
        'success': True,
        'username': row['username'],
        'password': plain if recoverable else None,
        'recoverable': recoverable,
        'message': '该账号密码不可恢复，请先重置密码' if not recoverable else ''
    })

@app.route('/api/admin/stats', methods=['GET'])
@check_auth
@require_admin
def admin_stats():
    """管理员：系统统计"""
    conn = get_db()
    cursor = conn.cursor()
    
    # 项目统计
    cursor.execute('SELECT COUNT(*) FROM project')
    project_count = cursor.fetchone()[0]
    
    # 任务统计
    cursor.execute('SELECT COUNT(*) FROM task')
    task_count = cursor.fetchone()[0]
    
    # 用户统计
    cursor.execute('SELECT COUNT(*) FROM pm_user')
    user_count = cursor.fetchone()[0]
    cursor.execute('SELECT COUNT(*) FROM pm_user WHERE role = "admin"')
    admin_count = cursor.fetchone()[0]
    
    # 问题统计
    cursor.execute('SELECT COUNT(*) FROM issue WHERE status != "resolved"')
    issue_count = cursor.fetchone()[0]
    
    # 最近登录
    cursor.execute('''
        SELECT u.username, p.name, u.last_login
        FROM pm_user u
        LEFT JOIN person p ON u.person_id = p.id
        WHERE u.last_login IS NOT NULL
        ORDER BY u.last_login DESC
        LIMIT 10
    ''')
    recent_logins = [dict(row) for row in cursor.fetchall()]
    
    conn.close()
    
    return jsonify({
        'success': True,
        'stats': {
            'projects': project_count,
            'tasks': task_count,
            'users': user_count,
            'admins': admin_count,
            'pending_issues': issue_count
        },
        'recent_logins': recent_logins
    })

@app.route('/api/project-categories', methods=['GET'])
@check_auth
def get_project_categories():
    """获取所有项目分类"""
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute('SELECT * FROM project_category ORDER BY sort_order, id')
    categories = [dict(row) for row in cursor.fetchall()]
    conn.close()
    return jsonify({'success': True, 'categories': categories})

@app.route('/api/project-categories', methods=['POST'])
@check_auth
@require_admin
def create_project_category():
    """新增项目分类"""
    data = request.get_json(silent=True) or request.json or {}
    name = data.get('name', '').strip()
    if not name:
        return jsonify({'success': False, 'message': '分类名称不能为空'}), 400

    conn = get_db()
    cursor = conn.cursor()
    try:
        cursor.execute('SELECT id FROM project_category WHERE name = ?', (name,))
        if cursor.fetchone():
            conn.close()
            return jsonify({'success': False, 'message': '分类已存在'}), 400

        cursor.execute(
            'INSERT INTO project_category (name, color, sort_order) VALUES (?, ?, ?)',
            (name, data.get('color', '#667eea'), data.get('sort_order', 0))
        )
        conn.commit()
        new_id = cursor.lastrowid
        conn.close()
        return jsonify({'success': True, 'message': '分类创建成功', 'id': new_id})
    except Exception as e:
        conn.close()
        return jsonify({'success': False, 'message': str(e)}), 500

@app.route('/api/project-categories/<int:cat_id>', methods=['PUT'])
@check_auth
@require_admin
def update_project_category(cat_id):
    """更新项目分类"""
    data = request.get_json(silent=True) or request.json or {}
    name = data.get('name', '').strip()
    if not name:
        return jsonify({'success': False, 'message': '分类名称不能为空'}), 400

    conn = get_db()
    cursor = conn.cursor()
    try:
        cursor.execute(
            'UPDATE project_category SET name = ?, color = ?, sort_order = ? WHERE id = ?',
            (name, data.get('color', '#667eea'), data.get('sort_order', 0), cat_id)
        )
        conn.commit()
        conn.close()
        return jsonify({'success': True, 'message': '分类更新成功'})
    except Exception as e:
        conn.close()
        return jsonify({'success': False, 'message': str(e)}), 500

@app.route('/api/project-categories/<int:cat_id>', methods=['DELETE'])
@check_auth
@require_admin
def delete_project_category(cat_id):
    """删除项目分类"""
    conn = get_db()
    cursor = conn.cursor()
    try:
        cursor.execute('SELECT COUNT(*) FROM project WHERE category_id = ?', (cat_id,))
        count = cursor.fetchone()[0]
        if count > 0:
            conn.close()
            return jsonify({'success': False, 'message': f'有{count}个项目使用此分类，请先修改项目分类'}), 400

        cursor.execute('DELETE FROM project_category WHERE id = ?', (cat_id,))
        conn.commit()
        conn.close()
        return jsonify({'success': True, 'message': '分类删除成功'})
    except Exception as e:
        conn.close()
        return jsonify({'success': False, 'message': str(e)}), 500

# ========== 项目管理 API ==========

@app.route('/api/projects', methods=['GET'])
@check_auth
def get_projects():
    """获取项目列表（管理员看全部，普通用户看参与+被授权查看的项目）"""
    status = request.args.get('status', '')
    include_archived = request.args.get('include_archived', 'false')
    conn = get_db()
    cursor = conn.cursor()
    
    # 数据权限隔离
    current_user = getattr(request, 'current_user', {}) or {}
    is_admin = current_user.get('role') == 'admin'
    person_id = current_user.get('person_id')
    
    my_project_ids = get_user_project_ids(person_id, is_admin)
    
    if my_project_ids is not None:
        # 普通用户：只看参与+被授权查看的项目
        if not my_project_ids:
            conn.close()
            return jsonify({'success': True, 'projects': []})
        placeholders = ','.join(['?'] * len(my_project_ids))
        if status:
            cursor.execute(f'''
                SELECT p.*, per.name as owner_name, pc.name as category_name, pc.color as category_color
                FROM project p LEFT JOIN person per ON p.owner_id = per.id
                LEFT JOIN project_category pc ON p.category_id = pc.id
                WHERE p.id IN ({placeholders}) AND p.status = ?
                ORDER BY p.updated_at DESC
            ''', my_project_ids + [status])
        elif include_archived == 'true':
            cursor.execute(f'''
                SELECT p.*, per.name as owner_name, pc.name as category_name, pc.color as category_color
                FROM project p LEFT JOIN person per ON p.owner_id = per.id
                LEFT JOIN project_category pc ON p.category_id = pc.id
                WHERE p.id IN ({placeholders})
                ORDER BY p.updated_at DESC
            ''', my_project_ids)
        else:
            cursor.execute(f'''
                SELECT p.*, per.name as owner_name, pc.name as category_name, pc.color as category_color
                FROM project p LEFT JOIN person per ON p.owner_id = per.id
                LEFT JOIN project_category pc ON p.category_id = pc.id
                WHERE p.id IN ({placeholders}) AND p.status != 'archived'
                ORDER BY p.updated_at DESC
            ''', my_project_ids)
    else:
        # 管理员：看全部
        if status:
            cursor.execute('''
                SELECT p.*, per.name as owner_name, pc.name as category_name, pc.color as category_color
                FROM project p LEFT JOIN person per ON p.owner_id = per.id
                LEFT JOIN project_category pc ON p.category_id = pc.id
                WHERE p.status = ? ORDER BY p.updated_at DESC
            ''', (status,))
        elif include_archived == 'true':
            cursor.execute('''
                SELECT p.*, per.name as owner_name, pc.name as category_name, pc.color as category_color
                FROM project p LEFT JOIN person per ON p.owner_id = per.id
                LEFT JOIN project_category pc ON p.category_id = pc.id
                ORDER BY p.updated_at DESC
            ''')
        else:
            cursor.execute('''
                SELECT p.*, per.name as owner_name, pc.name as category_name, pc.color as category_color
                FROM project p
                LEFT JOIN person per ON p.owner_id = per.id
                LEFT JOIN project_category pc ON p.category_id = pc.id
                WHERE p.status != 'archived' ORDER BY p.updated_at DESC
            ''')
    
    projects = [dict(row) for row in cursor.fetchall()]
    conn.close()
    
    for p in projects:
        p['progress'] = calculate_project_progress(p['id'])
    
    return jsonify({'success': True, 'projects': projects})

@app.route('/api/projects', methods=['POST'])
@check_auth
def create_project():
    """创建项目（需要登录）"""
    data = request.get_json(silent=True) or request.json or {}
    conn = get_db()
    cursor = conn.cursor()
    
    cursor.execute('''
        INSERT INTO project (name, description, status, priority, start_date, target_end_date, owner_id, confidential, category_id)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
    ''', (data.get('name'), data.get('description', ''), data.get('status', 'pending'), 
          data.get('priority', 'medium'), data.get('start_date'), 
          data.get('target_end_date'), data.get('owner_id'), data.get('confidential', 0),
          data.get('category_id')))
    
    project_id = cursor.lastrowid
    conn.commit()
    conn.close()
    
    # 记录操作日志
    add_log('project', project_id, 'create', None, data.get('name'), 
            request.current_user.get('person_id'), request.current_user.get('person_name'))
    
    return jsonify({'success': True, 'id': project_id, 'message': '项目创建成功'})

@app.route('/api/projects/<int:project_id>', methods=['GET'])
def get_project(project_id):
    """获取项目详情"""
    conn = get_db()
    cursor = conn.cursor()
    
    cursor.execute('''
        SELECT p.*, per.name as owner_name
        FROM project p
        LEFT JOIN person per ON p.owner_id = per.id
        WHERE p.id = ?
    ''', (project_id,))
    row = cursor.fetchone()
    if not row:
        conn.close()
        return jsonify({'success': False, 'error': '项目不存在'}), 404
    
    project = dict(row)
    
    cursor.execute('''
        SELECT t.*, per.name as assignee_name
        FROM task t
        LEFT JOIN person per ON t.assignee_id = per.id
        WHERE t.project_id = ? ORDER BY t.due_date
    ''', (project_id,))
    tasks = [dict(row) for row in cursor.fetchall()]
    
    cursor.execute('SELECT * FROM phase WHERE project_id = ? ORDER BY order_num', (project_id,))
    phases = [dict(row) for row in cursor.fetchall()]
    
    # 计算每个阶段的进度
    for phase in phases:
        phase['progress'] = calculate_phase_progress(phase['id'])
    
    cursor.execute('SELECT * FROM issue WHERE project_id = ? ORDER BY severity DESC, created_at DESC', (project_id,))
    issues = [dict(row) for row in cursor.fetchall()]
    
    conn.close()
    
    project['progress'] = calculate_project_progress(project_id)
    project['phases'] = phases
    project['tasks'] = ensure_task_start_date(tasks)
    project['issues'] = issues
    
    return jsonify({'success': True, 'project': project})

@app.route('/api/projects/<int:project_id>', methods=['PUT'])
@check_auth
def update_project(project_id):
    """更新项目（需要登录）"""
    data = request.get_json(silent=True) or request.json or {}
    conn = get_db()
    cursor = conn.cursor()
    
    cursor.execute('''
        UPDATE project SET 
            name = COALESCE(?, name),
            description = COALESCE(?, description),
            status = COALESCE(?, status),
            priority = COALESCE(?, priority),
            target_end_date = COALESCE(?, target_end_date),
            actual_end_date = COALESCE(?, actual_end_date),
            owner_id = COALESCE(?, owner_id),
            confidential = COALESCE(?, confidential),
            category_id = ?,
            updated_at = ?
        WHERE id = ?
    ''', (data.get('name'), data.get('description'), data.get('status'),
          data.get('priority'), data.get('target_end_date'), data.get('actual_end_date'),
          data.get('owner_id'), data.get('confidential'), data.get('category_id'),
          datetime.now().isoformat(), project_id))
    
    conn.commit()
    conn.close()
    
    # 记录操作日志
    add_log('project', project_id, 'update', None, json.dumps(data, ensure_ascii=False), request.current_user.get('person_id'), request.current_user.get('person_name'))
    
    return jsonify({'success': True, 'message': '项目更新成功'})

@app.route('/api/projects/<int:project_id>', methods=['DELETE'])
@check_auth
@require_admin
def delete_project(project_id):
    """删除项目（需要管理员权限）"""
    conn = get_db()
    cursor = conn.cursor()
    
    # 获取项目名称用于日志
    cursor.execute('SELECT name FROM project WHERE id = ?', (project_id,))
    project = cursor.fetchone()
    project_name = project['name'] if project else ''
    
    cursor.execute('DELETE FROM issue WHERE project_id = ?', (project_id,))
    cursor.execute('DELETE FROM reminder WHERE task_id IN (SELECT id FROM task WHERE project_id = ?)', (project_id,))
    cursor.execute('DELETE FROM task WHERE project_id = ?', (project_id,))
    cursor.execute('DELETE FROM phase WHERE project_id = ?', (project_id,))
    cursor.execute('DELETE FROM project WHERE id = ?', (project_id,))
    
    conn.commit()
    conn.close()
    
    # 记录操作日志
    add_log('project', project_id, 'delete', project_name, None, request.current_user.get('person_id'), request.current_user.get('person_name'))
    
    return jsonify({'success': True, 'message': '项目已删除'})

# ========== 项目结项 API ==========

@app.route('/api/projects/<int:project_id>/archive', methods=['POST'])
@check_auth
@require_admin
def archive_project(project_id):
    """结项项目（需要管理员权限）"""
    data = request.get_json(silent=True) or request.json or {}
    conn = get_db()
    cursor = conn.cursor()
    
    # 获取项目信息
    cursor.execute('SELECT * FROM project WHERE id = ?', (project_id,))
    project = cursor.fetchone()
    if not project:
        conn.close()
        return jsonify({'success': False, 'error': '项目不存在'}), 404
    
    # 检查项目状态
    if project['status'] == 'archived':
        conn.close()
        return jsonify({'success': False, 'error': '项目已结项'}), 400
    
    # 更新项目状态为已结项
    archive_notes = data.get('archive_notes', '')
    cursor.execute('''
        UPDATE project SET 
            status = 'archived',
            archived_at = ?,
            archive_notes = ?,
            actual_end_date = COALESCE(?, actual_end_date),
            updated_at = ?
        WHERE id = ?
    ''', (datetime.now().isoformat(), archive_notes, 
          data.get('actual_end_date'), datetime.now().isoformat(), project_id))
    
    # 获取结项统计信息
    cursor.execute('SELECT COUNT(*) FROM task WHERE project_id = ? AND status = "completed"', (project_id,))
    completed_tasks = cursor.fetchone()[0]
    cursor.execute('SELECT COUNT(*) FROM task WHERE project_id = ?', (project_id,))
    total_tasks = cursor.fetchone()[0]
    cursor.execute('SELECT COUNT(*) FROM issue WHERE project_id = ? AND status = "resolved"', (project_id,))
    resolved_issues = cursor.fetchone()[0]
    cursor.execute('SELECT COUNT(*) FROM issue WHERE project_id = ?', (project_id,))
    total_issues = cursor.fetchone()[0]
    
    conn.commit()
    conn.close()
    
    # 记录操作日志
    add_log('project', project_id, 'archive', project['name'], archive_notes, request.current_user.get('person_id'), request.current_user.get('person_name'))
    
    return jsonify({
        'success': True,
        'message': '项目已结项',
        'stats': {
            'completed_tasks': completed_tasks,
            'total_tasks': total_tasks,
            'resolved_issues': resolved_issues,
            'total_issues': total_issues
        }
    })

@app.route('/api/projects/<int:project_id>/unarchive', methods=['POST'])
@check_auth
@require_admin
def unarchive_project(project_id):
    """撤销结项（需要管理员权限）"""
    conn = get_db()
    cursor = conn.cursor()
    
    cursor.execute('SELECT status FROM project WHERE id = ?', (project_id,))
    project = cursor.fetchone()
    if not project:
        conn.close()
        return jsonify({'success': False, 'error': '项目不存在'}), 404
    
    if project['status'] != 'archived':
        conn.close()
        return jsonify({'success': False, 'error': '项目未结项'}), 400
    
    cursor.execute('''
        UPDATE project SET 
            status = 'completed',
            archived_at = NULL,
            updated_at = ?
        WHERE id = ?
    ''', (datetime.now().isoformat(), project_id))
    
    conn.commit()
    conn.close()
    
    return jsonify({'success': True, 'message': '已撤销结项'})

@app.route('/api/projects/archived', methods=['GET'])
def get_archived_projects():
    """获取已结项项目列表"""
    conn = get_db()
    cursor = conn.cursor()
    
    cursor.execute('''
        SELECT p.*, per.name as owner_name
        FROM project p
        LEFT JOIN person per ON p.owner_id = per.id
        WHERE p.status = 'archived'
        ORDER BY p.archived_at DESC
    ''')
    
    projects = [dict(row) for row in cursor.fetchall()]
    
    # 获取每个结项项目的统计信息
    for p in projects:
        cursor.execute('SELECT COUNT(*) FROM task WHERE project_id = ? AND status = "completed"', (p['id'],))
        p['completed_tasks'] = cursor.fetchone()[0]
        cursor.execute('SELECT COUNT(*) FROM task WHERE project_id = ?', (p['id'],))
        p['total_tasks'] = cursor.fetchone()[0]
    
    conn.close()
    
    return jsonify({'success': True, 'projects': projects})

# ========== 阶段管理 API ==========

@app.route('/api/phases', methods=['GET'])
@app.route('/api/phases', methods=['GET'])
@check_auth
def get_phases():
    """获取阶段列表（管理员看全部，普通用户看参与+授权查看项目的阶段）"""
    project_id = request.args.get('project_id')
    include_archived = request.args.get('include_archived', 'false')
    conn = get_db()
    cursor = conn.cursor()
    
    # 数据权限隔离
    current_user = getattr(request, 'current_user', {}) or {}
    is_admin = current_user.get('role') == 'admin'
    person_id = current_user.get('person_id')
    my_project_ids = get_user_project_ids(person_id, is_admin)
    
    if my_project_ids is not None:
        # 普通用户
        if not my_project_ids:
            conn.close()
            return jsonify({'success': True, 'phases': []})
        if project_id and int(project_id) not in my_project_ids:
            conn.close()
            return jsonify({'success': True, 'phases': []})
        
        placeholders = ','.join(['?'] * len(my_project_ids))
        if include_archived == 'true':
            cursor.execute(f'''
                SELECT * FROM phase WHERE project_id IN ({placeholders})
                ORDER BY project_id, order_num
            ''', my_project_ids)
        else:
            cursor.execute(f'''
                SELECT ph.* FROM phase ph
                LEFT JOIN project p ON ph.project_id = p.id
                WHERE ph.project_id IN ({placeholders}) AND p.status != "archived"
                ORDER BY ph.project_id, ph.order_num
            ''', my_project_ids)
    else:
        # 管理员看全部
        if project_id:
            cursor.execute('''
                SELECT ph.* FROM phase ph
                LEFT JOIN project p ON ph.project_id = p.id
                WHERE ph.project_id = ? AND (p.status != "archived" OR ? = "true")
                ORDER BY ph.order_num
            ''', (project_id, include_archived))
        else:
            if include_archived == 'true':
                cursor.execute('SELECT * FROM phase ORDER BY project_id, order_num')
            else:
                cursor.execute('''
                    SELECT ph.* FROM phase ph
                    LEFT JOIN project p ON ph.project_id = p.id
                    WHERE p.status != "archived"
                    ORDER BY ph.project_id, ph.order_num
                ''')
    
    phases = [dict(row) for row in cursor.fetchall()]
    conn.close()
    
    return jsonify({'success': True, 'phases': phases})

@app.route('/api/phases', methods=['POST'])
@check_auth
def create_phase():
    """创建阶段（管理员或项目owner）"""
    data = request.get_json(silent=True) or request.json or {}
    user = request.current_user
    person_id = user.get('person_id')
    
    if user.get('role') != 'admin' and not is_project_owner(data['project_id'], person_id):
        return jsonify({'success': False, 'error': '只有管理员或项目负责人可以创建阶段'}), 403
    
    conn = get_db()
    cursor = conn.cursor()
    
    cursor.execute('''
        INSERT INTO phase (project_id, name, order_num, start_date, end_date, description)
        VALUES (?, ?, ?, ?, ?, ?)
    ''', (data['project_id'], data['name'], data.get('order_num', 0),
          data.get('start_date'), data.get('end_date'), data.get('description')))
    
    phase_id = cursor.lastrowid
    conn.commit()
    conn.close()
    
    return jsonify({'success': True, 'id': phase_id})

@app.route('/api/phases/<int:phase_id>', methods=['PUT'])
@check_auth
def update_phase(phase_id):
    """更新阶段（管理员或项目owner）"""
    data = request.get_json(silent=True) or request.json or {}
    user = request.current_user
    person_id = user.get('person_id')
    
    # 获取阶段所属项目ID
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute('SELECT project_id FROM phase WHERE id = ?', (phase_id,))
    phase = cursor.fetchone()
    if not phase:
        conn.close()
        return jsonify({'success': False, 'error': '阶段不存在'}), 404
    
    if user.get('role') != 'admin' and not is_project_owner(phase['project_id'], person_id):
        conn.close()
        return jsonify({'success': False, 'error': '只有管理员或项目负责人可以修改阶段'}), 403
    
    cursor.execute('''
        UPDATE phase SET 
            name = COALESCE(?, name),
            order_num = COALESCE(?, order_num),
            status = COALESCE(?, status),
            start_date = COALESCE(?, start_date),
            end_date = COALESCE(?, end_date),
            description = COALESCE(?, description),
            updated_at = ?
        WHERE id = ?
    ''', (data.get('name'), data.get('order_num'), data.get('status'),
          data.get('start_date'), data.get('end_date'), data.get('description'),
          datetime.now().isoformat(), phase_id))
    
    conn.commit()
    conn.close()
    
    return jsonify({'success': True})

@app.route('/api/phases/<int:phase_id>', methods=['DELETE'])
@check_auth
def delete_phase(phase_id):
    """删除阶段（管理员或项目owner）"""
    user = request.current_user
    person_id = user.get('person_id')
    
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute('SELECT project_id FROM phase WHERE id = ?', (phase_id,))
    phase = cursor.fetchone()
    if not phase:
        conn.close()
        return jsonify({'success': False, 'error': '阶段不存在'}), 404
    
    if user.get('role') != 'admin' and not is_project_owner(phase['project_id'], person_id):
        conn.close()
        return jsonify({'success': False, 'error': '只有管理员或项目负责人可以删除阶段'}), 403
    
    # 删除阶段下的任务
    cursor.execute('DELETE FROM task WHERE phase_id = ?', (phase_id,))
    # 删除阶段
    cursor.execute('DELETE FROM phase WHERE id = ?', (phase_id,))
    
    conn.commit()
    conn.close()
    
    return jsonify({'success': True, 'deleted': True})

@app.route('/api/phases/<int:phase_id>', methods=['GET'])
def get_phase(phase_id):
    """获取单个阶段详情"""
    conn = get_db()
    cursor = conn.cursor()
    
    cursor.execute('SELECT * FROM phase WHERE id = ?', (phase_id,))
    row = cursor.fetchone()
    
    conn.close()
    
    if row:
        return jsonify({'success': True, 'phase': dict(row)})
    return jsonify({'success': False, 'error': 'Phase not found'}), 404

# ========== 任务管理 API ==========

@app.route('/api/tasks', methods=['GET'])
@check_auth
def get_tasks():
    """获取任务列表（管理员看全部，普通用户看参与+授权查看项目的所有任务）"""
    project_id = request.args.get('project_id')
    phase_id = request.args.get('phase_id')
    status = request.args.get('status')
    include_archived = request.args.get('include_archived', 'false')
    
    conn = get_db()
    cursor = conn.cursor()
    
    query = '''SELECT t.*, per.name as assignee_name, p.name as project_name, p.status as project_status
               FROM task t 
               LEFT JOIN person per ON t.assignee_id = per.id
               LEFT JOIN project p ON t.project_id = p.id
               WHERE 1=1'''
    params = []
    
    # 数据权限隔离
    current_user = getattr(request, 'current_user', {}) or {}
    is_admin = current_user.get('role') == 'admin'
    person_id = current_user.get('person_id')
    my_project_ids = get_user_project_ids(person_id, is_admin)
    
    if my_project_ids is not None:
        if not my_project_ids:
            conn.close()
            return jsonify({'success': True, 'tasks': []})
        placeholders = ','.join(['?'] * len(my_project_ids))
        query += f' AND t.project_id IN ({placeholders})'
        params.extend(my_project_ids)
    
    # 默认排除已结项项目的任务
    if include_archived != 'true':
        query += ' AND p.status != "archived"'
    
    if project_id:
        query += ' AND t.project_id = ?'
        params.append(project_id)
    if phase_id:
        query += ' AND t.phase_id = ?'
        params.append(phase_id)
    if status:
        query += ' AND t.status = ?'
        params.append(status)
    
    query += ' ORDER BY t.due_date'
    cursor.execute(query, params)
    
    tasks = [dict(row) for row in cursor.fetchall()]
    
    # 附加每个任务的延期次数
    if tasks:
        task_ids = [t['id'] for t in tasks]
        placeholders = ','.join(['?'] * len(task_ids))
        cursor.execute(f'''
            SELECT task_id, COUNT(*) as delay_count
            FROM task_due_date_history
            WHERE task_id IN ({placeholders})
            AND new_due_date > old_due_date
            GROUP BY task_id
        ''', task_ids)
        delay_map = {row['task_id']: row['delay_count'] for row in cursor.fetchall()}
        for t in tasks:
            t['delay_count'] = delay_map.get(t['id'], 0)

        # Phase 3: 查询每个任务的参与人
        task_id_list = [t['id'] for t in tasks]
        if task_id_list:
            placeholders_p = ','.join(['?'] * len(task_id_list))
            cursor.execute(
                f'SELECT tp.task_id, tp.person_id, tp.role, p.name FROM task_participant tp LEFT JOIN person p ON tp.person_id = p.id WHERE tp.task_id IN ({placeholders_p}) ORDER BY tp.added_at',
                task_id_list
            )
            part_map = {}
            for r in cursor.fetchall():
                tid = r['task_id']
                if tid not in part_map:
                    part_map[tid] = []
                part_map[tid].append({'person_id': r['person_id'], 'name': r['name'], 'role': r['role']})
            for t in tasks:
                t['participants'] = part_map.get(t['id'], [])

    conn.close()

    return jsonify({'success': True, 'tasks': ensure_task_start_date(tasks)})

@app.route('/api/tasks', methods=['POST'])
@check_auth
def create_task():
    """创建任务（管理员或项目owner可创建）"""
    data = request.get_json(silent=True) or request.json or {}
    user = request.current_user
    person_id = user.get('person_id')
    
    # 权限检查：管理员或项目owner
    if user.get('role') != 'admin' and not is_project_owner(data['project_id'], person_id):
        return jsonify({'success': False, 'error': '只有管理员或项目负责人可以创建任务'}), 403
    
    conn = get_db()
    cursor = conn.cursor()
    
    cursor.execute('''
        INSERT INTO task (project_id, phase_id, name, description, priority, due_date, start_date, assignee_id)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
    ''', (data['project_id'], data.get('phase_id'), data['name'],
          data.get('description', ''), data.get('priority', 'medium'), 
          data.get('due_date'), data.get('start_date'), data.get('assignee_id')))
    
    task_id = cursor.lastrowid

    # 处理参与人（Phase 2）
    participants = data.get('participants', [])
    operator_for_p = getattr(request, 'current_user', {}) or {}
    operator_id_p = operator_for_p.get('person_id') or data.get('operator_id')
    for p in participants:
        pid = p.get('person_id')
        role = p.get('role', 'participant')
        if not pid:
            continue
        cursor.execute('INSERT OR IGNORE INTO task_participant (task_id, person_id, role, added_by) VALUES (?, ?, ?, ?)', (task_id, pid, role, operator_id_p))

    conn.commit()
    conn.close()
    
    # 更新进度链
    update_progress_chain(data['project_id'], data.get('phase_id'))
    
    # 记录操作日志
    operator = getattr(request, 'current_user', {}) or {}
    add_log('task', task_id, 'create', None, data.get('name'), operator.get('person_id'), operator.get('person_name'))
    
    # 通知被分配人
    if data.get('assignee_id'):
        create_notification(
            data['assignee_id'], 'task_assign',
            f'新任务分配: {data.get("name")}',
            f'{operator.get("person_name", "系统")} 将任务「{data.get("name")}」分配给了你',
            'task', task_id
        )
    
    return jsonify({'success': True, 'id': task_id})

@app.route('/api/tasks/<int:task_id>', methods=['GET'])
def get_task(task_id):
    """获取任务详情"""
    conn = get_db()
    cursor = conn.cursor()
    
    cursor.execute('''
        SELECT t.*, per.name as assignee_name, p.name as project_name
        FROM task t
        LEFT JOIN person per ON t.assignee_id = per.id
        LEFT JOIN project p ON t.project_id = p.id
        WHERE t.id = ?
    ''', (task_id,))
    row = cursor.fetchone()
    
    if not row:
        conn.close()
        return jsonify({'success': False, 'error': '任务不存在'}), 404
    
    task = dict(row)
    ensure_task_start_date(task)
    conn.close()
    
    return jsonify({'success': True, 'task': task})

@app.route('/api/tasks/<int:task_id>', methods=['PUT'])
@check_auth
def update_task(task_id):
    """更新任务（管理员、项目owner、或任务assignee可修改）"""
    data = request.get_json(silent=True) or request.json or {}
    user = request.current_user
    person_id = user.get('person_id')
    
    conn = get_db()
    cursor = conn.cursor()
    
    # 获取任务信息（用于进度联动+日期变更记录）
    cursor.execute('SELECT project_id, phase_id, assignee_id, due_date FROM task WHERE id = ?', (task_id,))
    task_info = cursor.fetchone()
    if not task_info:
        conn.close()
        return jsonify({'success': False, 'error': '任务不存在'}), 404
    
    # 权限检查：管理员 or 项目owner or 任务assignee
    project_id = task_info['project_id']
    phase_id = task_info['phase_id']
    old_assignee_id = task_info['assignee_id']
    old_due_date = task_info['due_date']
    if (user.get('role') != 'admin' and 
        not is_project_owner(project_id, person_id) and 
        old_assignee_id != person_id):
        conn.close()
        return jsonify({'success': False, 'error': '只能修改自己负责的任务'}), 403
    
    # 如果进度设置为100，自动标记为已完成
    if data.get('progress') == 100:
        data['status'] = 'completed'
        data['completed_date'] = datetime.now().strftime('%Y-%m-%d')
    
    # 如果状态变为in_progress，自动设置start_date（如果为空）
    if data.get('status') == 'in_progress':
        cursor.execute('SELECT start_date FROM task WHERE id = ?', (task_id,))
        current_start = cursor.fetchone()
        if not current_start or not current_start['start_date']:
            data['start_date'] = datetime.now().strftime('%Y-%m-%d')
    
    # 如果状态从completed改为其他状态，清除completed_date
    if data.get('status') and data.get('status') != 'completed':
        if task_info:  # task_info在前面已获取
            data['completed_date'] = None  # 清除完成日期
    
    # ★ 动态构建 SET 子句：区分"本次没传该字段(保持不变)"与"显式传 None(清空)"
    #   旧写法 `col = COALESCE(?, col)` 无法清空——传 NULL 会被 COALESCE 挡回旧值，
    #   导致「从 completed 退回其他状态」时 completed_date 清不掉，
    #   脏数据残留于 task#88（RPA财务领域机器人迁移：in_progress 却带 completed_date=2026-10-24），
    #   并虚增当月完成数（2026-10 虚高 1 个）。
    #   前端契约：编辑弹窗不传 status/completed_date，看板拖拽才显式传，
    #   故"未传=不改、传 null=清空"的语义与前端完全一致。
    _UPDATABLE = ('name', 'description', 'status', 'priority', 'due_date', 'start_date',
                   'progress', 'completed_date', 'notes', 'assignee_id', 'phase_id',
                   'project_id', 'rating')
    _set_parts, _set_vals = [], []
    for _col in _UPDATABLE:
        if _col in data:
            _set_parts.append(f"{_col} = ?")
            _set_vals.append(data[_col])
    _set_parts.append('updated_at = ?')
    _set_vals.append(datetime.now().isoformat())
    _set_vals.append(task_id)
    cursor.execute(f'UPDATE task SET {", ".join(_set_parts)} WHERE id = ?', _set_vals)
    
    # 记录截止日期变更历史
    new_due_date = data.get('due_date')
    if new_due_date and str(new_due_date) != str(old_due_date or ''):
        operator = getattr(request, 'current_user', {}) or {}
        cursor.execute('''
            INSERT INTO task_due_date_history (task_id, old_due_date, new_due_date, reason, operator_id, operator_name)
            VALUES (?, ?, ?, ?, ?, ?)
        ''', (task_id, old_due_date, new_due_date, data.get('delay_reason', ''), 
              operator.get('person_id'), operator.get('person_name')))
    
    # 记录负责人变更历史
    new_assignee_id = data.get('assignee_id')
    if new_assignee_id and str(new_assignee_id) != str(old_assignee_id or ''):
        operator = getattr(request, 'current_user', {}) or {}
        # 查询新旧负责人姓名
        old_name = ''
        new_name = ''
        if old_assignee_id:
            cursor.execute('SELECT name FROM person WHERE id = ?', (old_assignee_id,))
            row = cursor.fetchone()
            if row:
                old_name = row['name']
        if new_assignee_id:
            cursor.execute('SELECT name FROM person WHERE id = ?', (new_assignee_id,))
            row = cursor.fetchone()
            if row:
                new_name = row['name']
        cursor.execute('''
            INSERT INTO task_assignee_history (task_id, old_assignee_id, new_assignee_id, old_assignee_name, new_assignee_name, reason, operator_id, operator_name)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ''', (task_id, old_assignee_id, new_assignee_id, old_name, new_name, data.get('assignee_change_reason', ''),
              operator.get('person_id'), operator.get('person_name')))
    
    conn.commit()
    conn.close()
    
    # 更新进度链（任务变更 → 阶段进度 → 项目进度）
    new_phase_id = data.get('phase_id', phase_id)
    new_project_id = data.get('project_id', project_id)
    
    # 如果项目变更，需要更新新旧两个项目的进度
    if new_project_id != project_id:
        project_progress = update_progress_chain(project_id, phase_id)  # 原项目进度
        update_progress_chain(new_project_id, new_phase_id)  # 新项目进度
    else:
        project_progress = update_progress_chain(project_id, new_phase_id)
    
    # 记录操作日志
    operator = getattr(request, 'current_user', {}) or {}
    log_action = 'update'
    if data.get('progress') == 100:
        log_action = 'complete'
    elif data.get('status') == 'completed':
        log_action = 'complete'
    add_log('task', task_id, log_action, None, json.dumps(data, ensure_ascii=False), operator.get('person_id'), operator.get('person_name'))
    
    # 通知：分配变更
    new_assignee = data.get('assignee_id')
    if new_assignee and str(new_assignee) != str(old_assignee_id or ''):
        create_notification(
            new_assignee, 'task_assign',
            f'任务重新分配: {data.get("name", "")}',
            f'{operator.get("person_name", "系统")} 将任务分配给了你',
            'task', task_id
        )
    
    # 通知：任务完成 → 通知项目owner
    if log_action == 'complete':
        conn2 = get_db()
        cur2 = conn2.cursor()
        cur2.execute('SELECT owner_id FROM project WHERE id = ?', (project_id,))
        proj_row = cur2.fetchone()
        conn2.close()
        if proj_row and proj_row['owner_id'] and proj_row['owner_id'] != operator.get('person_id'):
            create_notification(
                proj_row['owner_id'], 'task_complete',
                f'任务完成: {data.get("name", "")}',
                f'{operator.get("person_name", "未知")} 完成了任务「{data.get("name", "")}」',
                'task', task_id
            )
    
    return jsonify({'success': True, 'project_progress': project_progress})

@app.route('/api/tasks/<int:task_id>', methods=['DELETE'])
@check_auth
def delete_task(task_id):
    """删除任务（管理员或项目owner可删除）"""
    conn = get_db()
    cursor = conn.cursor()
    
    # 获取任务信息（用于进度联动）
    cursor.execute('SELECT project_id, phase_id, name FROM task WHERE id = ?', (task_id,))
    task_info = cursor.fetchone()
    if not task_info:
        conn.close()
        return jsonify({'success': False, 'error': '任务不存在'}), 404
    
    # 权限检查
    user = request.current_user
    person_id = user.get('person_id')
    if user.get('role') != 'admin' and not is_project_owner(task_info['project_id'], person_id):
        conn.close()
        return jsonify({'success': False, 'error': '只有管理员或项目负责人可以删除任务'}), 403
    
    task_name = task_info['name']
    
    cursor.execute('DELETE FROM reminder WHERE task_id = ?', (task_id,))
    cursor.execute('DELETE FROM task WHERE id = ?', (task_id,))
    
    conn.commit()
    conn.close()
    
    # 更新进度链
    if task_info:
        update_progress_chain(task_info['project_id'], task_info['phase_id'])
    
    # 记录操作日志
    add_log('task', task_id, 'delete', task_name, None, request.current_user.get('person_id'), request.current_user.get('person_name'))
    
    return jsonify({'success': True})

# ========== 问题管理 API ==========

@app.route('/api/issues', methods=['GET'])
@check_auth
def get_issues():
    """获取问题列表（管理员看全部，普通用户看参与+授权查看项目的问题）"""
    project_id = request.args.get('project_id')
    status = request.args.get('status')
    include_archived = request.args.get('include_archived', 'false')
    
    conn = get_db()
    cursor = conn.cursor()
    
    query = '''SELECT i.*, per.name as assignee_name, p.name as project_name, p.status as project_status,
               ph.name as phase_name, ph.order_num as phase_order
               FROM issue i
               LEFT JOIN person per ON i.assignee_id = per.id
               LEFT JOIN project p ON i.project_id = p.id
               LEFT JOIN phase ph ON i.phase_id = ph.id
               WHERE 1=1'''
    params = []
    
    # 数据权限隔离
    current_user = getattr(request, 'current_user', {}) or {}
    is_admin = current_user.get('role') == 'admin'
    person_id = current_user.get('person_id')
    my_project_ids = get_user_project_ids(person_id, is_admin)
    
    if my_project_ids is not None:
        if not my_project_ids:
            conn.close()
            return jsonify({'success': True, 'issues': []})
        placeholders = ','.join(['?'] * len(my_project_ids))
        query += f' AND i.project_id IN ({placeholders})'
        params.extend(my_project_ids)
    
    # 默认排除已结项项目的问题
    if include_archived != 'true':
        query += ' AND p.status != "archived"'
    
    if project_id:
        query += ' AND i.project_id = ?'
        params.append(project_id)
    if status:
        # 支持多状态过滤（逗号分隔，如 status=open,in_progress）
        statuses = [s.strip() for s in status.split(',')]
        placeholders = ','.join(['?'] * len(statuses))
        query += f' AND i.status IN ({placeholders})'
        params.extend(statuses)
    
    query += ' ORDER BY i.severity DESC, i.created_at DESC'
    cursor.execute(query, params)
    
    issues = [dict(row) for row in cursor.fetchall()]
    conn.close()
    
    return jsonify({'success': True, 'issues': issues})

@app.route('/api/issues', methods=['POST'])
@check_auth
def create_issue():
    """创建问题（管理员、项目owner、项目参与者可创建）"""
    data = request.get_json(silent=True) or request.json or {}
    user = request.current_user
    person_id = user.get('person_id')
    
    # 权限检查：管理员 or 项目owner or 项目参与者（非查看者）
    if user.get('role') != 'admin':
        if not is_project_participant(data['project_id'], person_id):
            # 查看者不能创建问题
            if is_project_viewer(data['project_id'], person_id):
                return jsonify({'success': False, 'error': '查看者不能创建问题，如需操作请联系项目负责人'}), 403
            return jsonify({'success': False, 'error': '只有项目参与者可以创建问题'}), 403
    
    conn = get_db()
    cursor = conn.cursor()
    
    cursor.execute('''
        INSERT INTO issue (project_id, task_id, phase_id, title, description, severity, assignee_id)
        VALUES (?, ?, ?, ?, ?, ?, ?)
    ''', (data['project_id'], data.get('task_id'), data.get('phase_id'), data['title'],
          data.get('description', ''), data.get('severity', 'medium'), data.get('assignee_id')))
    
    issue_id = cursor.lastrowid
    conn.commit()
    conn.close()
    
    return jsonify({'success': True, 'id': issue_id})

@app.route('/api/issues/<int:issue_id>', methods=['PUT'])
@check_auth
def update_issue(issue_id):
    """更新问题（管理员、项目owner、或问题assignee可修改）"""
    data = request.get_json(silent=True) or request.json or {}
    user = request.current_user
    person_id = user.get('person_id')
    
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute('SELECT project_id, assignee_id FROM issue WHERE id = ?', (issue_id,))
    issue_info = cursor.fetchone()
    if not issue_info:
        conn.close()
        return jsonify({'success': False, 'error': '问题不存在'}), 404
    
    # 权限检查：管理员 or 项目owner or 问题assignee
    if (user.get('role') != 'admin' and 
        not is_project_owner(issue_info['project_id'], person_id) and
        issue_info['assignee_id'] != person_id):
        conn.close()
        return jsonify({'success': False, 'error': '只能修改自己负责的问题'}), 403
    
    if data.get('status') == 'resolved':
        data['resolved_at'] = datetime.now().isoformat()
    
    cursor.execute('''
        UPDATE issue SET 
            title = COALESCE(?, title),
            description = COALESCE(?, description),
            severity = COALESCE(?, severity),
            status = COALESCE(?, status),
            solution = COALESCE(?, solution),
            resolved_at = COALESCE(?, resolved_at),
            notes = COALESCE(?, notes),
            assignee_id = COALESCE(?, assignee_id),
            phase_id = COALESCE(?, phase_id)
        WHERE id = ?
    ''', (data.get('title'), data.get('description'), data.get('severity'),
          data.get('status'), data.get('solution'), data.get('resolved_at'),
          data.get('notes'), data.get('assignee_id'), data.get('phase_id'), issue_id))
    
    conn.commit()
    conn.close()
    
    # 重要问题写入Memos
    if data.get('severity') == 'high' and data.get('status') == 'resolved':
        write_issue_to_memos(issue_id, data)
    
    return jsonify({'success': True})

@app.route('/api/issues/<int:issue_id>', methods=['GET'])
def get_issue(issue_id):
    """获取单个问题详情"""
    conn = get_db()
    cursor = conn.cursor()
    
    cursor.execute('''
        SELECT i.*, p.name as project_name, per.name as assignee_name
        FROM issue i
        LEFT JOIN project p ON i.project_id = p.id
        LEFT JOIN person per ON i.assignee_id = per.id
        WHERE i.id = ?
    ''', (issue_id,))
    
    row = cursor.fetchone()
    conn.close()
    
    if not row:
        return jsonify({'success': False, 'error': '问题不存在'}), 404
    
    issue = dict(row)
    return jsonify({'success': True, 'issue': issue})

@app.route('/api/issues/<int:issue_id>', methods=['DELETE'])
@check_auth
def delete_issue(issue_id):
    """删除问题（管理员或项目owner）"""
    user = request.current_user
    person_id = user.get('person_id')
    
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute('SELECT project_id FROM issue WHERE id = ?', (issue_id,))
    issue = cursor.fetchone()
    if not issue:
        conn.close()
        return jsonify({'success': False, 'error': '问题不存在'}), 404
    
    if user.get('role') != 'admin' and not is_project_owner(issue['project_id'], person_id):
        conn.close()
        return jsonify({'success': False, 'error': '只有管理员或项目负责人可以删除问题'}), 403
    
    cursor.execute('DELETE FROM issue WHERE id = ?', (issue_id,))
    conn.commit()
    deleted = cursor.rowcount > 0
    conn.close()
    
    if deleted:
        return jsonify({'success': True, 'message': '问题已删除'})
    else:
        return jsonify({'success': False, 'error': '删除失败'}), 500

# ========== 项目查看者授权 API ==========

@app.route('/api/projects/<int:project_id>/viewers', methods=['GET'])
@check_auth
def get_project_viewers(project_id):
    """获取项目的查看者列表（管理员或项目owner可查看）"""
    user = request.current_user
    person_id = user.get('person_id')
    
    if user.get('role') != 'admin' and not is_project_owner(project_id, person_id):
        return jsonify({'success': False, 'error': '只有管理员或项目负责人可以查看查看者列表'}), 403
    
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute('''
        SELECT pv.*, per.name as person_name, per.position as person_position,
               u.username, granter.name as granted_by_name
        FROM project_viewer pv
        LEFT JOIN person per ON pv.person_id = per.id
        LEFT JOIN pm_user u ON u.person_id = pv.person_id
        LEFT JOIN person granter ON pv.granted_by = granter.id
        WHERE pv.project_id = ?
        ORDER BY pv.granted_at DESC
    ''', (project_id,))
    
    viewers = [dict(row) for row in cursor.fetchall()]
    conn.close()
    
    return jsonify({'success': True, 'viewers': viewers})

@app.route('/api/projects/<int:project_id>/viewers', methods=['POST'])
@check_auth
def add_project_viewer(project_id):
    """添加项目查看者（管理员或项目owner可授权）"""
    user = request.current_user
    person_id = user.get('person_id')
    
    if user.get('role') != 'admin' and not is_project_owner(project_id, person_id):
        return jsonify({'success': False, 'error': '只有管理员或项目负责人可以授权查看权限'}), 403
    
    data = request.get_json(silent=True) or request.json or {}
    viewer_person_id = data.get('person_id')
    if not viewer_person_id:
        return jsonify({'success': False, 'error': '缺少person_id'}), 400
    
    # 不能给已经是参与者的人授权（他们已经有权限了）
    if is_project_participant(project_id, viewer_person_id):
        return jsonify({'success': False, 'error': '该人员已是项目参与者，无需额外授权'}), 400
    
    # 不能给项目owner授权
    if is_project_owner(project_id, viewer_person_id):
        return jsonify({'success': False, 'error': '该人员已是项目负责人'}), 400
    
    conn = get_db()
    cursor = conn.cursor()
    try:
        cursor.execute('''
            INSERT INTO project_viewer (project_id, person_id, granted_by)
            VALUES (?, ?, ?)
        ''', (project_id, viewer_person_id, person_id))
        conn.commit()
        viewer_id = cursor.lastrowid
        conn.close()
        
        # 记录操作日志
        add_log('project', project_id, 'add_viewer', f'授权查看权限给人员ID:{viewer_person_id}', None, person_id, user.get('person_name'))
        
        return jsonify({'success': True, 'id': viewer_id})
    except Exception as e:
        conn.close()
        if 'UNIQUE constraint' in str(e):
            return jsonify({'success': False, 'error': '该人员已有查看权限'}), 400
        return jsonify({'success': False, 'error': str(e)}), 500

@app.route('/api/projects/<int:project_id>/viewers/<int:viewer_person_id>', methods=['DELETE'])
@check_auth
def remove_project_viewer(project_id, viewer_person_id):
    """移除项目查看者（管理员或项目owner可撤销）"""
    user = request.current_user
    person_id = user.get('person_id')
    
    if user.get('role') != 'admin' and not is_project_owner(project_id, person_id):
        return jsonify({'success': False, 'error': '只有管理员或项目负责人可以撤销查看权限'}), 403
    
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute('DELETE FROM project_viewer WHERE project_id = ? AND person_id = ?', (project_id, viewer_person_id))
    conn.commit()
    deleted = cursor.rowcount > 0
    conn.close()
    
    if deleted:
        add_log('project', project_id, 'remove_viewer', f'撤销人员ID:{viewer_person_id}的查看权限', None, person_id, user.get('person_name'))
        return jsonify({'success': True, 'message': '已撤销查看权限'})
    else:
        return jsonify({'success': False, 'error': '未找到该查看者记录'}), 404

# ========== 统计分析 API ==========

@app.route('/api/stats', methods=['GET'])
def get_stats():
    """获取统计数据（排除已结项项目）"""
    conn = get_db()
    cursor = conn.cursor()
    
    # 项目统计（排除已结项）
    cursor.execute('SELECT COUNT(*) FROM project WHERE status != "archived"')
    total_projects = cursor.fetchone()[0]
    
    cursor.execute('SELECT COUNT(*) FROM project WHERE status = "in_progress"')
    active_projects = cursor.fetchone()[0]
    
    cursor.execute('SELECT COUNT(*) FROM project WHERE status = "completed"')
    completed_projects = cursor.fetchone()[0]
    
    cursor.execute('SELECT COUNT(*) FROM project WHERE status = "archived"')
    archived_projects = cursor.fetchone()[0]
    
    # 任务统计（仅统计未结项项目的任务）
    cursor.execute('SELECT COUNT(*) FROM task WHERE project_id NOT IN (SELECT id FROM project WHERE status = "archived")')
    total_tasks = cursor.fetchone()[0]
    
    cursor.execute('SELECT COUNT(*) FROM task WHERE status = "completed" AND project_id NOT IN (SELECT id FROM project WHERE status = "archived")')
    completed_tasks = cursor.fetchone()[0]
    
    cursor.execute('SELECT COUNT(*) FROM task WHERE (status = "delayed" OR (status != "completed" AND due_date < ?)) AND project_id NOT IN (SELECT id FROM project WHERE status = "archived")', 
                   (datetime.now().strftime('%Y-%m-%d'),))
    delayed_tasks = cursor.fetchone()[0]
    
    # 问题统计（仅统计未结项项目的问题）
    cursor.execute('SELECT COUNT(*) FROM issue WHERE project_id NOT IN (SELECT id FROM project WHERE status = "archived")')
    total_issues = cursor.fetchone()[0]
    
    cursor.execute('SELECT COUNT(*) FROM issue WHERE status = "open" AND project_id NOT IN (SELECT id FROM project WHERE status = "archived")')
    open_issues = cursor.fetchone()[0]
    
    cursor.execute('SELECT COUNT(*) FROM issue WHERE status = "in_progress" AND project_id NOT IN (SELECT id FROM project WHERE status = "archived")')
    in_progress_issues = cursor.fetchone()[0]
    
    cursor.execute('SELECT COUNT(*) FROM issue WHERE status = "resolved" AND project_id NOT IN (SELECT id FROM project WHERE status = "archived")')
    resolved_issues = cursor.fetchone()[0]
    
    cursor.execute('SELECT COUNT(*) FROM issue WHERE status != "resolved" AND severity = "high" AND project_id NOT IN (SELECT id FROM project WHERE status = "archived")')
    high_priority_issues = cursor.fetchone()[0]
    
    conn.close()
    
    return jsonify({
        'success': True,
        'stats': {
            'projects': {
                'total': total_projects,
                'active': active_projects,
                'completed': completed_projects,
                'archived': archived_projects
            },
            'tasks': {
                'total': total_tasks,
                'completed': completed_tasks,
                'delayed': delayed_tasks,
                'completion_rate': round(completed_tasks / total_tasks * 100, 1) if total_tasks > 0 else 0
            },
            'issues': {
                'total': total_issues,
                'open': open_issues,
                'in_progress': in_progress_issues,
                'resolved': resolved_issues,
                'high_priority_open': high_priority_issues,
                'resolution_rate': round(resolved_issues / total_issues * 100, 1) if total_issues > 0 else 0
            }
        }
    })

# ========== 辅助函数 ==========

def calculate_phase_progress(phase_id):
    """计算阶段进度（基于该阶段下所有任务的完成情况）"""
    conn = get_db()
    cursor = conn.cursor()
    
    cursor.execute('SELECT COUNT(*) FROM task WHERE phase_id = ?', (phase_id,))
    total_tasks = cursor.fetchone()[0]
    
    if total_tasks == 0:
        return 0
    
    cursor.execute('SELECT COUNT(*) FROM task WHERE phase_id = ? AND status = "completed"', (phase_id,))
    completed_tasks = cursor.fetchone()[0]
    
    conn.close()
    
    return round(completed_tasks / total_tasks * 100, 1)

def calculate_project_progress(project_id):
    """计算项目进度（基于所有任务的完成情况）"""
    conn = get_db()
    cursor = conn.cursor()
    
    cursor.execute('SELECT COUNT(*) FROM task WHERE project_id = ?', (project_id,))
    total_tasks = cursor.fetchone()[0]
    
    if total_tasks == 0:
        return 0
    
    cursor.execute('SELECT COUNT(*) FROM task WHERE project_id = ? AND status = "completed"', (project_id,))
    completed_tasks = cursor.fetchone()[0]
    
    conn.close()
    
    return round(completed_tasks / total_tasks * 100, 1)

def update_progress_chain(project_id, phase_id=None):
    """更新进度链：任务变更 → 更新阶段进度 → 更新项目进度"""
    conn = get_db()
    cursor = conn.cursor()
    
    # 如果有phase_id，更新阶段进度
    if phase_id:
        phase_progress = calculate_phase_progress(phase_id)
        cursor.execute('UPDATE phase SET progress = ?, updated_at = ? WHERE id = ?',
                      (phase_progress, datetime.now().isoformat(), phase_id))
    
    # 更新项目进度
    project_progress = calculate_project_progress(project_id)
    cursor.execute('UPDATE project SET progress = ?, updated_at = ? WHERE id = ?',
                  (project_progress, datetime.now().isoformat(), project_id))
    
    conn.commit()
    conn.close()
    
    return project_progress

def write_issue_to_memos(issue_id, data):
    """将重要问题写入Memos"""
    content = f"#项目管理 #问题解决\n\n问题: {data.get('title')}\n解决方案: {data.get('solution')}"
    subprocess.run(['python3', MEMOS_SCRIPT, content], capture_output=True)

def send_dingtalk_notification(message):
    """发送钉钉通知（copaw channel send；旧版 copaw notify 命令已不存在）"""
    try:
        cmd = ['copaw', 'channel', 'send',
               '--agent-id', os.environ.get('PM_AGENT_ID', 'default'),
               '--channel', 'dingtalk',
               '--target-user', os.environ.get('PM_TARGET_USER', 'YOUR_DINGTALK_USER_ID'),
               '--target-session', os.environ.get('PM_TARGET_SESSION', 'Ux/CHNs='),
               '--text', message]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=90)
        if result.returncode != 0:
            print(f"钉钉通知发送失败 rc={result.returncode}: {result.stderr[:200]}")
            return False
        return '"success": true' in result.stdout
    except Exception as e:
        print(f"钉钉通知发送失败: {e}")
        return False

# ========== 提醒管理 API ==========

@app.route('/api/reminders', methods=['GET'])
def get_reminders():
    """获取提醒列表"""
    status = request.args.get('status', '')
    task_id = request.args.get('task_id', '')
    
    conn = get_db()
    cursor = conn.cursor()
    
    query = 'SELECT r.*, t.name as task_name, t.due_date as task_due_date, t.status as task_status, t.progress as task_progress FROM reminder r LEFT JOIN task t ON r.task_id = t.id WHERE 1=1'
    params = []
    
    if status:
        query += ' AND r.status = ?'
        params.append(status)
    if task_id:
        query += ' AND r.task_id = ?'
        params.append(task_id)
    
    # upcoming=1：仅返回“即将到期/当前确实逾期”且任务仍未完成的提醒（Dashboard 用）
    if request.args.get('upcoming') == '1':
        today_str = datetime.now().strftime('%Y-%m-%d')
        horizon = (datetime.now() + timedelta(days=7)).strftime('%Y-%m-%d')
        query += (" AND t.status IN ('in_progress', 'pending')"
                  " AND (COALESCE(t.due_date, r.reminder_date) BETWEEN ? AND ?"
                  "      OR COALESCE(t.due_date, r.reminder_date) < ?)")
        params.extend([today_str, horizon, today_str])
    
    query += ' ORDER BY r.reminder_date ASC'
    cursor.execute(query, params)
    
    reminders = [dict(row) for row in cursor.fetchall()]
    conn.close()
    
    # 同一任务可能有多条提醒记录（不同档位/历史快照），Dashboard 需按任务去重取最新一条
    if request.args.get('upcoming') == '1':
        latest = {}
        for item in reminders:
            tid = item.get('task_id')
            if tid not in latest or (item.get('id') or 0) > (latest[tid].get('id') or 0):
                latest[tid] = item
        reminders = sorted(latest.values(), key=lambda x: (x.get('due_date') or '', x.get('id') or 0))
    
    # 前端 Dashboard 渲染依赖 name / due_date / is_delayed，这里补齐别名，避免 undefined
    today_str = datetime.now().strftime('%Y-%m-%d')
    for item in reminders:
        item['name'] = item.get('task_name') or ''
        item['due_date'] = item.get('task_due_date') or item.get('reminder_date') or ''
        # 延期标记以“当前实际截止日是否已过”为准，不沿用历史 reminder_type 快照
        item['is_delayed'] = 1 if (item['due_date'] and item['due_date'] < today_str) else 0
        item['is_overdue_type'] = 1 if item.get('reminder_type') == 'overdue' else 0
    
    return jsonify({'success': True, 'reminders': reminders})

@app.route('/api/reminders', methods=['POST'])
def create_reminder():
    """创建提醒"""
    data = request.get_json(silent=True) or request.json or {}
    conn = get_db()
    cursor = conn.cursor()
    
    cursor.execute('''
        INSERT INTO reminder (task_id, reminder_type, reminder_date, status)
        VALUES (?, ?, ?, 'pending')
    ''', (data.get('task_id'), data.get('reminder_type'), data.get('reminder_date')))
    
    reminder_id = cursor.lastrowid
    conn.commit()
    conn.close()
    
    return jsonify({'success': True, 'id': reminder_id})

@app.route('/api/reminders/<int:reminder_id>', methods=['PUT'])
def update_reminder(reminder_id):
    """更新提醒状态"""
    data = request.get_json(silent=True) or request.json or {}
    conn = get_db()
    cursor = conn.cursor()
    
    cursor.execute('''
        UPDATE reminder SET status = ?, sent_at = ? WHERE id = ?
    ''', (data.get('status', 'sent'), datetime.now().isoformat(), reminder_id))
    
    conn.commit()
    conn.close()
    
    return jsonify({'success': True})

@app.route('/api/reminders/check', methods=['GET'])
def check_due_reminders():
    """检查需要发送的提醒"""
    today = datetime.now().strftime('%Y-%m-%d')
    
    conn = get_db()
    cursor = conn.cursor()
    
    # 查找今日需要发送的提醒
    cursor.execute('''
        SELECT r.*, t.name as task_name, p.name as project_name
        FROM reminder r
        LEFT JOIN task t ON r.task_id = t.id
        LEFT JOIN project p ON t.project_id = p.id
        WHERE r.reminder_date = ? AND r.status = 'pending'
    ''', (today))
    
    reminders = [dict(row) for row in cursor.fetchall()]
    conn.close()
    
    return jsonify({'success': True, 'reminders': reminders, 'count': len(reminders)})

@app.route('/api/reminders/send', methods=['POST'])
def send_reminders():
    """发送到期提醒"""
    today = datetime.now().strftime('%Y-%m-%d')
    
    conn = get_db()
    cursor = conn.cursor()
    
    # 查找今日需要发送的提醒
    cursor.execute('''
        SELECT r.*, t.name as task_name, p.name as project_name
        FROM reminder r
        LEFT JOIN task t ON r.task_id = t.id
        LEFT JOIN project p ON t.project_id = p.id
        WHERE r.reminder_date = ? AND r.status = 'pending'
    ''', (today))
    
    reminders = [dict(row) for row in cursor.fetchall()]
    
    sent_count = 0
    for r in reminders:
        msg = f"📋 项目提醒\n\n任务: {r['task_name']}\n项目: {r['project_name']}\n提醒类型: {r['reminder_type']}\n\n请及时处理！"
        if send_dingtalk_notification(msg):
            cursor.execute('UPDATE reminder SET status = ?, sent_at = ? WHERE id = ?', 
                          ('sent', datetime.now().isoformat(), r['id']))
            sent_count += 1
    
    conn.commit()
    conn.close()
    
    return jsonify({'success': True, 'sent': sent_count, 'total': len(reminders)})

@app.route('/api/tasks/due-check', methods=['GET'])
def check_due_tasks():
    """检查即将到期和已延期的任务（排除已结项/已中止项目）"""
    today = datetime.now().strftime('%Y-%m-%d')
    tomorrow = (datetime.now() + timedelta(days=1)).strftime('%Y-%m-%d')
    next_week = (datetime.now() + timedelta(days=7)).strftime('%Y-%m-%d')
    
    conn = get_db()
    cursor = conn.cursor()
    
    # 已延期任务（排除已结项/已中止项目）
    cursor.execute('''
        SELECT t.*, p.name as project_name
        FROM task t LEFT JOIN project p ON t.project_id = p.id
        WHERE t.due_date < ? AND t.status NOT IN ('completed', 'cancelled') AND p.status NOT IN ('archived', 'cancelled') AND COALESCE(p.confidential, 0) = 0
        ORDER BY t.due_date ASC
    ''', [today])
    overdue_tasks = [dict(row) for row in cursor.fetchall()]
    
    # 今日到期任务（排除已结项/已中止项目）
    cursor.execute('''
        SELECT t.*, p.name as project_name
        FROM task t LEFT JOIN project p ON t.project_id = p.id
        WHERE t.due_date = ? AND t.status NOT IN ('completed', 'cancelled') AND p.status NOT IN ('archived', 'cancelled') AND COALESCE(p.confidential, 0) = 0
    ''', [today])
    today_tasks = [dict(row) for row in cursor.fetchall()]
    
    # 一周内到期任务（排除已结项/已中止项目）
    cursor.execute('''
        SELECT t.*, p.name as project_name
        FROM task t LEFT JOIN project p ON t.project_id = p.id
        WHERE t.due_date BETWEEN ? AND ? AND t.status NOT IN ('completed', 'cancelled') AND p.status NOT IN ('archived', 'cancelled') AND COALESCE(p.confidential, 0) = 0
        ORDER BY t.due_date ASC
    ''', [tomorrow, next_week])
    upcoming_tasks = [dict(row) for row in cursor.fetchall()]
    
    conn.close()
    
    return jsonify({
        'success': True,
        'overdue': overdue_tasks,
        'today': today_tasks,
        'upcoming': upcoming_tasks,
        'stats': {
            'overdue_count': len(overdue_tasks),
            'today_count': len(today_tasks),
            'upcoming_count': len(upcoming_tasks)
        }
    })

@app.route('/api/notify/due-tasks', methods=['POST'])
def notify_due_tasks():
    """发送到期任务通知到钉钉"""
    result = check_due_tasks()
    data = result.get_json()
    
    overdue = data.get('overdue', [])
    today = data.get('today', [])
    
    if not overdue and not today:
        return jsonify({'success': True, 'message': '无需要通知的任务'})
    
    # 构建通知消息
    msg_lines = ["📋 任务到期提醒\n\n"]
    
    if overdue:
        msg_lines.append("⚠️ 已延期任务:\n")
        for t in overdue[:5]:
            msg_lines.append(f"  • {t['name']} ({t['project_name']}) - 截止: {t['due_date']}\n")
        msg_lines.append("\n")
    
    if today:
        msg_lines.append("📅 今日到期:\n")
        for t in today[:5]:
            msg_lines.append(f"  • {t['name']} ({t['project_name']})\n")
    
    msg = ''.join(msg_lines)
    
    if send_dingtalk_notification(msg):
        return jsonify({'success': True, 'sent': True, 'message': msg})
    
    return jsonify({'success': False, 'error': '发送失败'})

@app.route('/api/tasks/delay-stats', methods=['GET'])
@check_auth
def task_delay_stats():
    """任务延期统计 - 按人员统计延期次数"""
    conn = get_db()
    cursor = conn.cursor()
    
    # 按人员统计延期次数
    cursor.execute('''
        SELECT h.operator_id, h.operator_name,
               COUNT(*) as delay_count,
               COUNT(DISTINCT h.task_id) as affected_tasks
        FROM task_due_date_history h
        WHERE h.new_due_date > h.old_due_date
        GROUP BY h.operator_id, h.operator_name
        ORDER BY delay_count DESC
    ''')
    by_person = [dict(row) for row in cursor.fetchall()]
    
    # 按任务统计延期历史
    task_id = request.args.get('task_id', '')
    if task_id:
        cursor.execute('''
            SELECT h.*, t.name as task_name
            FROM task_due_date_history h
            LEFT JOIN task t ON h.task_id = t.id
            WHERE h.task_id = ?
            ORDER BY h.created_at DESC
        ''', [task_id])
        task_history = [dict(row) for row in cursor.fetchall()]
    else:
        task_history = []
    
    # 按月份统计延期次数
    cursor.execute('''
        SELECT strftime('%Y-%m', h.created_at) as month,
               COUNT(*) as delay_count,
               COUNT(DISTINCT h.task_id) as affected_tasks,
               COUNT(DISTINCT h.operator_id) as affected_persons
        FROM task_due_date_history h
        WHERE h.new_due_date > h.old_due_date
        GROUP BY strftime('%Y-%m', h.created_at)
        ORDER BY month DESC
    ''')
    by_month = [dict(row) for row in cursor.fetchall()]
    
    # 总计
    cursor.execute('''
        SELECT COUNT(*) as total_delays,
               COUNT(DISTINCT task_id) as total_affected_tasks
        FROM task_due_date_history
        WHERE new_due_date > old_due_date
    ''')
    summary = dict(cursor.fetchone())
    
    conn.close()
    
    return jsonify({
        'success': True,
        'summary': summary,
        'by_person': by_person,
        'by_month': by_month,
        'task_history': task_history
    })

@app.route('/api/tasks/<int:task_id>/delay-history', methods=['GET'])
@check_auth
def task_delay_history(task_id):
    """获取单个任务的延期历史"""
    conn = get_db()
    cursor = conn.cursor()
    
    cursor.execute('''
        SELECT h.*, t.name as task_name
        FROM task_due_date_history h
        LEFT JOIN task t ON h.task_id = t.id
        WHERE h.task_id = ?
        ORDER BY h.created_at DESC
    ''', [task_id])
    history = [dict(row) for row in cursor.fetchall()]
    
    # 延期次数
    delay_count = sum(1 for h in history if h.get('new_due_date') and h.get('old_due_date') and h['new_due_date'] > h['old_due_date'])
    
    conn.close()
    
    return jsonify({
        'success': True,
        'task_id': task_id,
        'delay_count': delay_count,
        'history': history
    })

@app.route('/api/tasks/<int:task_id>/assignee-history', methods=['GET'])
@check_auth
def task_assignee_history(task_id):
    """获取单个任务的负责人变更历史"""
    conn = get_db()
    cursor = conn.cursor()
    
    cursor.execute('''
        SELECT h.*, t.name as task_name
        FROM task_assignee_history h
        LEFT JOIN task t ON h.task_id = t.id
        WHERE h.task_id = ?
        ORDER BY h.created_at DESC
    ''', [task_id])
    history = [dict(row) for row in cursor.fetchall()]
    
    conn.close()
    
    return jsonify({
        'success': True,
        'task_id': task_id,
        'change_count': len(history),
        'history': history
    })

# ========== 前端页面 ==========

@app.route('/', methods=['GET'])
def index():
    """返回前端页面"""
    return send_file(os.path.join(FRONTEND_DIR, 'index.html'))


# ============================================================

@app.route('/api/performance', methods=['GET', 'POST'])
@check_auth
def handle_performance():
    """绩效列表查询(GET) / 新增绩效(POST)"""
    if request.method == 'GET':
        period_type = request.args.get('period_type', 'monthly')
        year = request.args.get('year', type=int)
        period = request.args.get('period', type=int)
        line = request.args.get('line')
        
        conn = get_db()
        cursor = conn.cursor()
        
        query = '''SELECT p.*, per.name as person_name, per.line, per.position
                   FROM performance p
                   LEFT JOIN person per ON p.person_id = per.id
                   WHERE 1=1'''
        params = []
        
        if period_type:
            query += ' AND p.period_type = ?'
            params.append(period_type)
        if year:
            query += ' AND p.year = ?'
            params.append(year)
        if period is not None:
            query += ' AND p.period = ?'
            params.append(period)
        if line:
            query += ' AND per.line = ?'
            params.append(line)
        
        query += ' ORDER BY per.line, per.name'
        cursor.execute(query, params)
        
        records = [dict(row) for row in cursor.fetchall()]
        conn.close()
        
        return jsonify({'success': True, 'performance': records})
    
    else:  # POST
        data = request.get_json(silent=True) or request.json or {}
        conn = get_db()
        cursor = conn.cursor()
        try:
            cursor.execute('''INSERT OR REPLACE INTO performance 
                (person_id, period_type, year, period, score, grade, comment, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, datetime('now'))''',
                (data['person_id'], data['period_type'], data['year'], data['period'],
                 data.get('score'), data.get('grade'), data.get('comment', '')))
            conn.commit()
            record_id = cursor.lastrowid
            conn.close()
            return jsonify({'success': True, 'id': record_id})
        except Exception as e:
            conn.close()
            return jsonify({'success': False, 'error': str(e)}), 400

@app.route('/api/performance/<int:record_id>', methods=['PUT'])
@check_auth
def update_performance(record_id):
    """更新绩效记录"""
    data = request.get_json(silent=True) or request.json or {}
    
    conn = get_db()
    cursor = conn.cursor()
    
    try:
        cursor.execute('''UPDATE performance SET 
            score = ?, grade = ?, comment = ?, updated_at = datetime('now')
            WHERE id = ?''',
            (data.get('score'), data.get('grade'), data.get('comment', ''), record_id))
        conn.commit()
        conn.close()
        return jsonify({'success': True, 'updated': cursor.rowcount})
    except Exception as e:
        conn.close()
        return jsonify({'success': False, 'error': str(e)}), 400

@app.route('/api/performance/<int:record_id>', methods=['DELETE'])
@check_auth
def delete_performance(record_id):
    """删除绩效记录"""
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute('DELETE FROM performance WHERE id = ?', (record_id,))
    conn.commit()
    conn.close()
    return jsonify({'success': True, 'deleted': cursor.rowcount})

@app.route('/api/performance/summary', methods=['GET'])
@check_auth
def get_performance_summary():
    """绩效汇总统计"""
    period_type = request.args.get('period_type', 'monthly')
    year = request.args.get('year', type=int)
    period = request.args.get('period', type=int)
    
    conn = get_db()
    cursor = conn.cursor()
    
    params = [period_type]
    where = 'p.period_type = ?'
    if year:
        where += ' AND p.year = ?'
        params.append(year)
    if period is not None:
        where += ' AND p.period = ?'
        params.append(period)
    
    # 等级分布
    cursor.execute(f'''SELECT p.grade, COUNT(*) as count
                       FROM performance p
                       WHERE {where} AND p.grade IS NOT NULL AND p.grade != ''
                       GROUP BY p.grade ORDER BY p.grade''', params)
    grade_dist = [dict(row) for row in cursor.fetchall()]
    
    # 条线平均分
    cursor.execute(f'''SELECT per.line, AVG(p.score) as avg_score, COUNT(*) as count
                       FROM performance p
                       LEFT JOIN person per ON p.person_id = per.id
                       WHERE {where} AND p.score IS NOT NULL
                       GROUP BY per.line''', params)
    line_stats = [dict(row) for row in cursor.fetchall()]
    
    # 总体统计
    cursor.execute(f'''SELECT COUNT(*) as total, AVG(score) as avg_score,
                          MIN(score) as min_score, MAX(score) as max_score
                       FROM performance p WHERE {where} AND p.score IS NOT NULL''', params)
    overall = dict(cursor.fetchone())
    
    conn.close()
    
    return jsonify({
        'success': True,
        'grade_distribution': grade_dist,
        'line_stats': line_stats,
        'overall': overall
    })

@app.route('/api/performance/import', methods=['POST'])
@check_auth
def import_performance():
    """批量导入绩效（Excel）"""
    if 'file' not in request.files:
        return jsonify({'success': False, 'error': '请上传文件'}), 400
    
    file = request.files['file']
    if not file.filename.endswith(('.xlsx', '.xls')):
        return jsonify({'success': False, 'error': '仅支持xlsx格式'}), 400
    
    import openpyxl
    from io import BytesIO
    
    try:
        wb = openpyxl.load_workbook(BytesIO(file.read()))
        ws = wb.active
        
        conn = get_db()
        cursor = conn.cursor()
        
        cursor.execute('SELECT id, name FROM person WHERE status = "active"')
        name_map = {row['name']: row['id'] for row in cursor.fetchall()}
        
        period_map = {'月度': 'monthly', '季度': 'quarterly', '年度': 'annual',
                      'monthly': 'monthly', 'quarterly': 'quarterly', 'annual': 'annual'}
        
        imported = 0
        skipped = 0
        errors = []
        
        for i, row in enumerate(ws.iter_rows(min_row=2, values_only=True), start=2):
            if not row or not row[0]:
                continue
            
            name = str(row[0]).strip()
            period_type_str = str(row[1]).strip() if len(row) > 1 else 'monthly'
            year_val = int(row[2]) if len(row) > 2 and row[2] else None
            period_val = int(row[3]) if len(row) > 3 and row[3] else 0
            score_val = float(row[4]) if len(row) > 4 and row[4] is not None else None
            grade_val = str(row[5]).strip() if len(row) > 5 and row[5] else None
            comment_val = str(row[6]).strip() if len(row) > 6 and row[6] else ''
            
            if name not in name_map:
                errors.append(f'第{i}行: 姓名"{name}"未匹配')
                skipped += 1
                continue
            
            pt = period_map.get(period_type_str, 'monthly')
            if not year_val:
                errors.append(f'第{i}行: 年份为空')
                skipped += 1
                continue
            
            try:
                cursor.execute('''INSERT OR REPLACE INTO performance 
                    (person_id, period_type, year, period, score, grade, comment, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, datetime('now'))''',
                    (name_map[name], pt, year_val, period_val, score_val, grade_val, comment_val))
                imported += 1
            except Exception as e:
                errors.append(f'第{i}行: {str(e)}')
                skipped += 1
        
        conn.commit()
        conn.close()
        
        return jsonify({
            'success': True,
            'imported': imported,
            'skipped': skipped,
            'errors': errors[:20]
        })
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500

@app.route('/api/performance/export', methods=['GET'])
@check_auth
def export_performance():
    """导出绩效数据（Excel）"""
    import openpyxl
    from io import BytesIO
    
    period_type = request.args.get('period_type', 'monthly')
    year = request.args.get('year', type=int)
    period = request.args.get('period', type=int)
    
    conn = get_db()
    cursor = conn.cursor()
    
    query = '''SELECT p.*, per.name as person_name, per.line, per.position
               FROM performance p
               LEFT JOIN person per ON p.person_id = per.id
               WHERE p.period_type = ?'''
    params = [period_type]
    if year:
        query += ' AND p.year = ?'
        params.append(year)
    if period is not None:
        query += ' AND p.period = ?'
        params.append(period)
    query += ' ORDER BY per.line, per.name'
    
    cursor.execute(query, params)
    records = cursor.fetchall()
    conn.close()
    
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = '绩效数据'
    
    headers = ['姓名', '条线', '岗位', '周期', '年份', '期次', '分数', '等级', '评语']
    ws.append(headers)
    
    period_names = {'monthly': '月度', 'quarterly': '季度', 'annual': '年度'}
    for r in records:
        ws.append([
            r['person_name'], r['line'], r['position'],
            period_names.get(r['period_type'], r['period_type']),
            r['year'], r['period'], r['score'], r['grade'], r['comment']
        ])
    
    output = BytesIO()
    wb.save(output)
    output.seek(0)
    
    return send_file(output, mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
                     as_attachment=True, download_name=f'performance_{period_type}_{year or "all"}.xlsx')

# ============================================================
# 考勤管理 API
# ============================================================

@app.route('/api/attendance', methods=['GET', 'POST'])
@check_auth
def handle_attendance():
    """考勤列表查询(GET) / 新增考勤(POST)"""
    if request.method == 'GET':
        year = request.args.get('year', type=int)
        month = request.args.get('month', type=int)
        line = request.args.get('line')
        
        conn = get_db()
        cursor = conn.cursor()
        
        query = '''SELECT a.*, per.name as person_name, per.line, per.position
                   FROM attendance a
                   LEFT JOIN person per ON a.person_id = per.id
                   WHERE 1=1'''
        params = []
        
        if year:
            query += ' AND a.year = ?'
            params.append(year)
        if month:
            query += ' AND a.month = ?'
            params.append(month)
        if line:
            query += ' AND per.line = ?'
            params.append(line)
        
        query += ' ORDER BY per.line, per.name'
        cursor.execute(query, params)
        
        records = [dict(row) for row in cursor.fetchall()]
        conn.close()
        
        return jsonify({'success': True, 'attendance': records})
    
    else:  # POST
        data = request.get_json(silent=True) or request.json
        conn = get_db()
        cursor = conn.cursor()
        try:
            cursor.execute('''INSERT OR REPLACE INTO attendance 
                (person_id, year, month, overtime_hours, leave_days, leave_detail, comment, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, datetime('now'))''',
                (data['person_id'], data['year'], data['month'],
                 data.get('overtime_hours', 0), data.get('leave_days', 0),
                 data.get('leave_detail', ''), data.get('comment', '')))
            conn.commit()
            record_id = cursor.lastrowid
            conn.close()
            return jsonify({'success': True, 'id': record_id})
        except Exception as e:
            conn.close()
            return jsonify({'success': False, 'error': str(e)}), 400

# ============================================================
# 任务参与人 API
# ============================================================

@app.route('/api/tasks/<int:task_id>/participants', methods=['GET'])
@check_auth
def get_task_participants(task_id):
    """获取任务的参与人列表"""
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute('''
        SELECT tp.id, tp.task_id, tp.person_id, tp.role, tp.added_at,
               p.name, p.line, p.position,
               adder.name as added_by_name
        FROM task_participant tp
        LEFT JOIN person p ON tp.person_id = p.id
        LEFT JOIN person adder ON tp.added_by = adder.id
        WHERE tp.task_id = ?
        ORDER BY tp.added_at
    ''', (task_id,))
    participants = [dict(r) for r in cursor.fetchall()]
    conn.close()
    return jsonify({'success': True, 'participants': participants})


@app.route('/api/tasks/<int:task_id>/participants', methods=['POST'])
@check_auth
def add_task_participants(task_id):
    """添加参与人（支持批量）"""
    data = request.get_json(silent=True) or request.json or {}
    participants = data.get('participants', [])
    operator_id = data.get('operator_id')

    if not participants:
        return jsonify({'success': False, 'error': '请提供参与人列表'}), 400

    conn = get_db()
    cursor = conn.cursor()
    try:
        added = []
        for p in participants:
            person_id = p.get('person_id')
            role = p.get('role', 'participant')
            if not person_id:
                continue
            cursor.execute('''
                INSERT OR IGNORE INTO task_participant
                (task_id, person_id, role, added_by) VALUES (?, ?, ?, ?)
            ''', (task_id, person_id, role, operator_id))
            if cursor.rowcount > 0:
                added.append(person_id)
        conn.commit()
        conn.close()
        return jsonify({'success': True, 'added_count': len(added), 'added': added})
    except Exception as e:
        conn.close()
        return jsonify({'success': False, 'error': str(e)}), 400


@app.route('/api/tasks/<int:task_id>/participants/<int:person_id>', methods=['DELETE'])
@check_auth
def remove_task_participant(task_id, person_id):
    """移除单个参与人"""
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute('DELETE FROM task_participant WHERE task_id = ? AND person_id = ?', (task_id, person_id))
    deleted = cursor.rowcount
    conn.commit()
    conn.close()
    return jsonify({'success': True, 'deleted': deleted})


@app.route('/api/tasks/<int:task_id>/participants/<int:person_id>', methods=['PUT'])
@check_auth
def update_task_participant(task_id, person_id):
    """更新参与人角色"""
    data = request.get_json(silent=True) or request.json or {}
    new_role = data.get('role')
    if new_role not in ['participant', 'reviewer', 'support']:
        return jsonify({'success': False, 'error': '无效角色'}), 400
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute('UPDATE task_participant SET role = ? WHERE task_id = ? AND person_id = ?',
                   (new_role, task_id, person_id))
    updated = cursor.rowcount
    conn.commit()
    conn.close()
    return jsonify({'success': True, 'updated': updated})


# 批量回填工具API（Phase 5）
@app.route('/api/tasks/backfill-participants', methods=['POST'])
@check_auth
def backfill_participants():
    """批量回填参与人"""
    data = request.get_json(silent=True) or request.json or {}
    task_ids = data.get('task_ids', [])
    person_ids = data.get('person_ids', [])
    role = data.get('role', 'participant')
    operator_id = data.get('operator_id')

    if not task_ids or not person_ids:
        return jsonify({'success': False, 'error': 'task_ids和people_ids不能为空'}), 400

    conn = get_db()
    cursor = conn.cursor()
    added = 0
    for task_id in task_ids:
        for person_id in person_ids:
            cursor.execute('''
                INSERT OR IGNORE INTO task_participant
                (task_id, person_id, role, added_by) VALUES (?, ?, ?, ?)
            ''', (task_id, person_id, role, operator_id))
            added += cursor.rowcount
    conn.commit()
    conn.close()
    return jsonify({'success': True, 'added_count': added})


@app.route('/api/persons/<int:person_id>/suggested-tasks', methods=['GET'])
@check_auth
def suggest_tasks_for_person(person_id):
    """智能推荐参与人"""
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute('''
        SELECT DISTINCT t.id, t.name, t.status, t.due_date,
               p.name as project_name, per.name as assignee_name
        FROM task t
        LEFT JOIN project p ON t.project_id = p.id
        LEFT JOIN project_viewer pv ON pv.project_id = p.id
        LEFT JOIN person per ON t.assignee_id = per.id
        WHERE (pv.person_id = ? OR t.id IN (
                SELECT task_id FROM task_participant WHERE person_id = ?
            ))
            AND t.status NOT IN ('completed', 'cancelled')
        ORDER BY t.due_date
        LIMIT 50
    ''', (person_id, person_id))
    tasks = [dict(r) for r in cursor.fetchall()]
    conn.close()
    return jsonify({'success': True, 'tasks': tasks})


@app.route('/api/attendance/<int:record_id>', methods=['PUT'])
@check_auth
def update_attendance(record_id):
    """更新考勤记录"""
    data = request.get_json(silent=True) or request.json
    
    conn = get_db()
    cursor = conn.cursor()
    
    try:
        cursor.execute('''UPDATE attendance SET 
            overtime_hours = ?, leave_days = ?, leave_detail = ?, comment = ?, updated_at = datetime('now')
            WHERE id = ?''',
            (data.get('overtime_hours', 0), data.get('leave_days', 0),
             data.get('leave_detail', ''), data.get('comment', ''), record_id))
        conn.commit()
        conn.close()
        return jsonify({'success': True, 'updated': cursor.rowcount})
    except Exception as e:
        conn.close()
        return jsonify({'success': False, 'error': str(e)}), 400

@app.route('/api/attendance/<int:record_id>', methods=['DELETE'])
@check_auth
def delete_attendance(record_id):
    """删除考勤记录"""
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute('DELETE FROM attendance WHERE id = ?', (record_id,))
    conn.commit()
    conn.close()
    return jsonify({'success': True, 'deleted': cursor.rowcount})

@app.route('/api/attendance/import', methods=['POST'])
@check_auth
def import_attendance():
    """批量导入考勤（Excel）"""
    if 'file' not in request.files:
        return jsonify({'success': False, 'error': '请上传文件'}), 400
    
    file = request.files['file']
    if not file.filename.endswith(('.xlsx', '.xls')):
        return jsonify({'success': False, 'error': '仅支持xlsx格式'}), 400
    
    import openpyxl
    from io import BytesIO
    
    try:
        wb = openpyxl.load_workbook(BytesIO(file.read()))
        ws = wb.active
        
        conn = get_db()
        cursor = conn.cursor()
        
        cursor.execute('SELECT id, name FROM person WHERE status = "active"')
        name_map = {row['name']: row['id'] for row in cursor.fetchall()}
        
        imported = 0
        skipped = 0
        errors = []
        
        for i, row in enumerate(ws.iter_rows(min_row=2, values_only=True), start=2):
            if not row or not row[0]:
                continue
            
            name = str(row[0]).strip()
            year_val = int(row[1]) if len(row) > 1 and row[1] else None
            month_val = int(row[2]) if len(row) > 2 and row[2] else None
            ot = float(row[3]) if len(row) > 3 and row[3] is not None else 0
            ld = float(row[4]) if len(row) > 4 and row[4] is not None else 0
            detail = str(row[5]).strip() if len(row) > 5 and row[5] else ''
            cmt = str(row[6]).strip() if len(row) > 6 and row[6] else ''
            
            if name not in name_map:
                errors.append(f'第{i}行: 姓名"{name}"未匹配')
                skipped += 1
                continue
            
            if not year_val or not month_val:
                errors.append(f'第{i}行: 年份或月份为空')
                skipped += 1
                continue
            
            try:
                cursor.execute('''INSERT OR REPLACE INTO attendance 
                    (person_id, year, month, overtime_hours, leave_days, leave_detail, comment, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, datetime('now'))''',
                    (name_map[name], year_val, month_val, ot, ld, detail, cmt))
                imported += 1
            except Exception as e:
                errors.append(f'第{i}行: {str(e)}')
                skipped += 1
        
        conn.commit()
        conn.close()
        
        return jsonify({
            'success': True,
            'imported': imported,
            'skipped': skipped,
            'errors': errors[:20]
        })
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500

@app.route('/api/attendance/export', methods=['GET'])
@check_auth
def export_attendance():
    """导出考勤数据（Excel）"""
    import openpyxl
    from io import BytesIO
    
    year = request.args.get('year', type=int)
    month = request.args.get('month', type=int)
    
    conn = get_db()
    cursor = conn.cursor()
    
    query = '''SELECT a.*, per.name as person_name, per.line, per.position
               FROM attendance a
               LEFT JOIN person per ON a.person_id = per.id WHERE 1=1'''
    params = []
    if year:
        query += ' AND a.year = ?'
        params.append(year)
    if month:
        query += ' AND a.month = ?'
        params.append(month)
    query += ' ORDER BY per.line, per.name'
    
    cursor.execute(query, params)
    records = cursor.fetchall()
    conn.close()
    
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = '考勤数据'
    
    headers = ['姓名', '条线', '岗位', '年份', '月份', '加班(小时)', '请假(天)', '请假明细', '备注']
    ws.append(headers)
    
    for r in records:
        ws.append([
            r['person_name'], r['line'], r['position'],
            r['year'], r['month'], r['overtime_hours'], r['leave_days'],
            r['leave_detail'], r['comment']
        ])
    
    output = BytesIO()
    wb.save(output)
    output.seek(0)
    
    return send_file(output, mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
                     as_attachment=True, download_name=f'attendance_{year or "all"}_{month or "all"}.xlsx')


@app.route('/<path:path>', methods=['GET'])
def static_files(path):
    """返回静态文件"""
    if path.startswith('api/'):
        # API路由不处理
        return jsonify({'error': 'Not found'}), 404
    return send_file(os.path.join(FRONTEND_DIR, path))

@app.route('/api/version', methods=['GET'])
def get_version():
    """获取系统版本"""
    return jsonify({'success': True, 'version': APP_VERSION})

# ========== 人员管理 API ==========

@app.route('/api/persons', methods=['GET'])
@check_auth
def get_persons():
    """获取人员列表（管理员看全部，普通用户看参与项目相关人员）
    参数：
    - status: 按状态筛选
    - active_only: 只返回在职人员（用于新增任务/项目时选择人员）
    """
    status = request.args.get('status', '')
    active_only = request.args.get('active_only', 'false').lower() == 'true'
    
    current_user = getattr(request, 'current_user', {}) or {}
    is_admin = current_user.get('role') == 'admin'
    
    conn = get_db()
    cursor = conn.cursor()
    
    # active_only参数优先，强制只显示在职人员
    if active_only:
        status = 'active'
    
    if is_admin:
        # 管理员看全部
        if status:
            cursor.execute('SELECT * FROM person WHERE status = ? ORDER BY name', (status,))
        else:
            cursor.execute('SELECT * FROM person ORDER BY name')
    else:
        # 普通用户：看参与项目相关人员（owner、assignee、viewer）+管理员
        person_id = current_user.get('person_id')
        my_project_ids = get_user_project_ids(person_id, False)
        
        if not my_project_ids:
            # 没有参与任何项目，只看管理员和自己
            if status:
                cursor.execute('''
                    SELECT DISTINCT p.* FROM person p
                    LEFT JOIN pm_user u ON u.person_id = p.id
                    WHERE (u.role = 'admin' OR p.id = ?) AND p.status = ?
                    ORDER BY p.name
                ''', (person_id, status))
            else:
                cursor.execute('''
                    SELECT DISTINCT p.* FROM person p
                    LEFT JOIN pm_user u ON u.person_id = p.id
                    WHERE u.role = 'admin' OR p.id = ?
                    ORDER BY p.name
                ''', (person_id,))
        else:
            placeholders = ','.join(['?'] * len(my_project_ids))
            if status:
                # 看参与项目的owner、assignee、viewer + 管理员 + 状态筛选
                cursor.execute(f'''
                    SELECT DISTINCT p.* FROM person p
                    LEFT JOIN pm_user u ON u.person_id = p.id
                    LEFT JOIN task t ON t.project_id IN ({placeholders}) AND t.assignee_id = p.id
                    LEFT JOIN project_viewer pv ON pv.project_id IN ({placeholders}) AND pv.person_id = p.id
                    LEFT JOIN project proj ON proj.id IN ({placeholders}) AND proj.owner_id = p.id
                    WHERE (u.role = 'admin' OR p.id = ? OR t.id IS NOT NULL OR pv.id IS NOT NULL OR proj.id IS NOT NULL) AND p.status = ?
                    ORDER BY p.name
                ''', my_project_ids + my_project_ids + my_project_ids + [person_id, status])
            else:
                cursor.execute(f'''
                    SELECT DISTINCT p.* FROM person p
                    LEFT JOIN pm_user u ON u.person_id = p.id
                    LEFT JOIN task t ON t.project_id IN ({placeholders}) AND t.assignee_id = p.id
                    LEFT JOIN project_viewer pv ON pv.project_id IN ({placeholders}) AND pv.person_id = p.id
                    LEFT JOIN project proj ON proj.id IN ({placeholders}) AND proj.owner_id = p.id
                    WHERE u.role = 'admin' OR p.id = ? OR t.id IS NOT NULL OR pv.id IS NOT NULL OR proj.id IS NOT NULL
                    ORDER BY p.name
                ''', my_project_ids + my_project_ids + my_project_ids + [person_id])
    
    persons = [dict(row) for row in cursor.fetchall()]
    conn.close()
    
    return jsonify({'success': True, 'persons': persons})

@app.route('/api/persons', methods=['POST'])
@check_auth
def create_person():
    """创建人员（仅管理员）"""
    user = request.current_user
    if user.get('role') != 'admin':
        return jsonify({'success': False, 'error': '只有管理员可以创建人员'}), 403
    data = request.get_json(silent=True) or request.json or {}
    conn = get_db()
    cursor = conn.cursor()
    
    cursor.execute('''
        INSERT INTO person (employee_id, name, role, email, phone, department, job_sequence, line, sub_line, position, status, hire_date, major, school, education, birthday)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    ''', (data.get('employee_id'), data.get('name'), data.get('role', 'member'), 
          data.get('email'), data.get('phone'), 
          data.get('department', 'XX公司'),
          data.get('job_sequence'), data.get('line'), data.get('sub_line'), 
          data.get('position'), data.get('status', 'active'), data.get('hire_date'),
          data.get('major'), data.get('school'), data.get('education'), data.get('birthday')))
    
    person_id = cursor.lastrowid
    # ★ 新建人员即建号（同事务）：只给这一个人建，其余人员账号不动
    username, account_created = create_user_for_person(cursor, person_id, data.get('name') or '')
    conn.commit()
    conn.close()
    
    return jsonify({'success': True, 'id': person_id,
                    'username': username, 'account_created': account_created,
                    'default_password': os.environ.get('PM_DEFAULT_PASSWORD', 'changeme') if account_created else None})

@app.route('/api/persons/<int:person_id>', methods=['GET'])
def get_person(person_id):
    """获取人员详情"""
    conn = get_db()
    cursor = conn.cursor()
    
    cursor.execute('SELECT * FROM person WHERE id = ?', (person_id,))
    row = cursor.fetchone()
    
    if row:
        # 获取该人员负责的项目数和任务数
        cursor.execute('SELECT COUNT(*) FROM project WHERE owner_id = ?', (person_id,))
        project_count = cursor.fetchone()[0]
        cursor.execute('SELECT COUNT(*) FROM task WHERE assignee_id = ?', (person_id,))
        task_count = cursor.fetchone()[0]
        
        person = dict(row)
        person['project_count'] = project_count
        person['task_count'] = task_count
        conn.close()
        return jsonify({'success': True, 'person': person})
    
    conn.close()
    return jsonify({'success': False, 'error': 'Person not found'}), 404


@app.route('/api/persons/<int:person_id>/participating-tasks', methods=['GET'])
@check_auth
def get_person_participating_tasks(person_id):
    """获取某人的参与任务列表（含任务详情+角色）"""
    conn = get_db()
    cursor = conn.cursor()
    # 确认人员存在
    cursor.execute('SELECT id, name FROM person WHERE id = ?', (person_id,))
    person = cursor.fetchone()
    if not person:
        conn.close()
        return jsonify({'success': False, 'error': '人员不存在'}), 404
    
    cursor.execute('''
        SELECT tp.role, tp.added_at,
               t.id as task_id, t.name as task_name, t.status, t.priority, t.due_date, t.progress,
               p.id as project_id, p.name as project_name, p.status as project_status
        FROM task_participant tp
        LEFT JOIN task t ON tp.task_id = t.id
        LEFT JOIN project p ON t.project_id = p.id
        WHERE tp.person_id = ?
        ORDER BY
            CASE WHEN t.status='in_progress' THEN 1 WHEN t.status='pending' THEN 2 WHEN t.status IS NULL THEN 4 ELSE 3 END,
            t.due_date ASC
    ''', (person_id,))
    rows = [dict(r) for r in cursor.fetchall()]
    conn.close()
    return jsonify({'success': True, 'person_name': person['name'], 'tasks': rows, 'count': len(rows)})
@app.route('/api/persons/<int:person_id>', methods=['PUT'])
@check_auth
def update_person(person_id):
    """更新人员（仅管理员）"""
    user = request.current_user
    if user.get('role') != 'admin':
        return jsonify({'success': False, 'error': '只有管理员可以修改人员信息'}), 403
    data = request.get_json(silent=True) or request.json or {}
    conn = get_db()
    cursor = conn.cursor()
    
    cursor.execute('''
        UPDATE person SET 
            employee_id = COALESCE(?, employee_id),
            name = COALESCE(?, name),
            role = COALESCE(?, role),
            email = COALESCE(?, email),
            phone = COALESCE(?, phone),
            department = COALESCE(?, department),
            job_sequence = COALESCE(?, job_sequence),
            line = COALESCE(?, line),
            sub_line = COALESCE(?, sub_line),
            position = COALESCE(?, position),
            status = COALESCE(?, status),
            hire_date = COALESCE(?, hire_date),
            major = COALESCE(?, major),
            school = COALESCE(?, school),
            education = COALESCE(?, education),
            birthday = COALESCE(?, birthday),
            updated_at = ?
        WHERE id = ?
    ''', (data.get('employee_id'), data.get('name'), data.get('role'), 
          data.get('email'), data.get('phone'), data.get('department'),
          data.get('job_sequence'), data.get('line'), data.get('sub_line'),
          data.get('position'), data.get('status'), data.get('hire_date'),
          data.get('major'), data.get('school'), data.get('education'), data.get('birthday'),
          datetime.now().isoformat(), person_id))
    
    conn.commit()
    conn.close()
    
    return jsonify({'success': True})

@app.route('/api/persons/<int:person_id>', methods=['DELETE'])
@check_auth
def delete_person(person_id):
    """删除人员（仅管理员）"""
    user = request.current_user
    if user.get('role') != 'admin':
        return jsonify({'success': False, 'error': '只有管理员可以删除人员'}), 403
    conn = get_db()
    cursor = conn.cursor()
    
    # 检查是否有关联的项目或任务
    cursor.execute('SELECT COUNT(*) FROM project WHERE owner_id = ?', (person_id,))
    project_count = cursor.fetchone()[0]
    cursor.execute('SELECT COUNT(*) FROM task WHERE assignee_id = ?', (person_id,))
    task_count = cursor.fetchone()[0]
    
    if project_count > 0 or task_count > 0:
        conn.close()
        return jsonify({'success': False, 'error': f'该人员负责{project_count}个项目和{task_count}个任务，无法删除'}), 400
    
    cursor.execute('DELETE FROM person WHERE id = ?', (person_id,))
    conn.commit()
    conn.close()
    
    return jsonify({'success': True, 'deleted': True})

@app.route('/api/persons/status-options', methods=['GET'])
def get_person_status_options():
    """获取人员状态选项列表"""
    return jsonify({
        'success': True,
        'options': [
            {'value': 'active', 'label': '在职'},
            {'value': 'resigned', 'label': '离职'},
            {'value': 'retired', 'label': '退休'}
        ]
    })

# ========== 操作日志 ==========

def init_log_table():
    """初始化操作日志表"""
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS operation_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            entity_type TEXT NOT NULL,
            entity_id INTEGER NOT NULL,
            action TEXT NOT NULL,
            old_value TEXT,
            new_value TEXT,
            operator_id INTEGER,
            operator_name TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')
    conn.commit()
    conn.close()

def add_log(entity_type, entity_id, action, old_value=None, new_value=None, operator_id=None, operator_name=None):
    """添加操作日志"""
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute('''
        INSERT INTO operation_log (entity_type, entity_id, action, old_value, new_value, operator_id, operator_name)
        VALUES (?, ?, ?, ?, ?, ?, ?)
    ''', (entity_type, entity_id, action, old_value, new_value, operator_id, operator_name))
    conn.commit()
    conn.close()

@app.route('/api/logs', methods=['GET'])
@check_auth
def get_logs():
    """获取操作日志（需要登录）"""
    entity_type = request.args.get('entity_type', '')
    entity_id = request.args.get('entity_id', '')
    operator_name = request.args.get('operator_name', '')
    action = request.args.get('action', '')
    start_date = request.args.get('start_date', '')
    end_date = request.args.get('end_date', '')
    limit = request.args.get('limit', '100')
    
    conn = get_db()
    cursor = conn.cursor()
    
    query = 'SELECT * FROM operation_log WHERE 1=1'
    params = []
    
    if entity_type:
        query += ' AND entity_type = ?'
        params.append(entity_type)
    if entity_id:
        query += ' AND entity_id = ?'
        params.append(int(entity_id))
    if operator_name:
        query += ' AND operator_name LIKE ?'
        params.append(f'%{operator_name}%')
    if action:
        query += ' AND action = ?'
        params.append(action)
    if start_date:
        query += ' AND created_at >= ?'
        params.append(start_date)
    if end_date:
        query += ' AND created_at <= ?'
        params.append(end_date)
    
    query += ' ORDER BY created_at DESC LIMIT ?'
    params.append(int(limit))
    
    cursor.execute(query, params)
    logs = [dict(row) for row in cursor.fetchall()]
    conn.close()
    
    return jsonify({'success': True, 'logs': logs})

# ========== 评论功能 ==========

def init_comment_table():
    """初始化评论表"""
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS comment (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            entity_type TEXT NOT NULL,
            entity_id INTEGER NOT NULL,
            content TEXT NOT NULL,
            author_id INTEGER,
            author_name TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')
    conn.commit()
    conn.close()

@app.route('/api/comments', methods=['GET'])
def get_comments():
    """获取评论列表"""
    entity_type = request.args.get('entity_type', '')
    entity_id = request.args.get('entity_id', '')
    
    conn = get_db()
    cursor = conn.cursor()
    
    if entity_type and entity_id:
        cursor.execute('''
            SELECT * FROM comment 
            WHERE entity_type = ? AND entity_id = ?
            ORDER BY created_at DESC
        ''', (entity_type, int(entity_id)))
        comments = [dict(row) for row in cursor.fetchall()]
    else:
        comments = []
    
    conn.close()
    return jsonify({'success': True, 'comments': comments})

@app.route('/api/comments', methods=['POST'])
def create_comment():
    """创建评论"""
    data = request.get_json(silent=True) or request.json or {}
    entity_type = data.get('entity_type')
    entity_id = data.get('entity_id')
    content = data.get('content')
    author_id = data.get('author_id')
    author_name = data.get('author_name', '匿名')
    
    if not entity_type or not entity_id or not content:
        return jsonify({'success': False, 'error': '缺少必要参数'}), 400
    
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute('''
        INSERT INTO comment (entity_type, entity_id, content, author_id, author_name)
        VALUES (?, ?, ?, ?, ?)
    ''', (entity_type, entity_id, content, author_id, author_name))
    comment_id = cursor.lastrowid
    conn.commit()
    conn.close()
    
    # 添加日志
    add_log(entity_type, entity_id, 'comment_added', None, content, author_id, author_name)
    
    # 通知：评论任务时通知任务负责人
    if entity_type == 'task' and entity_id:
        try:
            conn2 = get_db()
            cursor2 = conn2.cursor()
            cursor2.execute('SELECT assignee_id, name FROM task WHERE id = ?', (entity_id,))
            task_row = cursor2.fetchone()
            conn2.close()
            if task_row and task_row['assignee_id'] and task_row['assignee_id'] != author_id:
                create_notification(
                    task_row['assignee_id'], 'comment',
                    f'新评论: {task_row["name"]}',
                    f'{author_name} 在任务「{task_row["name"]}」中发表了评论',
                    'task', entity_id
                )
        except Exception:
            pass
    
    return jsonify({'success': True, 'comment': {'id': comment_id, 'content': content}})

@app.route('/api/comments/<int:comment_id>', methods=['DELETE'])
def delete_comment(comment_id):
    """删除评论"""
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute('DELETE FROM comment WHERE id = ?', (comment_id,))
    conn.commit()
    conn.close()
    
    return jsonify({'success': True, 'deleted': True})

# ========== 模板功能 ==========

def init_template_table():
    """初始化模板表"""
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS template (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            type TEXT NOT NULL,
            description TEXT,
            content TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')
    conn.commit()
    conn.close()

@app.route('/api/templates', methods=['GET'])
def get_templates():
    """获取模板列表"""
    template_type = request.args.get('type', '')
    
    conn = get_db()
    cursor = conn.cursor()
    
    if template_type:
        cursor.execute('SELECT * FROM template WHERE type = ? ORDER BY name', (template_type,))
    else:
        cursor.execute('SELECT * FROM template ORDER BY type, name')
    
    templates = [dict(row) for row in cursor.fetchall()]
    conn.close()
    
    return jsonify({'success': True, 'templates': templates})

@app.route('/api/templates', methods=['POST'])
def create_template():
    """创建模板"""
    data = request.get_json(silent=True) or request.json or {}
    name = data.get('name')
    template_type = data.get('type', 'project')
    description = data.get('description', '')
    content = data.get('content', '{}')
    
    if not name:
        return jsonify({'success': False, 'error': '模板名称不能为空'}), 400
    
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute('''
        INSERT INTO template (name, type, description, content)
        VALUES (?, ?, ?, ?)
    ''', (name, template_type, description, content))
    template_id = cursor.lastrowid
    conn.commit()
    conn.close()
    
    return jsonify({'success': True, 'template': {'id': template_id, 'name': name}})

@app.route('/api/templates/<int:template_id>', methods=['GET'])
def get_template(template_id):
    """获取单个模板"""
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute('SELECT * FROM template WHERE id = ?', (template_id,))
    row = cursor.fetchone()
    conn.close()
    
    if row:
        return jsonify({'success': True, 'template': dict(row)})
    return jsonify({'success': False, 'error': '模板不存在'}), 404

@app.route('/api/templates/<int:template_id>', methods=['PUT'])
def update_template(template_id):
    """更新模板"""
    data = request.get_json(silent=True) or request.json or {}
    conn = get_db()
    cursor = conn.cursor()
    
    updates = []
    values = []
    for field in ['name', 'type', 'description', 'content']:
        if field in data:
            updates.append(f'{field} = ?')
            values.append(data[field])
    
    if updates:
        values.append(template_id)
        cursor.execute(f'UPDATE template SET {", ".join(updates)}, updated_at = CURRENT_TIMESTAMP WHERE id = ?', values)
        conn.commit()
    
    conn.close()
    return jsonify({'success': True})

@app.route('/api/templates/<int:template_id>', methods=['DELETE'])
def delete_template(template_id):
    """删除模板"""
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute('DELETE FROM template WHERE id = ?', (template_id,))
    conn.commit()
    conn.close()
    
    return jsonify({'success': True, 'deleted': True})

@app.route('/api/templates/apply', methods=['POST'])
def apply_template():
    """应用模板创建项目或任务"""
    data = request.get_json(silent=True) or request.json or {}
    template_id = data.get('template_id')
    name = data.get('name')
    
    if not template_id or not name:
        return jsonify({'success': False, 'error': '缺少必要参数'}), 400
    
    conn = get_db()
    cursor = conn.cursor()
    
    # 获取模板内容
    cursor.execute('SELECT * FROM template WHERE id = ?', (template_id,))
    template = cursor.fetchone()
    
    if not template:
        conn.close()
        return jsonify({'success': False, 'error': '模板不存在'}), 404
    
    import json
    content = json.loads(template['content'])
    
    # 根据模板类型创建
    if template['type'] == 'project':
        # 创建项目
        cursor.execute('''
            INSERT INTO project (name, description, status, priority, owner_id, start_date, target_end_date)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        ''', (
            name,
            content.get('description', ''),
            'pending',
            content.get('priority', 'medium'),
            content.get('owner_id'),
            datetime.now().strftime('%Y-%m-%d'),
            content.get('target_end_date')
        ))
        project_id = cursor.lastrowid
        
        # 创建预设阶段
        for phase in content.get('phases', []):
            cursor.execute('''
                INSERT INTO phase (project_id, name, start_date, end_date, order_num, status)
                VALUES (?, ?, ?, ?, ?, ?)
            ''', (project_id, phase.get('name'), phase.get('start_date'), phase.get('end_date'), phase.get('order_num', 1), 'pending'))
        
        # 创建预设任务
        for task in content.get('tasks', []):
            cursor.execute('''
                INSERT INTO task (project_id, name, description, status, priority, due_date, start_date)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            ''', (project_id, task.get('name'), task.get('description', ''), 'pending', task.get('priority', 'medium'), task.get('due_date'), task.get('start_date')))
        
        conn.commit()
        conn.close()
        
        return jsonify({'success': True, 'project_id': project_id})
    
    elif template['type'] == 'task':
        # 创建任务
        project_id = data.get('project_id')
        cursor.execute('''
            INSERT INTO task (project_id, name, description, status, priority, due_date, start_date)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        ''', (
            project_id,
            name,
            content.get('description', ''),
            'pending',
            content.get('priority', 'medium'),
            content.get('due_date'),
            content.get('start_date')
        ))
        task_id = cursor.lastrowid
        conn.commit()
        conn.close()
        
        return jsonify({'success': True, 'task_id': task_id})
    
    conn.close()
    return jsonify({'success': False, 'error': '未知模板类型'}), 400

# ========== 日报/周报/月报生成 ==========

@app.route('/api/report/daily', methods=['GET'])
def get_daily_report():
    """生成日报"""
    from datetime import datetime, timedelta
    
    today = datetime.now()
    today_str = today.strftime('%Y-%m-%d')
    
    conn = get_db()
    cursor = conn.cursor()
    
    # 总任务统计（排除已中止）
    cursor.execute('SELECT COUNT(*) FROM task WHERE status != "cancelled"')
    total_tasks = cursor.fetchone()[0]
    
    cursor.execute('SELECT COUNT(*) FROM task WHERE status = "completed"')
    completed_tasks = cursor.fetchone()[0]
    
    cursor.execute('SELECT COUNT(*) FROM task WHERE status = "in_progress"')
    in_progress_tasks = cursor.fetchone()[0]
    
    # 延期任务（已过截止日期且未完成，排除已中止/归档项目）
    cursor.execute('''
        SELECT COUNT(*) FROM task t
        LEFT JOIN project p ON t.project_id = p.id
        WHERE t.due_date < ? AND t.status = 'in_progress' AND p.status NOT IN ('archived', 'cancelled') AND COALESCE(p.confidential, 0) = 0
    ''', (today_str,))
    overdue_count = cursor.fetchone()[0]
    
    # 3天内到期任务（排除已中止/归档项目）
    three_days_later = (today + timedelta(days=3)).strftime('%Y-%m-%d')
    cursor.execute('''
        SELECT COUNT(*) FROM task t
        LEFT JOIN project p ON t.project_id = p.id
        WHERE t.due_date >= ? AND t.due_date <= ? AND t.status = 'in_progress' AND p.status NOT IN ('archived', 'cancelled') AND COALESCE(p.confidential, 0) = 0
    ''', (today_str, three_days_later))
    due_3days_count = cursor.fetchone()[0]
    
    # 一周内到期任务（排除已中止/归档项目）
    week_later = (today + timedelta(days=7)).strftime('%Y-%m-%d')
    cursor.execute('''
        SELECT COUNT(*) FROM task t
        LEFT JOIN project p ON t.project_id = p.id
        WHERE t.due_date > ? AND t.due_date <= ? AND t.status = 'in_progress' AND p.status NOT IN ('archived', 'cancelled') AND COALESCE(p.confidential, 0) = 0
    ''', (three_days_later, week_later))
    due_week_count = cursor.fetchone()[0]
    
    # 延期任务列表（排除已中止/归档项目）
    cursor.execute('''
        SELECT t.id, t.name, t.due_date, t.progress, t.status,
               p.name as project_name, per.name as assignee_name
        FROM task t
        LEFT JOIN project p ON t.project_id = p.id
        LEFT JOIN person per ON t.assignee_id = per.id
        WHERE t.due_date < ? AND t.status = 'in_progress' AND p.status NOT IN ('archived', 'cancelled') AND COALESCE(p.confidential, 0) = 0
        ORDER BY t.due_date ASC
    ''', (today_str,))
    overdue_tasks = [dict(row) for row in cursor.fetchall()]
    
    # 计算延期天数
    for task in overdue_tasks:
        if task['due_date']:
            due = datetime.strptime(task['due_date'], '%Y-%m-%d')
            task['overdue_days'] = (today - due).days
    
    # 3天内到期任务列表（排除已中止/归档项目）
    cursor.execute('''
        SELECT t.id, t.name, t.due_date, t.progress, t.status,
               p.name as project_name, per.name as assignee_name
        FROM task t
        LEFT JOIN project p ON t.project_id = p.id
        LEFT JOIN person per ON t.assignee_id = per.id
        WHERE t.due_date >= ? AND t.due_date <= ? AND t.status = 'in_progress' AND p.status NOT IN ('archived', 'cancelled') AND COALESCE(p.confidential, 0) = 0
        ORDER BY t.due_date ASC
    ''', (today_str, three_days_later))
    due_3days_tasks = [dict(row) for row in cursor.fetchall()]
    
    # 计算剩余天数
    for task in due_3days_tasks:
        if task['due_date']:
            due = datetime.strptime(task['due_date'], '%Y-%m-%d')
            task['remaining_days'] = (due - today).days
    
    # 一周内到期任务列表（排除已中止/归档项目）
    cursor.execute('''
        SELECT t.id, t.name, t.due_date, t.progress, t.status,
               p.name as project_name, per.name as assignee_name
        FROM task t
        LEFT JOIN project p ON t.project_id = p.id
        LEFT JOIN person per ON t.assignee_id = per.id
        WHERE t.due_date > ? AND t.due_date <= ? AND t.status = 'in_progress' AND p.status NOT IN ('archived', 'cancelled') AND COALESCE(p.confidential, 0) = 0
        ORDER BY t.due_date ASC
    ''', (three_days_later, week_later))
    due_week_tasks = [dict(row) for row in cursor.fetchall()]
    
    for task in due_week_tasks:
        if task['due_date']:
            due = datetime.strptime(task['due_date'], '%Y-%m-%d')
            task['remaining_days'] = (due - today).days
    
    # 项目状态（排除已中止任务）
    cursor.execute('''
        SELECT p.id, p.name, p.progress, p.status,
               (SELECT COUNT(*) FROM task WHERE project_id = p.id AND status != 'cancelled') as total_tasks,
               (SELECT COUNT(*) FROM task WHERE project_id = p.id AND status = 'completed') as completed_tasks,
               (SELECT COUNT(*) FROM task WHERE project_id = p.id AND due_date < ? AND status = 'in_progress') as overdue_tasks
        FROM project p
        WHERE p.status NOT IN ('archived', 'cancelled') AND COALESCE(p.confidential, 0) = 0
    ''', (today_str,))
    projects = [dict(row) for row in cursor.fetchall()]
    
    # 人员工作量（排除已中止/归档项目的任务）
    cursor.execute('''
        SELECT per.id, per.name,
               COUNT(t.id) as total_tasks,
               SUM(CASE WHEN t.due_date < ? AND t.status = 'in_progress' THEN 1 ELSE 0 END) as overdue_count,
               SUM(CASE WHEN t.due_date >= ? AND t.due_date <= ? AND t.status = 'in_progress' AND t.progress < 80 THEN 1 ELSE 0 END) as high_risk_count
        FROM person per
        LEFT JOIN task t ON t.assignee_id = per.id AND t.status = 'in_progress'
        LEFT JOIN project p ON t.project_id = p.id AND p.status NOT IN ('archived', 'cancelled') AND COALESCE(p.confidential, 0) = 0
        GROUP BY per.id
        HAVING total_tasks > 0
        ORDER BY overdue_count DESC, high_risk_count DESC
    ''', (today_str, today_str, three_days_later))
    person_stats = [dict(row) for row in cursor.fetchall()]
    # 修复None值（line/position可能为NULL，避免JSON序列化排序错误）
    for p in person_stats:
        if p.get('line') is None:
            p['line'] = ''
        if p.get('position') is None:
            p['position'] = ''
        if p.get('avg_progress') is None:
            p['avg_progress'] = 0
    
    # 人员当日推迟次数（task_due_date_history，仅今天）
    cursor.execute('''
        SELECT t.assignee_id, COUNT(h.id) as delay_count
        FROM task_due_date_history h
        JOIN task t ON h.task_id = t.id
        WHERE h.new_due_date > h.old_due_date AND DATE(h.created_at) = ?
        GROUP BY t.assignee_id
    ''', (today_str,))
    delay_map = {row['assignee_id']: row['delay_count'] for row in cursor.fetchall()}
    
    # 人员当日评价统计（仅今天完成的任务）
    cursor.execute('''
        SELECT t.assignee_id,
               COUNT(t.id) as rated_count,
               SUM(CASE WHEN t.rating = 'outstanding' THEN 1 ELSE 0 END) as outstanding_count,
               SUM(CASE WHEN t.rating = 'excellent' THEN 1 ELSE 0 END) as excellent_count,
               SUM(CASE WHEN t.rating = 'normal' THEN 1 ELSE 0 END) as normal_count,
               SUM(CASE WHEN t.rating = 'insufficient' THEN 1 ELSE 0 END) as insufficient_count
        FROM task t
        WHERE t.rating IS NOT NULL AND DATE(t.completed_date) = ?
        GROUP BY t.assignee_id
    ''', (today_str,))
    rating_map = {}
    for row in cursor.fetchall():
        rating_map[row['assignee_id']] = {
            'rated_count': row['rated_count'],
            'outstanding': row['outstanding_count'],
            'excellent': row['excellent_count'],
            'normal': row['normal_count'],
            'insufficient': row['insufficient_count']
        }
    
    # 合并到person_stats
    for p in person_stats:
        p['delay_count'] = delay_map.get(p['id'], 0)
        p['rating'] = rating_map.get(p['id'], {'rated_count': 0, 'outstanding': 0, 'excellent': 0, 'normal': 0, 'insufficient': 0})
    
    # 人员当日负责人变更次数（task_assignee_history，仅今天）
    cursor.execute('''
        SELECT t.assignee_id as new_assignee_id, COUNT(h.id) as assignee_change_count
        FROM task_assignee_history h
        JOIN task t ON h.task_id = t.id
        WHERE DATE(h.created_at) = ?
        GROUP BY t.assignee_id
    ''', (today_str,))
    assignee_change_map = {row['new_assignee_id']: row['assignee_change_count'] for row in cursor.fetchall()}
    
    for p in person_stats:
        p['assignee_change_count'] = assignee_change_map.get(p['id'], 0)
    
    conn.close()
    
    # 评价统计（今日已完成任务）
    conn2 = get_db()
    cur2 = conn2.cursor()
    rating_stats = get_rating_stats(cur2, today_str, today_str)
    conn2.close()
    
    # 确保所有任务有start_date
    ensure_task_start_date(overdue_tasks)
    ensure_task_start_date(due_3days_tasks)
    ensure_task_start_date(due_week_tasks)
    
    return jsonify({
        'success': True,
        'date': today_str,
        'summary': {
            'total_tasks': total_tasks,
            'completed_tasks': completed_tasks,
            'in_progress_tasks': in_progress_tasks,
            'overdue_tasks': overdue_count,
            'due_3days': due_3days_count,
            'due_week': due_week_count
        },
        'overdue_tasks': overdue_tasks,
        'due_3days_tasks': due_3days_tasks,
        'due_week_tasks': due_week_tasks,
        'projects': projects,
        'person_stats': person_stats,
        'rating_stats': rating_stats
    })

@app.route('/api/report/weekly', methods=['GET'])
def get_weekly_report():
    """生成周报"""
    from datetime import datetime, timedelta
    
    # 计算本周起止时间
    today = datetime.now()
    week_start = today - timedelta(days=today.weekday())
    week_end = week_start + timedelta(days=6)
    
    conn = get_db()
    cursor = conn.cursor()
    
    # 本周完成的任务
    cursor.execute('''
        SELECT t.*, p.name as project_name, per.name as assignee_name
        FROM task t
        LEFT JOIN project p ON t.project_id = p.id
        LEFT JOIN person per ON t.assignee_id = per.id
        WHERE t.completed_date >= ? AND t.completed_date <= ?
        ORDER BY t.completed_date DESC
    ''', (week_start.strftime('%Y-%m-%d'), week_end.strftime('%Y-%m-%d')))
    completed_tasks = [dict(row) for row in cursor.fetchall()]
    
    # 本周创建的任务
    cursor.execute('''
        SELECT t.*, p.name as project_name, per.name as assignee_name
        FROM task t
        LEFT JOIN project p ON t.project_id = p.id
        LEFT JOIN person per ON t.assignee_id = per.id
        WHERE t.created_at >= ?
        ORDER BY t.created_at DESC
    ''', (week_start.strftime('%Y-%m-%d') + ' 00:00:00',))
    new_tasks = [dict(row) for row in cursor.fetchall()]
    
    # 本周解决的问题
    cursor.execute('''
        SELECT i.*, p.name as project_name
        FROM issue i
        LEFT JOIN project p ON i.project_id = p.id
        WHERE i.resolved_at >= ? AND i.status = 'resolved'
        ORDER BY i.resolved_at DESC
    ''', (week_start.strftime('%Y-%m-%d') + ' 00:00:00',))
    resolved_issues = [dict(row) for row in cursor.fetchall()]
    
    # 进行中的项目
    cursor.execute('''
        SELECT p.*, per.name as owner_name
        FROM project p
        LEFT JOIN person per ON p.owner_id = per.id
        WHERE p.status = 'in_progress' AND COALESCE(p.confidential, 0) = 0
    ''')
    active_projects = [dict(row) for row in cursor.fetchall()]
    
    # 即将到期任务（3天内到期且未完成，排除已中止）
    three_days_later = (today + timedelta(days=3)).strftime('%Y-%m-%d')
    today_str = today.strftime('%Y-%m-%d')
    cursor.execute('''
        SELECT t.*, p.name as project_name, per.name as assignee_name
        FROM task t
        LEFT JOIN project p ON t.project_id = p.id
        LEFT JOIN person per ON t.assignee_id = per.id
        WHERE t.due_date >= ? AND t.due_date <= ? AND t.status = 'in_progress'
        ORDER BY t.due_date ASC
    ''', (today_str, three_days_later))
    due_soon_tasks = [dict(row) for row in cursor.fetchall()]
    
    # 延期任务（已过截止日期且未完成，排除已中止）
    cursor.execute('''
        SELECT t.*, p.name as project_name, per.name as assignee_name
        FROM task t
        LEFT JOIN project p ON t.project_id = p.id
        LEFT JOIN person per ON t.assignee_id = per.id
        WHERE t.due_date < ? AND t.status = 'in_progress'
        ORDER BY t.due_date ASC
    ''', (today_str,))
    overdue_tasks = [dict(row) for row in cursor.fetchall()]
    
    # 风险任务（进度<50%且7天内到期，排除已中止）
    seven_days_later = (today + timedelta(days=7)).strftime('%Y-%m-%d')
    cursor.execute('''
        SELECT t.*, p.name as project_name, per.name as assignee_name
        FROM task t
        LEFT JOIN project p ON t.project_id = p.id
        LEFT JOIN person per ON t.assignee_id = per.id
        WHERE t.progress < 50 AND t.due_date <= ? AND t.status = 'in_progress'
        ORDER BY t.progress ASC
    ''', (seven_days_later,))
    risk_tasks = [dict(row) for row in cursor.fetchall()]
    
    # 统计数据（排除已中止）
    stats = {
        'week_start': week_start.strftime('%Y-%m-%d'),
        'week_end': week_end.strftime('%Y-%m-%d'),
        'completed_tasks': len(completed_tasks),
        'new_tasks': len(new_tasks),
        'resolved_issues': len(resolved_issues),
        'active_projects': len(active_projects),
        'due_soon_tasks': len(due_soon_tasks),
        'overdue_tasks': len(overdue_tasks),
        'risk_tasks': len(risk_tasks),
        'total_tasks': cursor.execute('SELECT COUNT(*) FROM task WHERE status != "cancelled"').fetchone()[0],
        'completed_total': cursor.execute('SELECT COUNT(*) FROM task WHERE status="completed"').fetchone()[0],
    }
    
    conn.close()
    
    # 评价统计（本周）
    conn2 = get_db()
    cur2 = conn2.cursor()
    rating_stats = get_rating_stats(cur2, week_start.strftime('%Y-%m-%d'), week_end.strftime('%Y-%m-%d'))
    conn2.close()
    
    # 确保所有任务有start_date
    ensure_task_start_date(completed_tasks)
    ensure_task_start_date(new_tasks)
    ensure_task_start_date(due_soon_tasks)
    ensure_task_start_date(overdue_tasks)
    ensure_task_start_date(risk_tasks)
    
    return jsonify({
        'success': True,
        'report': {
            'type': 'weekly',
            'period': f'{week_start.strftime("%Y-%m-%d")} ~ {week_end.strftime("%Y-%m-%d")}',
            'stats': stats,
            'completed_tasks': completed_tasks,
            'new_tasks': new_tasks,
            'resolved_issues': resolved_issues,
            'active_projects': active_projects,
            'due_soon_tasks': due_soon_tasks,
            'overdue_tasks': overdue_tasks,
            'risk_tasks': risk_tasks,
            'rating_stats': rating_stats
        }
    })

@app.route('/api/report/biweekly', methods=['GET'])
def get_biweekly_report():
    """生成双周报：包含上周+本周的数据"""
    from datetime import datetime, timedelta

    today = datetime.now()
    # 上周起止
    last_week_end = today - timedelta(days=today.weekday() + 1)  # 上周日
    last_week_start = last_week_end - timedelta(days=6)  # 上周一
    # 本周起止
    this_week_start = today - timedelta(days=today.weekday())  # 本周一
    this_week_end = this_week_start + timedelta(days=6)  # 本周日

    conn = get_db()
    cursor = conn.cursor()

    # 上周完成的任务
    cursor.execute('''
        SELECT t.*, p.name as project_name, per.name as assignee_name,
               pc.name as category_name, pc.color as category_color
        FROM task t
        LEFT JOIN project p ON t.project_id = p.id
        LEFT JOIN person per ON t.assignee_id = per.id
        LEFT JOIN project_category pc ON p.category_id = pc.id
        WHERE t.completed_date >= ? AND t.completed_date <= ?
          AND COALESCE(p.confidential,0)=0
        ORDER BY pc.name, t.completed_date DESC
    ''', (last_week_start.strftime('%Y-%m-%d'), last_week_end.strftime('%Y-%m-%d')))
    last_week_completed = [dict(row) for row in cursor.fetchall()]

    # 本周完成的任务
    cursor.execute('''
        SELECT t.*, p.name as project_name, per.name as assignee_name,
               pc.name as category_name, pc.color as category_color
        FROM task t
        LEFT JOIN project p ON t.project_id = p.id
        LEFT JOIN person per ON t.assignee_id = per.id
        LEFT JOIN project_category pc ON p.category_id = pc.id
        WHERE t.completed_date >= ? AND t.completed_date <= ?
          AND COALESCE(p.confidential,0)=0
        ORDER BY pc.name, t.completed_date DESC
    ''', (this_week_start.strftime('%Y-%m-%d'), this_week_end.strftime('%Y-%m-%d')))
    this_week_completed = [dict(row) for row in cursor.fetchall()]

    # 上周新增的任务
    cursor.execute('''
        SELECT t.*, p.name as project_name,
               pc.name as category_name, pc.color as category_color
        FROM task t
        LEFT JOIN project p ON t.project_id = p.id
        LEFT JOIN project_category pc ON p.category_id = pc.id
        WHERE t.created_at >= ? AND t.created_at < ?
          AND COALESCE(p.confidential,0)=0
        ORDER BY pc.name, t.created_at DESC
    ''', (last_week_start.strftime('%Y-%m-%d') + ' 00:00:00', this_week_start.strftime('%Y-%m-%d') + ' 00:00:00'))
    last_week_new = [dict(row) for row in cursor.fetchall()]

    # 本周新增的任务
    cursor.execute('''
        SELECT t.*, p.name as project_name,
               pc.name as category_name, pc.color as category_color
        FROM task t
        LEFT JOIN project p ON t.project_id = p.id
        LEFT JOIN project_category pc ON p.category_id = pc.id
        WHERE t.created_at >= ?
        ORDER BY pc.name, t.created_at DESC
    ''', (this_week_start.strftime('%Y-%m-%d') + ' 00:00:00',))
    this_week_new = [dict(row) for row in cursor.fetchall()]

    # 进行中的项目
    cursor.execute('''
        SELECT p.*, per.name as owner_name, pc.name as category_name, pc.color as category_color
        FROM project p
        LEFT JOIN person per ON p.owner_id = per.id
        LEFT JOIN project_category pc ON p.category_id = pc.id
        WHERE p.status = 'in_progress' AND COALESCE(p.confidential,0)=0
        ORDER BY p.progress DESC
    ''')
    active_projects = [dict(row) for row in cursor.fetchall()]

    # 延期任务
    today_str = today.strftime('%Y-%m-%d')
    cursor.execute('''
        SELECT t.*, p.name as project_name, per.name as assignee_name,
               pc.name as category_name, pc.color as category_color
        FROM task t
        LEFT JOIN project p ON t.project_id = p.id
        LEFT JOIN person per ON t.assignee_id = per.id
        LEFT JOIN project_category pc ON p.category_id = pc.id
        WHERE t.due_date < ? AND t.status = 'in_progress'
          AND COALESCE(p.confidential,0)=0
        ORDER BY pc.name, t.due_date ASC
    ''', (today_str,))
    overdue_tasks = [dict(row) for row in cursor.fetchall()]

    # 即将到期任务（3天内）
    three_days_later = (today + timedelta(days=3)).strftime('%Y-%m-%d')
    cursor.execute('''
        SELECT t.*, p.name as project_name, per.name as assignee_name,
               pc.name as category_name, pc.color as category_color
        FROM task t
        LEFT JOIN project p ON t.project_id = p.id
        LEFT JOIN person per ON t.assignee_id = per.id
        LEFT JOIN project_category pc ON p.category_id = pc.id
        WHERE t.due_date >= ? AND t.due_date <= ? AND t.status = 'in_progress'
          AND COALESCE(p.confidential,0)=0
        ORDER BY pc.name, t.due_date ASC
    ''', (today_str, three_days_later))
    due_soon_tasks = [dict(row) for row in cursor.fetchall()]

    # 风险任务
    seven_days_later = (today + timedelta(days=7)).strftime('%Y-%m-%d')
    cursor.execute('''
        SELECT t.*, p.name as project_name, per.name as assignee_name,
               pc.name as category_name, pc.color as category_color
        FROM task t
        LEFT JOIN project p ON t.project_id = p.id
        LEFT JOIN person per ON t.assignee_id = per.id
        LEFT JOIN project_category pc ON p.category_id = pc.id
        WHERE t.progress < 50 AND t.due_date <= ? AND t.status = 'in_progress'
          AND COALESCE(p.confidential,0)=0
        ORDER BY pc.name, t.progress ASC
    ''', (seven_days_later,))
    risk_tasks = [dict(row) for row in cursor.fetchall()]

    conn.close()

    return jsonify({
        'success': True,
        'report': {
            'type': 'biweekly',
            'period': f'{last_week_start.strftime("%Y-%m-%d")} ~ {this_week_end.strftime("%Y-%m-%d")}',
            'last_week': {
                'period': f'{last_week_start.strftime("%Y-%m-%d")} ~ {last_week_end.strftime("%Y-%m-%d")}',
                'new_tasks': last_week_new,
                'completed_tasks': last_week_completed,
            },
            'this_week': {
                'period': f'{this_week_start.strftime("%Y-%m-%d")} ~ {this_week_end.strftime("%Y-%m-%d")}',
                'new_tasks': this_week_new,
                'completed_tasks': this_week_completed,
            },
            'stats': {
                'last_week_new': len(last_week_new),
                'last_week_completed': len(last_week_completed),
                'this_week_new': len(this_week_new),
                'this_week_completed': len(this_week_completed),
                'total_completed': len(last_week_completed) + len(this_week_completed),
                'total_new': len(last_week_new) + len(this_week_new),
                'active_projects': len(active_projects),
                'overdue_tasks': len(overdue_tasks),
                'due_soon_tasks': len(due_soon_tasks),
                'risk_tasks': len(risk_tasks),
            },
            'overdue_tasks': overdue_tasks,
            'due_soon_tasks': due_soon_tasks,
            'risk_tasks': risk_tasks,
            'active_projects': active_projects
        }
    })

@app.route('/api/report/person-weekly', methods=['GET'])
def get_person_weekly_report():
    """人员维度周报：每人主导/参与项目的工作量、完成情况与评价。
    查询参数 offset=0 本周 / -1 上周。
    """
    try:
        offset = int(request.args.get('offset', 0))
    except Exception:
        offset = 0
    # window：'week'（默认自然周）或整数天数（滚动窗口）
    _w = request.args.get('window', 'week')
    window = None
    if _w and _w != 'week':
        try:
            window = int(_w)
        except Exception:
            window = None
    conn = get_db()
    cursor = conn.cursor()
    try:
        import person_weekly as pw
        data = pw.build_person_weekly(cursor, offset=offset, window=window)
    finally:
        conn.close()
    return jsonify({'success': True, 'report': data})


@app.route('/api/report/monthly', methods=['GET'])
def get_monthly_report():
    """生成月报 - 支持year/month参数选择历史月份"""
    return get_period_report('monthly')

@app.route('/api/report/quarterly', methods=['GET'])
def get_quarterly_report():
    """生成季度报"""
    return get_period_report('quarterly')

@app.route('/api/report/annual', methods=['GET'])
def get_annual_report():
    """生成年度报"""
    return get_period_report('annual')

def get_period_report(report_type):
    """通用报告生成 - 月报/季度报/年度报"""
    from datetime import datetime
    import calendar
    
    today = datetime.now()
    
    # 根据报告类型确定时间范围
    if report_type == 'monthly':
        year = int(request.args.get('year', today.year))
        month = int(request.args.get('month', today.month))
        period_start = datetime(year, month, 1)
        last_day = calendar.monthrange(year, month)[1]
        period_end = datetime(year, month, last_day)
        period_label = f'{year}年{month:02d}月'
        period_key = f'{year}-{month:02d}'
    elif report_type == 'quarterly':
        year = int(request.args.get('year', today.year))
        quarter = int(request.args.get('quarter', (today.month - 1) // 3 + 1))
        q_start_month = (quarter - 1) * 3 + 1
        q_end_month = quarter * 3
        period_start = datetime(year, q_start_month, 1)
        last_day = calendar.monthrange(year, q_end_month)[1]
        period_end = datetime(year, q_end_month, last_day)
        period_label = f'{year}年第{quarter}季度'
        period_key = f'{year}-Q{quarter}'
    elif report_type == 'annual':
        year = int(request.args.get('year', today.year))
        period_start = datetime(year, 1, 1)
        period_end = datetime(year, 12, 31)
        period_label = f'{year}年度'
        period_key = f'{year}'
    else:
        return jsonify({'success': False, 'error': 'Unknown report type'}), 400
    
    start_str = period_start.strftime('%Y-%m-%d')
    end_str = period_end.strftime('%Y-%m-%d')
    
    # ★ 2026-12-14 老周：年度报告应包含【当年已结项项目】与【保密项目】的所有统计信息。
    #   → 年报放宽口径；月报/季报维持原样（老周本次只提年度报告）。
    INCLUDE_ALL = (report_type == 'annual')
    # 宽口径不排除已结项/中止项目、不排除保密项目；窄口径保持原有过滤
    PROJ_FILTER_WIDE = ''
    PROJ_FILTER_NARROW = " AND p.status NOT IN ('archived','cancelled') AND COALESCE(p.confidential, 0) = 0 "
    CONF_FILTER_WIDE = ''
    CONF_FILTER_NARROW = ' AND t.project_id NOT IN (SELECT id FROM project WHERE COALESCE(confidential, 0) = 1) '
    proj_filter = PROJ_FILTER_WIDE if INCLUDE_ALL else PROJ_FILTER_NARROW
    conf_filter = CONF_FILTER_WIDE if INCLUDE_ALL else CONF_FILTER_NARROW
    
    conn = get_db()
    cursor = conn.cursor()
    
    # 期间完成的任务
    cursor.execute(f'''
        SELECT t.*, p.name as project_name, per.name as assignee_name
        FROM task t
        LEFT JOIN project p ON t.project_id = p.id
        LEFT JOIN person per ON t.assignee_id = per.id
        WHERE t.completed_date >= ? AND t.completed_date <= ?
          AND t.status != 'cancelled'{conf_filter}
        ORDER BY t.completed_date DESC
    ''', (start_str, end_str))
    completed_tasks = [dict(row) for row in cursor.fetchall()]
    
    # 期间完成的项目
    cursor.execute(f'''
        SELECT p.*, per.name as owner_name
        FROM project p
        LEFT JOIN person per ON p.owner_id = per.id
        WHERE p.actual_end_date >= ? AND p.actual_end_date <= ?
          AND p.status != 'cancelled'{'' if INCLUDE_ALL else ' AND COALESCE(p.confidential, 0) = 0 '}
        ORDER BY p.actual_end_date DESC
    ''', (start_str, end_str))
    completed_projects = [dict(row) for row in cursor.fetchall()]
    
    # 期间解决的问题
    cursor.execute('''
        SELECT COUNT(*) FROM issue WHERE resolved_at >= ? AND resolved_at <= ? AND status = 'resolved'
    ''', (start_str + ' 00:00:00', end_str + ' 23:59:59'))
    resolved_count = cursor.fetchone()[0]
    
    # 期间新增的问题
    cursor.execute('''
        SELECT COUNT(*) FROM issue WHERE created_at >= ? AND created_at <= ?
    ''', (start_str + ' 00:00:00', end_str + ' 23:59:59'))
    new_issues_count = cursor.fetchone()[0]
    
    # 人员绩效 - 期间内分配的任务（排除已中止+机密项目）
    cursor.execute(f'''
        SELECT per.name, per.id as person_id, per.line, per.position,
               COUNT(t.id) as task_count,
               SUM(CASE WHEN t.status = 'completed' THEN 1 ELSE 0 END) as completed_count,
               SUM(CASE WHEN t.status = 'in_progress' THEN 1 ELSE 0 END) as in_progress_count,
               SUM(CASE WHEN t.status = 'pending' THEN 1 ELSE 0 END) as pending_count,
               AVG(CASE WHEN t.status = 'completed' THEN t.progress ELSE NULL END) as avg_progress
        FROM person per
        LEFT JOIN task t ON t.assignee_id = per.id AND t.status != 'cancelled'
            AND ((t.created_at >= ? AND t.created_at <= ?)
                 OR (t.completed_date >= ? AND t.completed_date <= ?)
                 OR (t.status IN ('in_progress', 'pending'))){conf_filter}
        WHERE per.status = 'active'
        GROUP BY per.id
        HAVING task_count > 0
        ORDER BY completed_count DESC
    ''', (start_str + ' 00:00:00', end_str + ' 23:59:59', start_str + ' 00:00:00', end_str + ' 23:59:59'))
    person_stats = [dict(row) for row in cursor.fetchall()]
    # 修复None值（line/position可能为NULL，避免JSON序列化排序错误）
    for p in person_stats:
        if p.get('line') is None:
            p['line'] = ''
        if p.get('position') is None:
            p['position'] = ''
        if p.get('avg_progress') is None:
            p['avg_progress'] = 0
    
    # 人员延期次数统计
    # ★ 2026-12-13 排除机密项目与已取消任务（与 get_person_delay_details 口径一致，
    #   否则摘要角标与明细分组对不上，且机密项目任务名会泄漏进导出件）
    cursor.execute(f'''
        SELECT per.name as person_name, per.id as person_id,
               COUNT(h.id) as delay_count,
               COUNT(DISTINCT h.task_id) as delayed_tasks
        FROM task_due_date_history h
        LEFT JOIN task t ON h.task_id = t.id
        LEFT JOIN person per ON t.assignee_id = per.id
        WHERE h.new_due_date > h.old_due_date
        AND h.created_at >= ? AND h.created_at <= ?
        AND t.status != 'cancelled'{conf_filter}
        GROUP BY per.id
        ORDER BY delay_count DESC
    ''', (start_str + ' 00:00:00', end_str + ' 23:59:59'))
    person_delay_stats = [dict(row) for row in cursor.fetchall()]
    
    # 合并延期到person_stats
    delay_map = {d['person_id']: d for d in person_delay_stats}
    for p in person_stats:
        d = delay_map.get(p.get('person_id'))
        p['delay_count'] = d['delay_count'] if d else 0
        p['delayed_tasks'] = d['delayed_tasks'] if d else 0
    
    # 人员评价统计
    cursor.execute('''
        SELECT per.name as person_name, per.id as person_id,
               t.rating, COUNT(*) as count
        FROM task t
        LEFT JOIN person per ON t.assignee_id = per.id
        WHERE t.rating IS NOT NULL
        AND t.completed_date >= ? AND t.completed_date <= ?
        GROUP BY per.id, t.rating
    ''', (start_str, end_str))
    person_rating_rows = cursor.fetchall()
    # 构建人员评价map
    person_rating_map = {}
    for row in person_rating_rows:
        r = dict(row)
        pid = r['person_id']
        if pid not in person_rating_map:
            person_rating_map[pid] = {'name': r['person_name'], 'ratings': {}, 'total': 0}
        rating_label = {'insufficient': '不足', 'normal': '正常', 'excellent': '优秀', 'outstanding': '卓越'}.get(r['rating'], r['rating'])
        person_rating_map[pid]['ratings'][rating_label] = r['count']
        person_rating_map[pid]['total'] += r['count']
    # 合并到person_stats
    for p in person_stats:
        pr = person_rating_map.get(p.get('person_id'))
        if pr:
            p['rating_detail'] = pr['ratings']
            p['rating_total'] = pr['total']
        else:
            p['rating_detail'] = {}
            p['rating_total'] = 0
    
    # 人员负责人变更次数（期间内）
    cursor.execute('''
        SELECT t.assignee_id as person_id, COUNT(h.id) as assignee_change_count
        FROM task_assignee_history h
        JOIN task t ON h.task_id = t.id
        WHERE h.created_at >= ? AND h.created_at <= ?
        GROUP BY t.assignee_id
    ''', (start_str + ' 00:00:00', end_str + ' 23:59:59'))
    assignee_change_map = {row['person_id']: row['assignee_change_count'] for row in cursor.fetchall()}
    for p in person_stats:
        p['assignee_change_count'] = assignee_change_map.get(p.get('person_id'), 0)
    
    # 当前延期任务（排除已中止项目）
    today_str = today.strftime('%Y-%m-%d')
    cursor.execute(f'''
        SELECT t.*, p.name as project_name, per.name as assignee_name
        FROM task t
        LEFT JOIN project p ON t.project_id = p.id
        LEFT JOIN person per ON t.assignee_id = per.id
        WHERE t.due_date < ? AND t.status NOT IN ('completed', 'cancelled')
        {proj_filter}
        ORDER BY t.due_date ASC
    ''', (today_str,))
    overdue_tasks = [dict(row) for row in cursor.fetchall()]
    
    # 问题趋势
    cursor.execute('''
        SELECT 
            COUNT(CASE WHEN i.created_at >= ? THEN 1 END) as new_issues,
            COUNT(CASE WHEN i.resolved_at >= ? AND i.status = 'resolved' THEN 1 END) as resolved_issues,
            COUNT(CASE WHEN i.status NOT IN ('resolved', 'closed') THEN 1 END) as pending_issues
        FROM issue i
    ''', (start_str + ' 00:00:00', start_str + ' 00:00:00'))
    issue_trend = dict(cursor.fetchone())
    
    # 活跃项目
    cursor.execute(f'''
        SELECT p.*, per.name as owner_name,
               (SELECT COUNT(*) FROM task t WHERE t.project_id = p.id AND t.status != 'cancelled') as total_tasks,
               (SELECT COUNT(*) FROM task t WHERE t.project_id = p.id AND t.status = 'completed') as done_tasks
        FROM project p
        LEFT JOIN person per ON p.owner_id = per.id
        WHERE p.status != 'cancelled'
          {'' if INCLUDE_ALL else "AND p.status = 'in_progress' AND COALESCE(p.confidential, 0) = 0"}
    ''')
    active_projects = [dict(row) for row in cursor.fetchall()]
    
    # 季度报/年度报额外维度：月度趋势
    monthly_trend = []
    # ★ 额外维度：人员工作量分布（月/季/年报都需要一张工作量柱状图）
    person_workload = []
    if report_type in ('monthly', 'quarterly', 'annual'):
        cursor.execute('''
            SELECT COALESCE(per.name, '未分配') as name,
                   COUNT(*) as completed,
                   SUM(CASE WHEN t.status = 'in_progress' THEN 1 ELSE 0 END) as in_progress,
                   SUM(CASE WHEN t.status = 'pending' THEN 1 ELSE 0 END) as pending,
                   SUM(CASE WHEN t.due_date < ? AND t.status NOT IN ('completed','cancelled') THEN 1 ELSE 0 END) as overdue
            FROM task t
            LEFT JOIN person per ON t.assignee_id = per.id
            LEFT JOIN project p ON t.project_id = p.id
            WHERE t.status != 'cancelled' AND p.status NOT IN ('archived','cancelled')
              AND COALESCE(p.confidential, 0) = 0
              AND (t.completed_date >= ? AND t.completed_date <= ?
                   OR (t.status != 'completed' AND t.due_date >= ? AND t.due_date <= ?))
            GROUP BY per.name
            ORDER BY completed DESC, in_progress DESC
        ''', (end_str, start_str, end_str, start_str, end_str))
        person_workload = [dict(row) for row in cursor.fetchall()]

        # ★ 每人参与的项目清单（项目名 + 该人任务数 + 项目进度）
        cursor.execute('''
            SELECT COALESCE(per.name, '未分配') as name,
                   pj.name as project_name,
                   pj.progress as project_progress,
                   COUNT(t.id) as task_count,
                   SUM(CASE WHEN t.status = 'completed' THEN 1 ELSE 0 END) as completed
            FROM task t
            LEFT JOIN person per ON t.assignee_id = per.id
            JOIN project pj ON t.project_id = pj.id
            WHERE t.status != 'cancelled' AND pj.status NOT IN ('archived','cancelled')
              AND COALESCE(pj.confidential, 0) = 0
              AND (t.completed_date >= ? AND t.completed_date <= ?
                   OR (t.status != 'completed' AND t.due_date >= ? AND t.due_date <= ?))
            GROUP BY per.name, pj.id
        ''', (start_str, end_str, start_str, end_str))
        _proj_map = {}
        for r in cursor.fetchall():
            row = dict(r)
            _proj_map.setdefault(row['name'], []).append({
                'project_name': row['project_name'],
                'project_progress': row['project_progress'],
                'task_count': row['task_count'],
                'completed': row['completed'],
            })
        for w in person_workload:
            w['projects'] = _proj_map.get(w['name'], [])

    if report_type in ('quarterly', 'annual'):
        if report_type == 'quarterly':
            months_range = range(q_start_month, q_end_month + 1)
        else:
            months_range = range(1, 13)
        for m in months_range:
            m_start = datetime(year, m, 1).strftime('%Y-%m-%d')
            m_last = calendar.monthrange(year, m)[1]
            m_end = datetime(year, m, m_last).strftime('%Y-%m-%d')
            cursor.execute('''
                SELECT 
                    COUNT(CASE WHEN t.completed_date >= ? AND t.completed_date <= ? THEN 1 END) as completed,
                    COUNT(CASE WHEN t.due_date < ? AND t.status NOT IN ('completed','cancelled') THEN 1 END) as overdue
                FROM task t
                LEFT JOIN project p ON t.project_id = p.id
                WHERE t.status != 'cancelled' AND p.status NOT IN ('archived','cancelled') AND COALESCE(p.confidential, 0) = 0
            ''', (m_start, m_end, today_str))
            row = dict(cursor.fetchone())
            row['month'] = f'{m:02d}月'
            # 月度完成任务按人员分布（趋势图堆叠用）
            cursor.execute('''
                SELECT COALESCE(per.name, '未分配') as name, COUNT(*) as cnt
                FROM task t
                LEFT JOIN person per ON t.assignee_id = per.id
                LEFT JOIN project p ON t.project_id = p.id
                WHERE t.status = 'completed' AND t.completed_date >= ? AND t.completed_date <= ?
                  AND p.status NOT IN ('archived','cancelled') AND COALESCE(p.confidential, 0) = 0
                GROUP BY per.id
                ORDER BY cnt DESC
            ''', (m_start, m_end))
            row['by_person'] = [{'name': r['name'], 'count': r['cnt']} for r in cursor.fetchall()]
            monthly_trend.append(row)
    
    stats = {
        'period_key': period_key,
        'completed_tasks': len(completed_tasks),
        'completed_projects': len(completed_projects),
        'resolved_issues': resolved_count,
        'new_issues': new_issues_count,
        'overdue_tasks': len(overdue_tasks),
        'active_projects': len(active_projects),
    }
    
    # 评价统计
    # 任务参与人统计（合并到person_stats，含去重+负荷分数）——补回 10/29 报表重写时丢失的调用
    participate_stats = get_participate_stats(cursor, start_str, end_str)
    merge_participate_into_person_stats(person_stats, participate_stats)

    # ★ 2026-12-13 老周要求：年报里每个人的任务要「清晰列出来」，
    #   不能只显示「…另有 N 项」。这里按人归集报告期内负责任务的完整明细，
    #   口径与 person_stats 一致（created/completed 在期内 或 状态为进行中/待办）。
    person_task_details = get_person_task_details(cursor, start_str, end_str, include_all=INCLUDE_ALL)
    person_delay_details = get_person_delay_details(cursor, start_str, end_str, include_all=INCLUDE_ALL)
    for _p in person_stats:
        _p['tasks'] = person_task_details.get(_p.get('name'), [])
        _p['delay_details'] = person_delay_details.get(_p.get('name'), [])
    
    rating_stats = get_rating_stats(cursor, start_str, end_str, include_all=INCLUDE_ALL)
    
    conn.close()
    
    # 确保所有任务有start_date
    ensure_task_start_date(completed_tasks)
    ensure_task_start_date(overdue_tasks)
    
    report = {
        'type': report_type,
        'period': period_label,
        'start_date': start_str,
        'end_date': end_str,
        'stats': stats,
        'completed_tasks': completed_tasks,
        'completed_projects': completed_projects,
        'person_stats': person_stats,
        'person_task_details': person_task_details,
        'person_delay_details': person_delay_details,
        'overdue_tasks': overdue_tasks,
        'issue_trend': issue_trend,
        'active_projects': active_projects,
        'rating_stats': rating_stats,
        'monthly_trend': monthly_trend,
        'person_workload': person_workload,
    }
    
    # 递归清理None值（避免JSON序列化排序错误）
    def clean_none(obj):
        if isinstance(obj, dict):
            return {k: clean_none(v) for k, v in obj.items()}
        elif isinstance(obj, list):
            return [clean_none(item) for item in obj]
        elif obj is None:
            return ''
        return obj
    
    report = clean_none(report)
    
    return jsonify({'success': True, 'report': report})

@app.route('/api/report/export', methods=['POST'])
def export_report():
    """导出报告"""
    from datetime import datetime, timedelta
    import calendar
    
    data = request.get_json(silent=True) or request.json or {}
    report_type = data.get('type', 'weekly')
    format_type = data.get('format', 'html')
    today = datetime.now()
    
    # 获取报告数据
    if report_type == 'weekly':
        week_start = today - timedelta(days=today.weekday())
        week_end = week_start + timedelta(days=6)
        
        conn = get_db()
        cursor = conn.cursor()
        
        cursor.execute('''
            SELECT t.*, p.name as project_name FROM task t
            LEFT JOIN project p ON t.project_id = p.id
            WHERE t.status = 'completed'
            ORDER BY t.completed_date DESC LIMIT 20
        ''')
        tasks = [dict(row) for row in cursor.fetchall()]
        ensure_task_start_date(tasks)
        
        conn.close()
        
        content = f"""
<!DOCTYPE html>
<html>
<head><meta charset="UTF-8"><title>周报 - {week_start.strftime('%Y-%m-%d')}</title></head>
<body style="font-family: sans-serif; padding: 20px;">
<h1>📊 项目管理周报</h1>
<h2>报告周期：{week_start.strftime('%Y-%m-%d')} ~ {week_end.strftime('%Y-%m-%d')}</h2>
<hr>
<h3>✅ 已完成任务 ({len(tasks)}个)</h3>
<table border="1" style="border-collapse: collapse; width: 100%;">
<tr><th>任务名称</th><th>所属项目</th><th>完成日期</th></tr>
{"".join([f"<tr><td>{t['name']}</td><td>{t['project_name'] or '-'}</td><td>{t['completed_date'] or '-'}</td></tr>" for t in tasks])}
</table>
<hr>
<p style="color: #666;">生成时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}</p>
</body>
</html>
"""
        
        filename = f"weekly_report_{week_start.strftime('%Y%m%d')}_{datetime.now().strftime('%Y%m%d')}.html"
        
    else:
        # 月报导出 — 完整实现
        import calendar
        month_start_d = today.replace(day=1)
        last_day = calendar.monthrange(today.year, today.month)[1]
        month_end_d = today.replace(day=last_day)
        
        conn = get_db()
        cursor = conn.cursor()
        
        cursor.execute('''
            SELECT t.*, p.name as project_name, per.name as assignee_name
            FROM task t
            LEFT JOIN project p ON t.project_id = p.id
            LEFT JOIN person per ON t.assignee_id = per.id
            WHERE t.completed_date >= ? AND t.completed_date <= ?
            ORDER BY t.completed_date DESC
        ''', (month_start_d.strftime('%Y-%m-%d'), month_end_d.strftime('%Y-%m-%d')))
        completed_tasks = [dict(row) for row in cursor.fetchall()]
        
        cursor.execute('''
            SELECT per.name, COUNT(t.id) as task_count,
                   SUM(CASE WHEN t.status = 'completed' THEN 1 ELSE 0 END) as completed_count
            FROM person per
            LEFT JOIN task t ON t.assignee_id = per.id
            GROUP BY per.id HAVING task_count > 0
            ORDER BY completed_count DESC
        ''')
        person_stats = [dict(row) for row in cursor.fetchall()]
    # 修复None值（line/position可能为NULL，避免JSON序列化排序错误）
    for p in person_stats:
        if p.get('line') is None:
            p['line'] = ''
        if p.get('position') is None:
            p['position'] = ''
        if p.get('avg_progress') is None:
            p['avg_progress'] = 0
        
        conn.close()
        
        content = f"""
<!DOCTYPE html>
<html>
<head><meta charset="UTF-8"><title>月报 - {today.strftime('%Y-%m')}</title></head>
<body style="font-family: sans-serif; padding: 20px;">
<h1>📊 项目管理月报</h1>
<h2>统计月份：{today.strftime('%Y年%m月')}</h2>
<hr>
<h3>✅ 本月完成任务 ({len(completed_tasks)}个)</h3>
<table border="1" style="border-collapse: collapse; width: 100%;">
<tr><th>任务名称</th><th>所属项目</th><th>负责人</th><th>完成日期</th></tr>
{"".join([f"<tr><td>{t['name']}</td><td>{t['project_name'] or '-'}</td><td>{t['assignee_name'] or '-'}</td><td>{t['completed_date'] or '-'}</td></tr>" for t in completed_tasks])}
</table>
<h3>👥 人员工作量统计</h3>
<table border="1" style="border-collapse: collapse; width: 100%;">
<tr><th>姓名</th><th>总任务</th><th>已完成</th><th>完成率</th></tr>
{"".join([f"<tr><td>{p['name']}</td><td>{p['task_count']}</td><td>{p['completed_count']}</td><td>{round(p['completed_count']/p['task_count']*100) if p['task_count']>0 else 0}%</td></tr>" for p in person_stats])}
</table>
<hr>
<p style="color: #666;">生成时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}</p>
</body>
</html>
"""
        filename = f"monthly_report_{today.strftime('%Y%m')}_{datetime.now().strftime('%Y%m%d')}.html"
    
    import tempfile
    import os
    filepath = os.path.join(tempfile.gettempdir(), filename)
    with open(filepath, 'w', encoding='utf-8') as f:
        f.write(content)
    
    return send_file(filepath, as_attachment=True, download_name=filename)

# ========== Report Data API (JSON, no auth) ==========

@app.route('/api/report/data', methods=['GET'])
def get_report_data():
    """Return report data as JSON for AI consumption"""
    import calendar as cal_module
    report_type = request.args.get('type', 'daily')
    conn = get_db()
    cur = conn.cursor()
    today_str = request.args.get('date', datetime.now().strftime('%Y-%m-%d'))

    if report_type == 'daily':
        cur.execute('SELECT COUNT(*) FROM task WHERE status != "cancelled"')
        total = cur.fetchone()[0]
        cur.execute('SELECT COUNT(*) FROM task WHERE status = "completed"')
        done = cur.fetchone()[0]
        cur.execute('SELECT COUNT(*) FROM task WHERE status = "in_progress"')
        in_prog = cur.fetchone()[0]
        cur.execute('''SELECT COUNT(*) FROM task t LEFT JOIN project p ON t.project_id=p.id
            WHERE t.due_date < ? AND t.status="in_progress" AND p.status NOT IN ("archived","cancelled") AND COALESCE(p.confidential,0)=0''',
            (today_str,))
        overdue_c = cur.fetchone()[0]
        cur.execute('''SELECT COUNT(*) FROM task t LEFT JOIN project p ON t.project_id=p.id
            WHERE t.due_date >= ? AND t.due_date <= ? AND t.status="in_progress" AND p.status NOT IN ("archived","cancelled") AND COALESCE(p.confidential,0)=0''',
            (today_str, (datetime.now()+timedelta(days=3)).strftime('%Y-%m-%d'),))
        due3 = cur.fetchone()[0]
        cur.execute('''SELECT t.id,t.name,t.due_date,p.name as proj,per.name as assignee
            FROM task t LEFT JOIN project p ON t.project_id=p.id LEFT JOIN person per ON t.assignee_id=per.id
            WHERE t.due_date < ? AND t.status="in_progress" AND p.status NOT IN ("archived","cancelled") AND COALESCE(p.confidential,0)=0
            ORDER BY t.due_date ASC''',
            (today_str,))
        overdue_tasks = [dict(r) for r in cur.fetchall()]
        for t in overdue_tasks:
            t['overdue_days'] = (datetime.now().date() - datetime.strptime(t['due_date'], '%Y-%m-%d').date()).days
        cur.execute('''SELECT t.id,t.name,t.due_date,p.name as proj,per.name as assignee
            FROM task t LEFT JOIN project p ON t.project_id=p.id LEFT JOIN person per ON t.assignee_id=per.id
            WHERE t.due_date > ? AND t.due_date <= ? AND t.status="in_progress" AND p.status NOT IN ("archived","cancelled") AND COALESCE(p.confidential,0)=0
            ORDER BY t.due_date ASC''',
            ((datetime.now()+timedelta(days=3)).strftime('%Y-%m-%d'), (datetime.now()+timedelta(days=7)).strftime('%Y-%m-%d')))
        due_week = [dict(r) for r in cur.fetchall()]
        for t in due_week:
            t['remaining_days'] = (datetime.strptime(t['due_date'], '%Y-%m-%d').date() - datetime.now().date()).days
        cur.execute('''SELECT p.id,p.name,p.progress,
            (SELECT COUNT(*) FROM task WHERE project_id=p.id) as total,
            (SELECT COUNT(*) FROM task WHERE project_id=p.id AND status="completed") as done,
            (SELECT COUNT(*) FROM task t2 JOIN project p2 ON t2.project_id=p2.id
             WHERE t2.project_id=p.id AND t2.due_date < ? AND t2.status="in_progress" AND p2.status NOT IN ("archived","cancelled")) as overdue
            FROM project p WHERE p.status NOT IN ("archived","cancelled") AND COALESCE(p.confidential,0)=0 ORDER BY p.name''',
            (today_str,))
        projects = [dict(r) for r in cur.fetchall()]
        conn.close()
        return jsonify({'success': True, 'type': 'daily', 'date': today_str,
            'summary': {'total_tasks': total, 'completed_tasks': done, 'in_progress_tasks': in_prog,
                        'overdue_tasks': overdue_c, 'due_3days': due3},
            'overdue_tasks': overdue_tasks, 'due_week_tasks': due_week,
            'projects': [{'id':p['id'],'name':p['name'],'total':p.get('total',0),'done':p.get('done',0),
                         'overdue':p.get('overdue',0),'progress':p.get('progress',0)} for p in projects]})

    elif report_type == 'weekly':
        ws = (datetime.now() - timedelta(days=datetime.now().weekday())).strftime('%Y-%m-%d')
        we = (datetime.strptime(ws, '%Y-%m-%d') + timedelta(days=6)).strftime('%Y-%m-%d')
        cur.execute('''SELECT t.id,t.name,t.completed_date,p.name as proj,per.name as assignee
            FROM task t LEFT JOIN project p ON t.project_id=p.id LEFT JOIN person per ON t.assignee_id=per.id
            WHERE t.completed_date >= ? AND t.completed_date <= ? ORDER BY t.completed_date DESC''',
            (ws, we))
        completed = [dict(r) for r in cur.fetchall()]
        cur.execute('SELECT COUNT(*) FROM task WHERE status != "cancelled"')
        total = cur.fetchone()[0]
        conn.close()
        return jsonify({'success': True, 'type': 'weekly', 'period': f'{ws} ~ {we}',
            'summary': {'total_tasks': total, 'completed_total': len(completed)},
            'completed_tasks': completed})

    elif report_type == 'monthly':
        year = int(request.args.get('year', datetime.now().year))
        month = int(request.args.get('month', datetime.now().month))
        ps = datetime(year, month, 1).strftime('%Y-%m-%d')
        ld = cal_module.monthrange(year, month)[1]
        pe = datetime(year, month, ld).strftime('%Y-%m-%d')
        cur.execute('''SELECT t.id,t.name,t.completed_date,p.name as proj,per.name as assignee
            FROM task t LEFT JOIN project p ON t.project_id=p.id LEFT JOIN person per ON t.assignee_id=per.id
            WHERE t.completed_date >= ? AND t.completed_date <= ? ORDER BY t.completed_date DESC''',
            (ps, pe))
        completed = [dict(r) for r in cur.fetchall()]
        cur.execute('SELECT COUNT(*) FROM task WHERE status != "cancelled"')
        total = cur.fetchone()[0]
        conn.close()
        return jsonify({'success': True, 'type': 'monthly', 'year': year, 'month': month,
            'period': f'{year}Y{month:02d}M', 'period_start': ps, 'period_end': pe,
            'summary': {'total_tasks': total, 'completed_total': len(completed)},
            'completed_tasks': completed})

    elif report_type == 'quarterly':
        year = int(request.args.get('year', datetime.now().year))
        quarter = int(request.args.get('quarter', (datetime.now().month - 1) // 3 + 1))
        qs = (quarter - 1) * 3 + 1
        ps = datetime(year, qs, 1).strftime('%Y-%m-%d')
        ld = cal_module.monthrange(year, quarter * 3)[1]
        pe = datetime(year, quarter * 3, ld).strftime('%Y-%m-%d')
        cur.execute('''SELECT t.id,t.name,t.completed_date,p.name as proj,per.name as assignee
            FROM task t LEFT JOIN project p ON t.project_id=p.id LEFT JOIN person per ON t.assignee_id=per.id
            WHERE t.completed_date >= ? AND t.completed_date <= ? ORDER BY t.completed_date DESC''',
            (ps, pe))
        completed = [dict(r) for r in cur.fetchall()]
        cur.execute('SELECT COUNT(*) FROM task WHERE status != "cancelled"')
        total = cur.fetchone()[0]
        conn.close()
        return jsonify({'success': True, 'type': 'quarterly', 'year': year, 'quarter': quarter,
            'period': f'{year}Q{quarter}', 'period_start': ps, 'period_end': pe,
            'summary': {'total_tasks': total, 'completed_total': len(completed)},
            'completed_tasks': completed})

    elif report_type == 'annual':
        year = int(request.args.get('year', datetime.now().year))
        ps = f'{year}-01-01'
        pe = f'{year}-12-31'
        cur.execute('''SELECT t.id,t.name,t.completed_date,p.name as proj,per.name as assignee
            FROM task t LEFT JOIN project p ON t.project_id=p.id LEFT JOIN person per ON t.assignee_id=per.id
            WHERE t.completed_date >= ? AND t.completed_date <= ? ORDER BY t.completed_date DESC''',
            (ps, pe))
        completed = [dict(r) for r in cur.fetchall()]
        cur.execute('SELECT COUNT(*) FROM task WHERE status != "cancelled"')
        total = cur.fetchone()[0]
        conn.close()
        return jsonify({'success': True, 'type': 'annual', 'year': year,
            'period': f'{year}', 'period_start': ps, 'period_end': pe,
            'summary': {'total_tasks': total, 'completed_total': len(completed)},
            'completed_tasks': completed})

    conn.close()
    return jsonify({'success': False, 'error': f'unsupported type: {report_type}'}), 400


# ========== Report Export API (PNG/PDF/HTML, auth required) ==========

@app.route('/api/report/export/from-html', methods=['POST'])
@check_auth
def export_report_from_html():
    """从前端提交的页面 HTML + CSS 渲染 PDF/PNG。
    用途：保证「页面展示」与「导出结果」使用同一份 DOM 与同一套 CSS，完全一致。
    Args: {html: str, format: 'pdf'|'png', title: str}
    """
    import tempfile
    import time as _time
    data = request.get_json(silent=True) or {}
    html_body = data.get('html')
    fmt = (data.get('format') or 'pdf').lower()
    title = (data.get('title') or 'report').replace('/', '_').replace('\\', '_')
    if not html_body:
        return jsonify({'error': 'html is required'}), 400
    if fmt not in ('pdf', 'png'):
        return jsonify({'error': f'unsupported format: {fmt}'}), 400

    stamp = f'{os.getpid()}_{int(_time.time()*1000)}'
    tmp_html = os.path.join(tempfile.gettempdir(), f'pm_fromhtml_{stamp}.html')
    output = os.path.join(tempfile.gettempdir(), f'pm_fromhtml_{stamp}.{"pdf" if fmt == "pdf" else "png"}')
    try:
        with open(tmp_html, 'w', encoding='utf-8') as f:
            f.write(html_body)

        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            browser = p.chromium.launch(args=['--no-sandbox', '--disable-setuid-sandbox'])
            ctx = browser.new_context(viewport={'width': 1200, 'height': 900})
            page = ctx.new_page()
            page.goto(f'file://{tmp_html}', wait_until='load')
            page.wait_for_timeout(1200)
            if fmt == 'pdf':
                page.pdf(path=output, format='A4', print_background=True,
                         prefer_css_page_size=True)
            else:
                # PNG 画布宽度与页面一致（body max-width 1000），避免两侧留白比例不同
                h = page.evaluate("document.body.scrollHeight")
                if h and h > 900:
                    page.set_viewport_size({'width': 1000, 'height': int(h)})
                    page.wait_for_timeout(300)
                page.screenshot(path=output, type='png', full_page=True)
            browser.close()

        mt = 'application/pdf' if fmt == 'pdf' else 'image/png'
        resp = send_file(output, mimetype=mt, as_attachment=True,
                         download_name=f'PM_{title}.{"pdf" if fmt == "pdf" else "png"}')
        # 延迟删除，避免 send_file 延迟打开文件导致 404
        resp.call_on_close(lambda: [os.unlink(f_) for f_ in (output, tmp_html)
                                    if os.path.exists(f_)])
        return resp
    except Exception as e:
        for f_ in (output, tmp_html):
            if os.path.exists(f_):
                try:
                    os.unlink(f_)
                except Exception:
                    pass
        app.logger.exception('from-html export failed')
        return jsonify({'error': f'export failed: {str(e)}'}), 500


@app.route('/api/report/export/image', methods=['GET'])
@check_auth
def export_report_image():
    """Export report as PNG/PDF/HTML image file
    Args: type=daily|weekly|monthly|quarterly|annual, format=png|pdf|html, date/y/m/q params
    """
    import calendar as cal_mod
    import tempfile
    report_type = request.args.get('type', 'daily')
    fmt = request.args.get('format', 'png')
    date_str = request.args.get('date', datetime.now().strftime('%Y-%m-%d'))

    # 白名单校验：未知 type 直接 400，避免静默产出一份空年报
    VALID_TYPES = {'daily', 'weekly', 'biweekly', 'monthly', 'quarterly', 'annual'}
    if report_type not in VALID_TYPES:
        return jsonify({'error': f'invalid report type: {report_type}',
                        'valid': sorted(VALID_TYPES)}), 400
    VALID_FORMATS = {'png', 'pdf', 'html'}
    if fmt not in VALID_FORMATS:
        return jsonify({'error': f'invalid format: {fmt}',
                        'valid': sorted(VALID_FORMATS)}), 400

    # Build HTML from inline template
    REPORT_CSS = """
    @page{size:A4;margin:10mm}
    *{margin:0;padding:0;box-sizing:border-box}
    body{font-family:'Noto Sans CJK SC','Noto Serif CJK SC','WenQuanYi Micro Hei',-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;padding:40px;background:#f5f5f5;margin:0}
    .report{max-width:900px;margin:0 auto;background:white;padding:30px 40px;border-radius:12px;box-shadow:0 2px 8px rgba(0,0,0,0.1)}
    .report,.card,.task-item,table{page-break-inside:avoid}
    h1{color:#1e3a6e;margin:0 0 8px;font-size:28px}
    h2{color:#666;font-size:16px;font-weight:normal;margin:0 0 20px}
    .stats{display:flex;gap:16px;flex-wrap:wrap;margin-bottom:28px}
    .card{background:#f8fafc;border:1px solid #e2e8f0;border-radius:10px;padding:16px 24px;min-width:120px;flex:1}
    .card .val{font-size:32px;font-weight:700;color:#1e3a6e}
    .card .lbl{font-size:13px;color:#888;margin-top:4px}
    .card.red .val{color:#ef4444}.card.orange .val{color:#f59e0b}.card.green .val{color:#22c55e}.card.blue .val{color:#3b82f6}
    h3{color:#333;font-size:16px;margin:24px 0 12px;border-bottom:2px solid #1e3a6e;padding-bottom:8px}
    .task-list{display:flex;flex-direction:column;gap:8px}
    .task-item{display:flex;align-items:center;gap:12px;padding:12px 16px;background:#f8fafc;border-radius:8px;border:1px solid #e2e8f0}
    .task-item .dot{flex-shrink:0;width:10px;height:10px;border-radius:50%;background:#f59e0b}
    .task-item .dot.high{background:#ef4444}.task-item .dot.low{background:#22c55e}
    .task-item .info{flex:1}
    .task-item .name{font-size:14px;color:#333;font-weight:500}
    .task-item .meta{font-size:12px;color:#888;margin-top:2px}
    .task-item .days{font-size:13px;font-weight:600;padding:2px 10px;border-radius:12px}
    .task-item .days.overdue{background:#fee2e2;color:#dc2626}
    .task-item .days.soon{background:#fef3c7;color:#d97706}
    table{width:100%;border-collapse:collapse;margin-top:8px}
    th{text-align:left;padding:10px 12px;background:#f1f5f9;color:#475569;font-size:13px;border-bottom:2px solid #e2e8f0}
    td{padding:10px 12px;border-bottom:1px solid #f1f5f9;font-size:13px;color:#333}
    footer{text-align:center;color:#aaa;font-size:12px;margin-top:32px;padding-top:16px;border-top:1px solid #f1f5f9}
    """

    # Build report HTML based on type    # ========== 统一报表模板（中文，与前端 report.html 视觉一致） ==========
    def _esc(v):
        return str(v if v is not None else '')

    def _rows(items, cols, empty='无'):
        """通用行渲染：cols = [(数据键, 表头), ...]"""
        if not items:
            return f'<tr><td colspan="{len(cols)}" style="color:#888;text-align:center">{empty}</td></tr>'
        out = []
        for t in items:
            tds = ''.join(f'<td>{_esc(t.get(k, ""))}</td>' for k, _ in cols)
            out.append(f'<tr>{tds}</tr>')
        return ''.join(out)

    TASK_COLS = [('name', '任务'), ('project_name', '项目'), ('assignee_name', '负责人'),
                 ('due_date', '截止'), ('progress', '进度')]

    def _task_section(title, items, cols=None, empty='无'):
        cols = cols or TASK_COLS
        if not items:
            return ''
        body = _rows(items, cols)
        return (f'<h3>{title} ({len(items)})</h3>'
                f'<table><thead><tr>' + ''.join(f'<th>{h}</th>' for _, h in cols) +
                f'</tr></thead><tbody>{body}</tbody></table>')

    def _stat_cards(items):
        """items = [(值, 标签, 颜色类), ...]"""
        return '<div class="stats">' + ''.join(
            f'<div class="card {c}"><div class="val">{_esc(v)}</div><div class="lbl">{_esc(l)}</div></div>'
            for v, l, c in items) + '</div>'

    def build_body(rt, data):
        data = data or {}
        summary = data.get('summary') or data.get('stats') or {}
        period = data.get('period') or data.get('date') or ''
        titles = {
            'daily': '📊 每日任务报告', 'weekly': '📊 周报', 'biweekly': '📊 双周报',
            'monthly': '📊 月报', 'quarterly': '📊 季度报', 'annual': '📊 年报',
        }
        h1 = titles.get(rt, '📊 报表')

        # ---- 统计卡片（各报表统一字段口径）----
        cards = []
        if rt == 'daily':
            cards = [
                (summary.get('total_tasks', 0), '总任务', ''),
                (summary.get('completed_tasks', 0), '已完成', 'green'),
                (summary.get('in_progress_tasks', 0), '进行中', 'blue'),
                (summary.get('overdue_tasks', 0), '已延期', 'red'),
                (summary.get('due_3days', 0), '3天内到期', 'orange'),
                (summary.get('due_week', 0), '一周内到期', 'purple'),
            ]
        elif rt == 'biweekly':
            cards = [
                (summary.get('total_new', 0), '两周新增', ''),
                (summary.get('total_completed', 0), '两周完成', 'green'),
                (summary.get('overdue_tasks', 0), '延期任务', 'red'),
                (summary.get('due_soon_tasks', 0), '即将到期', 'orange'),
                (summary.get('risk_tasks', 0), '风险预警', 'orange'),
                (summary.get('active_projects', 0), '活跃项目', 'blue'),
            ]
        else:
            cards = [
                (summary.get('completed_tasks', 0), '完成任务', 'green'),
                (summary.get('completed_projects', 0), '完成项目', 'green'),
                (summary.get('overdue_tasks', 0), '延期任务', 'red'),
                (summary.get('resolved_issues', 0), '解决问题', 'blue'),
                (summary.get('new_tasks', 0), '新增任务', ''),
                (summary.get('active_projects', 0), '活跃项目', 'blue'),
            ]

        parts = [f'<div class="report"><h1>{h1}</h1><h2>{_esc(period)}</h2>',
                 _stat_cards(cards)]

        # ---- 通用章节（缺失即省略，保证各报表结构一致）----
        parts.append(_task_section('🔴 延期任务', data.get('overdue_tasks')))
        parts.append(_task_section('🟡 即将到期任务', data.get('due_soon_tasks')))
        parts.append(_task_section('🟡 3天内到期任务', data.get('due_3days_tasks')))
        parts.append(_task_section('🔵 一周内到期任务', data.get('due_week_tasks')))

        if rt == 'biweekly':
            lw = data.get('last_week') or {}
            tw = data.get('this_week') or {}
            for label, blk in (('📅 上周', lw), ('📅 本周', tw)):
                bp = blk.get('period') or ''
                parts.append(f'<h3>{label} ({_esc(bp)})</h3>')
                parts.append(_task_section('📋 新增任务', blk.get('new_tasks')))
                parts.append(_task_section('✅ 完成任务', blk.get('completed_tasks'),
                                           [('name', '任务'), ('project_name', '项目'),
                                            ('assignee_name', '负责人'), ('completed_date', '完成日期')]))
        else:
            parts.append(_task_section('📋 新增任务', data.get('new_tasks')))
            parts.append(_task_section('✅ 完成任务', data.get('completed_tasks'),
                                       [('name', '任务'), ('project_name', '项目'),
                                        ('assignee_name', '负责人'), ('completed_date', '完成日期')]))

        # 风险任务
        risk = data.get('risk_tasks')
        if risk:
            parts.append(_task_section('⚠️ 风险预警', risk))

        # 人员工作量
        ps = data.get('person_stats') or data.get('person_workload')
        if ps:
            pcols = [('name', '人员'), ('total_tasks', '任务数'), ('overdue_count', '延期'),
                     ('high_risk_count', '高风险')]
            parts.append(f'<h3>👥 人员工作量 ({len(ps)})</h3><table><thead><tr>'
                         + ''.join(f'<th>{h}</th>' for _, h in pcols)
                         + f'</tr></thead><tbody>{_rows(ps, pcols)}</tbody></table>')

        # 项目进度 / 活跃项目
        projs = data.get('projects') or data.get('active_projects') or data.get('completed_projects')
        if projs:
            jcols = [('name', '项目'), ('progress', '进度'), ('owner_name', '负责人'),
                     ('total', '总数'), ('done', '已完成'), ('overdue', '延期')]
            jcols = [c for c in jcols if any(c[0] in p for p in projs)]
            parts.append(f'<h3>📊 项目进度 ({len(projs)})</h3><table><thead><tr>'
                         + ''.join(f'<th>{h}</th>' for _, h in jcols)
                         + f'</tr></thead><tbody>{_rows(projs, jcols)}</tbody></table>')

        parts.append('<footer>Generated by PM System</footer></div>')
        return ''.join(parts)


    # ========== 取数：复用已有 report 视图函数，保证与前端 API 单一数据源 ==========
    def _call_report(fn):
        """调用 report 视图函数并解析其 jsonify 结果。
        daily/weekly/biweekly 返回顶层字段；monthly/quarterly/annual 包在 report 里。"""
        resp = fn()
        try:
            payload = resp.get_json()
        except Exception:
            payload = json.loads(resp.get_data(as_text=True))
        rep = payload.get('report')
        if rep is None:
            rep = {k: v for k, v in payload.items() if k not in ('success', 'type')}
        return rep

    report_data = {}
    if report_type == 'daily':
        report_data = _call_report(get_daily_report)
    elif report_type == 'weekly':
        report_data = _call_report(get_weekly_report)
    elif report_type == 'biweekly':
        report_data = _call_report(get_biweekly_report)
    elif report_type == 'monthly':
        report_data = _call_report(get_monthly_report)
    elif report_type == 'quarterly':
        report_data = _call_report(get_quarterly_report)
    elif report_type == 'annual':
        report_data = _call_report(get_annual_report)

    body_html = build_body(report_type, report_data)
    html_content = f'<!DOCTYPE html><html><head><meta charset="UTF-8"/><title>{report_type} report</title><style>{REPORT_CSS}</style></head><body>{body_html}</body></html>'

    tmp_html = os.path.join(tempfile.gettempdir(), f'pm_{report_type}_{os.getpid()}.html')
    with open(tmp_html, 'w', encoding='utf-8') as f:
        f.write(html_content)

    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return jsonify({'error': 'Playwright not installed'}), 500

    # HTML 格式需要保留 tmp_html 供 send_file 读取，用标记而非 monkey-patch os.unlink
    keep_tmp = (fmt == 'html')

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(args=['--no-sandbox','--disable-setuid-sandbox'])
            ctx = browser.new_context(viewport={'width': 1200, 'height': 900})
            page = ctx.new_page()
            page.goto(f'file://{tmp_html}', wait_until='load')
            page.wait_for_timeout(1500)

            if fmt == 'html':
                output = tmp_html
                mt = 'text/html'
                fname = f'PM_{report_type}_{date_str}.html'
            elif fmt == 'pdf':
                output = os.path.join(tempfile.gettempdir(), f'pm_{report_type}_{date_str}.pdf')
                # prefer_css_page_size 配合 @page 规则，避免固定 margin 顶出空白页
                page.pdf(path=output, format='A4', print_background=True,
                         prefer_css_page_size=True)
                mt = 'application/pdf'
                fname = f'PM_{report_type}_{date_str}.pdf'
            else:
                output = os.path.join(tempfile.gettempdir(), f'pm_{report_type}_{date_str}.png')
                # 按实际内容高度调整视口，否则 full_page 在内容不足一屏时会留白
                content_h = page.evaluate("document.body.scrollHeight")
                if content_h and content_h > 900:
                    page.set_viewport_size({'width': 1200, 'height': int(content_h)})
                    page.wait_for_timeout(300)
                page.screenshot(path=output, type='png', full_page=True)
                mt = 'image/png'
                fname = f'PM_{report_type}_{date_str}.png'

            browser.close()
        resp = send_file(output, mimetype=mt, as_attachment=True, download_name=fname)
        if os.path.exists(output) and not keep_tmp:
            os.unlink(output)
        if not keep_tmp and os.path.exists(tmp_html):
            os.unlink(tmp_html)
        return resp
    except Exception as e:
        if os.path.exists(tmp_html) and not keep_tmp:
            os.unlink(tmp_html)
        return jsonify({'error': f'export failed: {str(e)}'}), 500


# ========== API Interface Directory ==========

API_CATS = [
    {'cat': 'Auth', 'desc': 'Authentication endpoints', 'auth': False,
     'endpoints': [
         {'m': 'POST', 'p': '/api/auth/login', 'd': 'Login', 'body': '{"username":"zhw","password":"changeme"}'},
         {'m': 'POST', 'p': '/api/auth/logout', 'd': 'Logout', 'auth': True},
         {'m': 'GET', 'p': '/api/auth/me', 'd': 'Current user info', 'auth': True},
     ]},
    {'cat': 'Tasks', 'desc': 'Task CRUD', 'auth': False,
     'endpoints': [
         {'m': 'GET', 'p': '/api/tasks', 'd': 'List tasks (?status=&project_id=&assignee_id=)'},
         {'m': 'POST', 'p': '/api/tasks', 'd': 'Create task', 'body': '{"Name":"","project_id":1}', 'auth': True},
         {'m': 'GET', 'p': '/api/tasks/<id>', 'd': 'Task detail'},
         {'m': 'PUT', 'p': '/api/tasks/<id>', 'd': 'Update task', 'body': '{"status":"completed","due_date":"2026-10-20"}', 'auth': True},
         {'m': 'DELETE', 'p': '/api/tasks/<id>', 'd': 'Delete task', 'auth': True},
     ]},
    {'cat': 'Reports - JSON Data (no auth, for AI)', 'desc': 'Structured JSON report data', 'auth': False,
     'endpoints': [
         {'m': 'GET', 'p': '/api/report/data?type=daily', 'd': 'Daily report JSON'},
         {'m': 'GET', 'p': '/api/report/data?type=weekly', 'd': 'Weekly report JSON'},
         {'m': 'GET', 'p': '/api/report/data?type=monthly', 'd': 'Monthly report JSON (?year=&month=)'},
         {'m': 'GET', 'p': '/api/report/data?type=quarterly', 'd': 'Quarterly report JSON (?year=&quarter=)'},
         {'m': 'GET', 'p': '/api/report/data?type=annual', 'd': 'Annual report JSON (?year=)'},
     ]},
    {'cat': 'Reports - Export (PNG/PDF/HTML, auth required)', 'desc': 'Visual report file export', 'auth': True,
     'endpoints': [
         {'m': 'GET', 'p': '/api/report/export/image?type=daily&format=png', 'd': 'Daily PNG'},
         {'m': 'GET', 'p': '/api/report/export/image?type=daily&format=pdf', 'd': 'Daily PDF'},
         {'m': 'GET', 'p': '/api/report/export/image?type=daily&format=html', 'd': 'Daily HTML'},
         {'m': 'GET', 'p': '/api/report/export/image?type=weekly&format=png', 'd': 'Weekly PNG'},
         {'m': 'GET', 'p': '/api/report/export/image?type=weekly&format=pdf', 'd': 'Weekly PDF'},
         {'m': 'GET', 'p': '/api/report/export/image?type=weekly&format=html', 'd': 'Weekly HTML'},
         {'m': 'GET', 'p': '/api/report/export/image?type=biweekly&format=png', 'd': 'Biweekly PNG'},
         {'m': 'GET', 'p': '/api/report/export/image?type=biweekly&format=pdf', 'd': 'Biweekly PDF'},
         {'m': 'GET', 'p': '/api/report/export/image?type=biweekly&format=html', 'd': 'Biweekly HTML'},
         {'m': 'GET', 'p': '/api/report/export/image?type=monthly&format=png', 'd': 'Monthly PNG'},
         {'m': 'GET', 'p': '/api/report/export/image?type=monthly&format=pdf', 'd': 'Monthly PDF'},
         {'m': 'GET', 'p': '/api/report/export/image?type=monthly&format=html', 'd': 'Monthly HTML'},
         {'m': 'GET', 'p': '/api/report/export/image?type=quarterly&format=png', 'd': 'Quarterly PNG'},
         {'m': 'GET', 'p': '/api/report/export/image?type=quarterly&format=pdf', 'd': 'Quarterly PDF'},
         {'m': 'GET', 'p': '/api/report/export/image?type=quarterly&format=html', 'd': 'Quarterly HTML'},
         {'m': 'GET', 'p': '/api/report/export/image?type=annual&format=png', 'd': 'Annual PNG'},
         {'m': 'GET', 'p': '/api/report/export/image?type=annual&format=pdf', 'd': 'Annual PDF'},
         {'m': 'GET', 'p': '/api/report/export/image?type=annual&format=html', 'd': 'Annual HTML'},
     ]},
    {'cat': 'API Directory', 'desc': 'This API directory', 'auth': False,
     'endpoints': [
         {'m': 'GET', 'p': '/api/apis', 'd': 'API directory (JSON)'},
         {'m': 'GET', 'p': '/api/apis.html', 'd': 'API directory (HTML page)'},
     ]},
]

@app.route('/api/apis', methods=['GET'])
def api_directory_json():
    """PM System API Directory - JSON format"""
    total = sum(len(c['endpoints']) for c in API_CATS)
    return jsonify({'success': True, 'total': total, 'categories': API_CATS})

@app.route('/api/apis.html', methods=['GET'])
def api_directory_page():
    """PM System API Directory - HTML page"""
    cats_html = ''
    for cat in API_CATS:
        eps = ''
        for ep in cat['endpoints']:
            mc = {'GET': '#3b82f6', 'POST': '#22c55e', 'PUT': '#f59e0b', 'DELETE': '#ef4444'}.get(ep['m'], '#888')
            auth_b = '<span style="background:#ef4444;padding:1px 6px;border-radius:3px;font-size:11px;color:white">AUTH</span>' if ep.get('auth') else '<span style="background:#22c55e;padding:1px 6px;border-radius:3px;font-size:11px;color:white">NO AUTH</span>'
            body_b = f'<div style="margin-top:4px;font-size:12px;color:#60a5fa">body: <code>{ep.get("body","")}</code></div>' if ep.get('body') else ''
            eps += f'''<div style="background:#0f172a;border:1px solid #1e293b;border-radius:10px;padding:14px 16px;margin-bottom:10px">
                <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
                    <span style="background:{mc};padding:2px 8px;border-radius:4px;color:white;font-weight:700;font-size:12px">{ep["m"]}</span>
                    <code style="color:#e2e8f0;font-size:14px">{ep["p"]}</code>
                    {auth_b}
                </div>
                <div style="margin-top:6px;font-size:13px;color:#94a3b8">{ep["d"]}</div>
                {body_b}
            </div>'''
        cats_html += f'<div style="margin-bottom:28px"><h2 style="color:#60a5fa;font-size:18px;margin:0 0 12px;padding-bottom:8px;border-bottom:1px solid #1e293b">{cat["cat"]}</h2><p style="color:#64748b;font-size:13px;margin:0 0 14px">{cat["desc"]}</p>{eps}</div>'

    auth_note = '<p style="color:#f59e0b;background:#1e293b;padding:12px 16px;border-radius:8px;margin-bottom:16px">Auth: Bearer token from POST /api/auth/login. Header: <code>Authorization: Bearer &lt;token&gt;</code></p>'
    html = f'''<!DOCTYPE html><html lang="en"><head><meta charset="UTF-8"/><title>PM System API Directory</title>
    <style>*{{margin:0;padding:0;box-sizing:border-box}}body{{font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;background:#0a0e1a;color:#e2e8f0;padding:40px}}h1{{color:#fff;font-size:26px;margin-bottom:8px}}.sub{{color:#64748b;font-size:14px;margin-bottom:24px}}.container{{max-width:900px;margin:0 auto}}code{{font-family:'Courier New',monospace}}</style></head>
    <body><div class="container"><h1>PM System API Directory</h1><p class="sub">Total {sum(len(c["endpoints"]) for c in API_CATS)} endpoints</p>{auth_note}{cats_html}</div></body></html>'''
    return html, 200, {'Content-Type': 'text/html; charset=utf-8'}


# ========== 附件管理 ==========

UPLOAD_DIR = os.environ.get('PM_UPLOAD_DIR', os.path.join(os.path.dirname(os.path.abspath(__file__)), 'data', 'attachments'))
os.makedirs(UPLOAD_DIR, exist_ok=True)

def init_attachment_table():
    """初始化附件表"""
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS attachment (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            entity_type TEXT NOT NULL,
            entity_id INTEGER NOT NULL,
            filename TEXT NOT NULL,
            original_name TEXT NOT NULL,
            file_size INTEGER,
            file_type TEXT,
            uploader_id INTEGER,
            uploader_name TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')
    conn.commit()
    conn.close()

@app.route('/api/attachments', methods=['GET'])
def get_attachments():
    """获取附件列表"""
    entity_type = request.args.get('entity_type', '')
    entity_id = request.args.get('entity_id', '')
    
    conn = get_db()
    cursor = conn.cursor()
    
    if entity_type and entity_id:
        cursor.execute('''
            SELECT * FROM attachment 
            WHERE entity_type = ? AND entity_id = ?
            ORDER BY created_at DESC
        ''', (entity_type, int(entity_id)))
        attachments = [dict(row) for row in cursor.fetchall()]
    else:
        attachments = []
    
    conn.close()
    return jsonify({'success': True, 'attachments': attachments})

@app.route('/api/attachments/upload', methods=['POST'])
def upload_attachment():
    """上传附件"""
    entity_type = request.form.get('entity_type')
    entity_id = request.form.get('entity_id')
    uploader_name = request.form.get('uploader_name', '匿名')
    
    if not entity_type or not entity_id:
        return jsonify({'success': False, 'error': '缺少关联对象信息'}), 400
    
    if 'file' not in request.files:
        return jsonify({'success': False, 'error': '未选择文件'}), 400
    
    file = request.files['file']
    if file.filename == '':
        return jsonify({'success': False, 'error': '未选择文件'}), 400
    
    # 保存文件
    import uuid
    ext = os.path.splitext(file.filename)[1]
    filename = f"{uuid.uuid4().hex}{ext}"
    filepath = os.path.join(UPLOAD_DIR, filename)
    file.save(filepath)
    
    # 记录到数据库
    file_size = os.path.getsize(filepath)
    
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute('''
        INSERT INTO attachment (entity_type, entity_id, filename, original_name, file_size, file_type, uploader_name)
        VALUES (?, ?, ?, ?, ?, ?, ?)
    ''', (entity_type, int(entity_id), filename, file.filename, file_size, ext, uploader_name))
    attachment_id = cursor.lastrowid
    conn.commit()
    conn.close()
    
    # 添加日志
    add_log(entity_type, int(entity_id), 'attachment_added', None, file.filename, None, uploader_name)
    
    return jsonify({
        'success': True,
        'attachment': {
            'id': attachment_id,
            'filename': filename,
            'original_name': file.filename,
            'file_size': file_size
        }
    })

@app.route('/api/attachments/<int:attachment_id>/download', methods=['GET'])
def download_attachment(attachment_id):
    """下载附件"""
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute('SELECT * FROM attachment WHERE id = ?', (attachment_id,))
    row = cursor.fetchone()
    conn.close()
    
    if not row:
        return jsonify({'success': False, 'error': '附件不存在'}), 404
    
    filepath = os.path.join(UPLOAD_DIR, row['filename'])
    if not os.path.exists(filepath):
        return jsonify({'success': False, 'error': '文件不存在'}), 404
    
    return send_file(filepath, as_attachment=True, download_name=row['original_name'])

@app.route('/api/attachments/<int:attachment_id>', methods=['DELETE'])
def delete_attachment(attachment_id):
    """删除附件"""
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute('SELECT * FROM attachment WHERE id = ?', (attachment_id,))
    row = cursor.fetchone()
    
    if row:
        # 删除文件
        filepath = os.path.join(UPLOAD_DIR, row['filename'])
        if os.path.exists(filepath):
            os.remove(filepath)
        
        # 删除记录
        cursor.execute('DELETE FROM attachment WHERE id = ?', (attachment_id,))
        conn.commit()
    
    conn.close()
    return jsonify({'success': True, 'deleted': True})

# 初始化附件表
init_attachment_table()

# ========== 通知管理 ==========
def init_notification_table():
    """初始化通知表"""
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS notification (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                type TEXT NOT NULL DEFAULT 'info',
                title TEXT NOT NULL,
                content TEXT,
                entity_type TEXT,
                entity_id INTEGER,
                is_read INTEGER DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        ''')
        conn.commit()

init_notification_table()

def create_notification(user_id, ntype, title, content=None, entity_type=None, entity_id=None):
    """创建通知"""
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute('''
            INSERT INTO notification (user_id, type, title, content, entity_type, entity_id)
            VALUES (?, ?, ?, ?, ?, ?)
        ''', (user_id, ntype, title, content, entity_type, entity_id))
        conn.commit()
        return cursor.lastrowid

@app.route('/api/notifications', methods=['GET'])
@check_auth
def get_notifications():
    """获取当前用户的通知"""
    user = request.current_user
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute('SELECT * FROM notification WHERE user_id = ? ORDER BY created_at DESC LIMIT 50', (user.get('person_id'),))
        notifications = [dict(row) for row in cursor.fetchall()]
        unread = sum(1 for n in notifications if not n['is_read'])
    return jsonify({'success': True, 'notifications': notifications, 'unread_count': unread})

@app.route('/api/notifications/<int:nid>/read', methods=['POST'])
@check_auth
def mark_notification_read(nid):
    """标记通知为已读"""
    user = request.current_user
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute('UPDATE notification SET is_read = 1 WHERE id = ? AND user_id = ?', (nid, user.get('person_id')))
        conn.commit()
    return jsonify({'success': True})

@app.route('/api/notifications/read-all', methods=['POST'])
@check_auth
def mark_all_notifications_read():
    """标记所有通知为已读"""
    user = request.current_user
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute('UPDATE notification SET is_read = 1 WHERE user_id = ? AND is_read = 0', (user.get('person_id'),))
        conn.commit()
    return jsonify({'success': True, 'updated': cursor.rowcount})

@app.route('/api/notifications/<int:nid>', methods=['DELETE'])
@check_auth
def delete_notification(nid):
    """删除通知"""
    user = request.current_user
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute('DELETE FROM notification WHERE id = ? AND user_id = ?', (nid, user.get('person_id')))
        conn.commit()
    return jsonify({'success': True})

# ========== 初始化新表 ==========

init_log_table()
init_comment_table()
init_template_table()

# ========== 健康检查 ==========

@app.route('/api/health', methods=['GET'])
def health_check():
    """健康检查"""
    return jsonify({'status': 'ok', 'service': 'pm-system', 'port': 5236})

# ========== 数据导入导出 ==========
import csv
from openpyxl import Workbook, load_workbook

@app.route('/api/export/tasks', methods=['GET'])
@check_auth
def export_tasks():
    """导出任务为Excel"""
    user = request.current_user
    conn = get_db()
    cursor = conn.cursor()
    
    if user.get('role') == 'admin':
        cursor.execute('''SELECT t.id, t.name, p.name as project, ph.name as phase, 
            per.name as assignee, t.priority, t.status, t.progress, t.due_date, t.description
            FROM task t LEFT JOIN project p ON t.project_id=p.id 
            LEFT JOIN phase ph ON t.phase_id=ph.id
            LEFT JOIN person per ON t.assignee_id=per.id
            ORDER BY t.id''')
    else:
        project_ids = get_user_project_ids(user.get('person_id'))
        if not project_ids:
            conn.close()
            return jsonify({'success': True, 'message': '无数据'})
        placeholders = ','.join(['?'] * len(project_ids))
        cursor.execute(f'''SELECT t.id, t.name, p.name as project, ph.name as phase,
            per.name as assignee, t.priority, t.status, t.progress, t.due_date, t.description
            FROM task t LEFT JOIN project p ON t.project_id=p.id
            LEFT JOIN phase ph ON t.phase_id=ph.id
            LEFT JOIN person per ON t.assignee_id=per.id
            WHERE t.project_id IN ({placeholders})
            ORDER BY t.id''', project_ids)
    
    tasks = [dict(row) for row in cursor.fetchall()]
    conn.close()
    
    wb = Workbook()
    ws = wb.active
    ws.title = '任务列表'
    headers = ['ID', '任务名称', '项目', '阶段', '负责人', '优先级', '状态', '进度%', '截止日期', '描述']
    ws.append(headers)
    
    status_map = {'pending': '待处理', 'in_progress': '进行中', 'completed': '已完成', 'cancelled': '已中止'}
    priority_map = {'high': '高', 'medium': '中', 'low': '低'}
    
    for t in tasks:
        ws.append([t['id'], t['name'], t['project'] or '', t['phase'] or '', t['assignee'] or '',
                   priority_map.get(t['priority'], t['priority']), status_map.get(t['status'], t['status']),
                   t['progress'] or 0, t['due_date'] or '', t['description'] or ''])
    
    output = io.BytesIO()
    wb.save(output)
    output.seek(0)
    
    return send_file(output, as_attachment=True, download_name=f'tasks_export_{datetime.now().strftime("%Y%m%d")}.xlsx',
                     mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')

@app.route('/api/export/persons', methods=['GET'])
@check_auth
@require_admin
def export_persons():
    """导出人员为Excel"""
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute('SELECT id, name, line, position, phone, email, status FROM person ORDER BY id')
    persons = [dict(row) for row in cursor.fetchall()]
    conn.close()
    
    wb = Workbook()
    ws = wb.active
    ws.title = '人员列表'
    ws.append(['ID', '姓名', '条线', '职位', '电话', '邮箱', '状态'])
    for p in persons:
        ws.append([p['id'], p['name'], p['line'] or '', p['position'] or '', p['phone'] or '', p['email'] or '', p['status'] or ''])
    
    output = io.BytesIO()
    wb.save(output)
    output.seek(0)
    return send_file(output, as_attachment=True, download_name=f'persons_export_{datetime.now().strftime("%Y%m%d")}.xlsx',
                     mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')

@app.route('/api/import/tasks', methods=['POST'])
@check_auth
@require_admin
def import_tasks():
    """从Excel/CSV导入任务"""
    if 'file' not in request.files:
        return jsonify({'success': False, 'error': '请上传文件'}), 400
    
    file = request.files['file']
    if not file.filename:
        return jsonify({'success': False, 'error': '文件名为空'}), 400
    
    conn = get_db()
    cursor = conn.cursor()
    imported = 0
    errors = []
    
    try:
        if file.filename.endswith('.xlsx'):
            wb = load_workbook(file)
            ws = wb.active
            rows = list(ws.iter_rows(min_row=2, values_only=True))
        elif file.filename.endswith('.csv'):
            content = file.read().decode('utf-8')
            rows = list(csv.reader(content.splitlines()))
            rows = rows[1:]  # 跳过表头
        else:
            return jsonify({'success': False, 'error': '仅支持xlsx和csv格式'}), 400
        
        for i, row in enumerate(rows, 2):
            try:
                if not row or not row[1]: continue  # 跳过空行
                name = str(row[1]).strip()
                if not name: continue
                
                # 查找项目
                project_id = None
                if len(row) > 2 and row[2]:
                    cursor.execute('SELECT id FROM project WHERE name = ?', (str(row[2]).strip(),))
                    proj = cursor.fetchone()
                    if proj: project_id = proj['id']
                
                # 查找负责人
                assignee_id = None
                if len(row) > 4 and row[4]:
                    cursor.execute('SELECT id FROM person WHERE name = ?', (str(row[4]).strip(),))
                    person = cursor.fetchone()
                    if person: assignee_id = person['id']
                
                # 优先级映射
                priority = 'medium'
                if len(row) > 5 and row[5]:
                    p = str(row[5]).strip()
                    if p in ('高', 'high', 'H'): priority = 'high'
                    elif p in ('低', 'low', 'L'): priority = 'low'
                
                # 状态映射
                status = 'pending'
                if len(row) > 6 and row[6]:
                    s = str(row[6]).strip()
                    if s in ('进行中', 'in_progress'): status = 'in_progress'
                    elif s in ('已完成', 'completed'): status = 'completed'
                
                progress = 0
                if len(row) > 7 and row[7]:
                    try: progress = int(float(row[7]))
                    except: pass
                
                due_date = None
                if len(row) > 8 and row[8]:
                    due_date = str(row[8]).strip() or None
                
                cursor.execute('''INSERT INTO task (project_id, name, priority, status, progress, due_date, start_date, assignee_id)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)''', (project_id, name, priority, status, progress, due_date, None, assignee_id))
                imported += 1
            except Exception as e:
                errors.append(f'第{i}行: {str(e)}')
        
        conn.commit()
    finally:
        conn.close()
    
    return jsonify({'success': True, 'imported': imported, 'errors': errors})

# ========== PDF导出 ==========

import io
from reportlab.lib.pagesizes import A4
from reportlab.lib.units import cm
from reportlab.lib.colors import HexColor, black, white, gray
from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer, PageBreak
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont

# 注册中文字体
FONT_NAME = 'Helvetica'
try:
    # 尝试加载Noto CJK字体（使用subfontIndex）
    pdfmetrics.registerFont(TTFont('NotoSansCJK', '/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc', subfontIndex=0))
    FONT_NAME = 'NotoSansCJK'
    print(f"PDF字体加载成功: {FONT_NAME}")
except Exception as e:
    print(f"Noto字体加载失败: {e}")
    try:
        # 后备：使用arphic uming字体
        pdfmetrics.registerFont(TTFont('ARPLUMing', '/usr/share/fonts/truetype/arphic/uming.ttc', subfontIndex=0))
        FONT_NAME = 'ARPLUMing'
        print(f"PDF字体加载成功(后备): {FONT_NAME}")
    except Exception as e2:
        print(f"字体注册全部失败: {e2}")
        FONT_NAME = 'Helvetica'

# PDF风格样式定义（V3版本 - 专业美观）
PDF_STYLES = {
    1: '极简白底表',
    2: '企业蓝报告',
    3: '进度追踪表',
    4: '任务清单式',
    5: '时间轴式',
}

def create_pdf_style1(tasks, project_name, styles, landscape=False):
    """风格1：极简黑白表 - 纯黑白配色，自适应行高显示完整内容"""
    story = []
    status_map = {'pending': '待处理', 'in_progress': '进行中', 'completed': '已完成', 'cancelled': '已中止'}
    
    # 主标题 - 项目名称（醒目）
    title_style = ParagraphStyle('Title', fontName=FONT_NAME, fontSize=18, textColor=black, alignment=1, spaceAfter=6, leading=22)
    story.append(Paragraph(f"<b>{project_name or '任务清单'}</b>", title_style))
    
    # 分隔线
    story.append(Spacer(1, 4))
    
    date_style = ParagraphStyle('Date', fontName=FONT_NAME, fontSize=9, textColor=black, alignment=1, spaceAfter=10)
    story.append(Paragraph(datetime.now().strftime('%Y年%m月%d日'), date_style))
    
    total = len(tasks)
    completed = sum(1 for t in tasks if t.get('status') == 'completed')
    pending = sum(1 for t in tasks if t.get('status') == 'pending')
    in_progress = sum(1 for t in tasks if t.get('status') == 'in_progress')
    
    stats_style = ParagraphStyle('Stats', fontName=FONT_NAME, fontSize=9, textColor=black, alignment=1, spaceAfter=15)
    story.append(Paragraph(f"共 {total} 项 | 完成 {completed} | 进行中 {in_progress} | 待办 {pending}", stats_style))
    
    # 列宽：自适应行高模式，完成情况列足够宽以自动换行
    # 纵向A4约470pt可用宽度，横向约800pt
    if landscape:
        # 横向：完成任务列宽大，可自动换行显示完整内容
        col_widths = [25, 130, 50, 30, 350, 45, 70]
    else:
        # 纵向：压缩其他列，完成情况列足够宽换行
        col_widths = [20, 70, 35, 25, 230, 40, 60]
    
    header_style = ParagraphStyle('Header', fontName=FONT_NAME, fontSize=9, textColor=white, alignment=1)
    header_row = [
        Paragraph('#', header_style),
        Paragraph('任务名称', header_style),
        Paragraph('负责人', header_style),
        Paragraph('进度', header_style),
        Paragraph('完成情况', header_style),
        Paragraph('状态', header_style),
        Paragraph('截止日期', header_style)
    ]
    table_data = [header_row]
    
    # 内容单元格样式 - leading控制换行间距
    cell_style = ParagraphStyle('Cell', fontName=FONT_NAME, fontSize=8, textColor=black, leading=12)
    
    for i, t in enumerate(tasks, 1):
        task_name = (t.get('name', '') or '未命名')
        owner = (t.get('assignee_name') or '-')[:8]
        progress = f"{t.get('progress', 0)}%"
        # 完成情况：优先显示notes（进度备注），其次description（任务描述），合并显示
        # 不截断，让Paragraph自动换行
        notes = (t.get('notes') or '').strip()
        desc_raw = (t.get('description') or '').strip()
        if notes and desc_raw:
            completion = f"{notes} | {desc_raw}"
        elif notes:
            completion = notes
        else:
            completion = desc_raw
        # 不截断，完整显示
        status = status_map.get(t.get('status'), '未知')
        due = (t.get('due_date') or '—')[:10]
        
        row = [
            Paragraph(str(i), cell_style),
            Paragraph(task_name, cell_style),  # 任务名称完整显示
            Paragraph(owner, cell_style),
            Paragraph(progress, cell_style),
            Paragraph(completion if completion else '—', cell_style),  # 完成情况完整显示，自动换行
            Paragraph(status, cell_style),
            Paragraph(due, cell_style)
        ]
        table_data.append(row)
    
    task_table = Table(table_data, colWidths=col_widths, repeatRows=1)
    task_table.setStyle(TableStyle([
        ('FONTNAME', (0,0), (-1,-1), FONT_NAME),
        ('BACKGROUND', (0,0), (-1,0), black),
        ('TEXTCOLOR', (0,0), (-1,0), white),
        ('TEXTCOLOR', (0,1), (-1,-1), black),
        ('ALIGN', (0,0), (-1,-1), 'CENTER'),
        ('ALIGN', (1,1), (1,-1), 'LEFT'),
        ('ALIGN', (4,1), (4,-1), 'LEFT'),
        ('VALIGN', (0,0), (-1,-1), 'MIDDLE'),
        ('BOX', (0,0), (-1,-1), 1.5, black),        # 外框加粗
        ('INNERGRID', (0,0), (-1,-1), 0.8, black),  # 内格加粗
        ('TOPPADDING', (0,0), (-1,-1), 6),
        ('BOTTOMPADDING', (0,0), (-1,-1), 6),
        ('LEFTPADDING', (1,1), (1,-1), 4),
        ('LEFTPADDING', (4,1), (4,-1), 4),
    ]))
    story.append(task_table)
    
    # 任务统计
    footer_style = ParagraphStyle('Footer', fontName=FONT_NAME, fontSize=8, textColor=black, alignment=1, spaceBefore=15)
    story.append(Paragraph(f"— 共 {total} 项任务 —", footer_style))
    
    # 落款：日期 + 部门名称
    story.append(Spacer(1, 25))
    signature_style = ParagraphStyle('Signature', fontName=FONT_NAME, fontSize=10, textColor=black, alignment=2)
    story.append(Paragraph(datetime.now().strftime('%Y年%m月%d日'), signature_style))
    story.append(Spacer(1, 4))
    dept_style = ParagraphStyle('Dept', fontName=FONT_NAME, fontSize=10, textColor=black, alignment=2)
    story.append(Paragraph("XX公司·数据智能", dept_style))
    
    return story


def create_pdf_style2(tasks, project_name, styles, landscape=False):
    """风格2：企业蓝报告 - 带完成情况列"""
    story = []
    status_map = {'pending': '待处理', 'in_progress': '进行中', 'completed': '已完成', 'cancelled': '已中止'}
    
    # 主标题区 - 项目名称（蓝色背景框，字号加大）
    width_total = 595 if landscape else 440
    title_data = [[Paragraph(f"<b>{project_name or '项目任务报告'}</b>", 
        ParagraphStyle('T', fontName=FONT_NAME, fontSize=18, textColor=white, alignment=1))]]
    title_table = Table(title_data, colWidths=[width_total])
    title_table.setStyle(TableStyle([
        ('BACKGROUND', (0,0), (0,0), HexColor('#1565C0')),
        ('TOPPADDING', (0,0), (0,0), 14),
        ('BOTTOMPADDING', (0,0), (0,0), 14),
    ]))
    story.append(title_table)
    story.append(Spacer(1, 10))
    
    total = len(tasks)
    completed = sum(1 for t in tasks if t.get('status') == 'completed')
    in_progress = sum(1 for t in tasks if t.get('status') == 'in_progress')
    pending = sum(1 for t in tasks if t.get('status') == 'pending')
    avg_progress = sum(t.get('progress', 0) for t in tasks) / total if total > 0 else 0
    
    # 统计卡片
    stat_w = width_total / 5
    stats_data = [
        [Paragraph(f"<b>{total}</b>", ParagraphStyle('SN', fontName=FONT_NAME, fontSize=14, textColor=HexColor('#1565C0'), alignment=1)),
         Paragraph(f"<b>{completed}</b>", ParagraphStyle('SN', fontName=FONT_NAME, fontSize=14, textColor=HexColor('#2E7D32'), alignment=1)),
         Paragraph(f"<b>{in_progress}</b>", ParagraphStyle('SN', fontName=FONT_NAME, fontSize=14, textColor=HexColor('#F57C00'), alignment=1)),
         Paragraph(f"<b>{pending}</b>", ParagraphStyle('SN', fontName=FONT_NAME, fontSize=14, textColor=gray, alignment=1)),
         Paragraph(f"<b>{avg_progress:.0f}%</b>", ParagraphStyle('SN', fontName=FONT_NAME, fontSize=14, textColor=HexColor('#1565C0'), alignment=1))],
        [Paragraph('总任务', ParagraphStyle('SL', fontName=FONT_NAME, fontSize=8, textColor=gray, alignment=1)),
         Paragraph('已完成', ParagraphStyle('SL', fontName=FONT_NAME, fontSize=8, textColor=gray, alignment=1)),
         Paragraph('进行中', ParagraphStyle('SL', fontName=FONT_NAME, fontSize=8, textColor=gray, alignment=1)),
         Paragraph('待处理', ParagraphStyle('SL', fontName=FONT_NAME, fontSize=8, textColor=gray, alignment=1)),
         Paragraph('平均进度', ParagraphStyle('SL', fontName=FONT_NAME, fontSize=8, textColor=gray, alignment=1))]
    ]
    stats_table = Table(stats_data, colWidths=[stat_w]*5)
    stats_table.setStyle(TableStyle([
        ('BACKGROUND', (0,0), (-1,-1), HexColor('#E3F2FD')),
        ('TOPPADDING', (0,0), (0,0), 10),
        ('BOTTOMPADDING', (0,0), (0,0), 4),
        ('TOPPADDING', (0,1), (0,1), 4),
        ('BOTTOMPADDING', (0,1), (0,1), 8),
    ]))
    story.append(stats_table)
    story.append(Spacer(1, 15))
    
    date_style = ParagraphStyle('D', fontName=FONT_NAME, fontSize=9, textColor=gray, alignment=2)
    story.append(Paragraph(f"报告日期：{datetime.now().strftime('%Y-%m-%d')}", date_style))
    story.append(Spacer(1, 10))
    
    # 表格列宽：自适应行高，内容自动换行完整显示
    if landscape:
        col_widths = [25, 120, 50, 30, 350, 45, 80]
    else:
        col_widths = [20, 65, 35, 25, 220, 40, 75]
    
    header_style = ParagraphStyle('H', fontName=FONT_NAME, fontSize=9, textColor=white, alignment=1)
    header_row = [
        Paragraph('#', header_style),
        Paragraph('任务名称', header_style),
        Paragraph('负责人', header_style),
        Paragraph('进度', header_style),
        Paragraph('完成情况', header_style),
        Paragraph('状态', header_style),
        Paragraph('截止日期', header_style)
    ]
    table_data = [header_row]
    
    cell_style = ParagraphStyle('C', fontName=FONT_NAME, fontSize=8, textColor=HexColor('#333'), leading=12)
    
    for i, t in enumerate(tasks, 1):
        task_name = (t.get('name', '') or '未命名')
        owner = (t.get('assignee_name') or '-')[:8]
        progress = f"{t.get('progress', 0)}%"
        # 完成情况：不截断，完整显示自动换行
        notes = (t.get('notes') or '').strip()
        desc_raw = (t.get('description') or '').strip()
        if notes and desc_raw:
            completion = f"{notes} | {desc_raw}"
        elif notes:
            completion = notes
        else:
            completion = desc_raw
        # 不截断
        status = status_map.get(t.get('status'), '未知')
        due = (t.get('due_date') or '—')[:10]
        
        row = [
            Paragraph(str(i), cell_style),
            Paragraph(task_name, cell_style),
            Paragraph(owner, cell_style),
            Paragraph(progress, cell_style),
            Paragraph(completion if completion else '—', cell_style),
            Paragraph(status, cell_style),
            Paragraph(due, cell_style)
        ]
        table_data.append(row)
    
    task_table = Table(table_data, colWidths=col_widths, repeatRows=1)
    task_table.setStyle(TableStyle([
        ('FONTNAME', (0,0), (-1,-1), FONT_NAME),
        ('BACKGROUND', (0,0), (-1,0), HexColor('#1565C0')),
        ('TEXTCOLOR', (0,0), (-1,0), white),
        ('ALIGN', (0,0), (-1,-1), 'CENTER'),
        ('ALIGN', (1,1), (1,-1), 'LEFT'),
        ('ALIGN', (4,1), (4,-1), 'LEFT'),
        ('VALIGN', (0,0), (-1,-1), 'MIDDLE'),
        ('GRID', (0,0), (-1,-1), 0.5, HexColor('#90CAF9')),
        ('TOPPADDING', (0,0), (-1,-1), 5),
        ('BOTTOMPADDING', (0,0), (-1,-1), 5),
        ('LEFTPADDING', (1,1), (1,-1), 4),
        ('LEFTPADDING', (4,1), (4,-1), 4),
    ]))
    story.append(task_table)
    
    # 落款：日期 + 部门名称
    story.append(Spacer(1, 25))
    signature_style = ParagraphStyle('Signature', fontName=FONT_NAME, fontSize=10, textColor=HexColor('#333'), alignment=2)
    story.append(Paragraph(datetime.now().strftime('%Y年%m月%d日'), signature_style))
    story.append(Spacer(1, 4))
    dept_style = ParagraphStyle('Dept', fontName=FONT_NAME, fontSize=10, textColor=HexColor('#1565C0'), alignment=2)
    story.append(Paragraph("XX公司·数据智能", dept_style))
    
    return story


def create_pdf_style3(tasks, project_name, styles, landscape=False):
    """风格3：进度追踪表 - 进度条可视化，含完成情况"""
    story = []
    status_map = {'pending': '待处理', 'in_progress': '进行中', 'completed': '已完成', 'cancelled': '已中止'}
    
    # 主标题 - 项目名称（醒目）
    title_style = ParagraphStyle('T', fontName=FONT_NAME, fontSize=18, textColor=HexColor('#333'), spaceAfter=6, leading=22)
    story.append(Paragraph(f"<b>📊 {project_name or '项目进度追踪'}</b>", title_style))
    
    story.append(Spacer(1, 4))
    
    date_style = ParagraphStyle('D', fontName=FONT_NAME, fontSize=9, textColor=gray, spaceAfter=12)
    story.append(Paragraph(datetime.now().strftime('%Y-%m-%d %H:%M'), date_style))
    
    total = len(tasks)
    completed = sum(1 for t in tasks if t.get('status') == 'completed')
    avg_progress = sum(t.get('progress', 0) for t in tasks) / total if total > 0 else 0
    
    summary_style = ParagraphStyle('S', fontName=FONT_NAME, fontSize=10, textColor=HexColor('#1565C0'), spaceAfter=12)
    story.append(Paragraph(f"总体进度：{avg_progress:.1f}%  |  已完成：{completed}/{total}", summary_style))
    
    if landscape:
        col_widths = [25, 120, 50, 60, 350, 100]
    else:
        col_widths = [20, 80, 40, 50, 230, 70]
    
    header_style = ParagraphStyle('H', fontName=FONT_NAME, fontSize=9, textColor=HexColor('#333'))
    header_row = [
        Paragraph('#', header_style),
        Paragraph('任务名称', header_style),
        Paragraph('负责人', header_style),
        Paragraph('进度', header_style),
        Paragraph('完成情况', header_style),
        Paragraph('截止', header_style)
    ]
    table_data = [header_row]
    
    cell_style = ParagraphStyle('C', fontName=FONT_NAME, fontSize=8, textColor=HexColor('#333'), leading=12)
    progress_style = ParagraphStyle('P', fontName=FONT_NAME, fontSize=7, textColor=HexColor('#1565C0'))
    
    for i, t in enumerate(tasks, 1):
        task_name = (t.get('name', '') or '未命名')
        owner = (t.get('assignee_name') or '-')[:8]
        progress_val = t.get('progress', 0)
        # 完成情况：不截断，完整显示自动换行
        notes = (t.get('notes') or '').strip()
        desc_raw = (t.get('description') or '').strip()
        if notes and desc_raw:
            completion = f"{notes} | {desc_raw}"
        elif notes:
            completion = notes
        else:
            completion = desc_raw
        # 不截断
        due = (t.get('due_date') or '—')[:10]
        
        progress_text = f"{'█' * (progress_val // 10)}{'░' * (10 - progress_val // 10)} {progress_val}%"
        
        row = [
            Paragraph(str(i), cell_style),
            Paragraph(task_name, cell_style),
            Paragraph(owner, cell_style),
            Paragraph(progress_text, progress_style),
            Paragraph(completion if completion else '—', cell_style),
            Paragraph(due, cell_style)
        ]
        table_data.append(row)
    
    task_table = Table(table_data, colWidths=col_widths, repeatRows=1)
    task_table.setStyle(TableStyle([
        ('FONTNAME', (0,0), (-1,-1), FONT_NAME),
        ('ALIGN', (0,0), (0,-1), 'CENTER'),
        ('ALIGN', (3,0), (3,-1), 'LEFT'),
        ('ALIGN', (4,1), (4,-1), 'LEFT'),
        ('VALIGN', (0,0), (-1,-1), 'MIDDLE'),
        ('LINEBELOW', (0,0), (-1,0), 1, HexColor('#1565C0')),
        ('LINEBELOW', (0,1), (-1,-1), 0.25, HexColor('#E0E0E0')),
        ('TOPPADDING', (0,0), (-1,-1), 6),
        ('BOTTOMPADDING', (0,0), (-1,-1), 6),
        ('LEFTPADDING', (1,1), (1,-1), 4),
        ('LEFTPADDING', (4,1), (4,-1), 4),
    ]))
    story.append(task_table)
    
    status_counts = {}
    for t in tasks:
        s = status_map.get(t.get('status'), '未知')
        status_counts[s] = status_counts.get(s, 0) + 1
    
    footer_style = ParagraphStyle('F', fontName=FONT_NAME, fontSize=8, textColor=gray, alignment=1, spaceBefore=12)
    status_str = ' | '.join([f"{k}: {v}" for k, v in status_counts.items()])
    story.append(Paragraph(status_str, footer_style))
    
    # 落款：日期 + 部门名称
    story.append(Spacer(1, 25))
    signature_style = ParagraphStyle('Sig', fontName=FONT_NAME, fontSize=10, textColor=HexColor('#333'), alignment=2)
    story.append(Paragraph(datetime.now().strftime('%Y年%m月%d日'), signature_style))
    story.append(Spacer(1, 4))
    dept_style = ParagraphStyle('Dept', fontName=FONT_NAME, fontSize=10, textColor=HexColor('#1565C0'), alignment=2)
    story.append(Paragraph("XX公司·数据智能", dept_style))
    
    return story


def create_pdf_style4(tasks, project_name, styles, landscape=False):
    """风格4：任务清单式 - 含完成情况详情"""
    story = []
    status_map = {'pending': '待处理', 'in_progress': '进行中', 'completed': '已完成', 'cancelled': '已中止'}
    
    # 主标题 - 项目名称（醒目）
    title_style = ParagraphStyle('T', fontName=FONT_NAME, fontSize=18, textColor=black, spaceAfter=6, leading=22)
    story.append(Paragraph(f"<b>☑ {project_name or '任务清单'}</b>", title_style))
    
    story.append(Spacer(1, 4))
    
    date_style = ParagraphStyle('D', fontName=FONT_NAME, fontSize=9, textColor=black, spaceAfter=10)
    story.append(Paragraph(datetime.now().strftime('%Y年%m月%d日'), date_style))
    
    for i, t in enumerate(tasks, 1):
        task_name = (t.get('name', '') or '未命名')
        owner = (t.get('assignee_name') or '-')
        status = status_map.get(t.get('status'), '未知')
        progress = t.get('progress', 0)
        due = t.get('due_date') or '未设定'
        # 完成情况：不截断，完整显示
        notes = (t.get('notes') or '').strip()
        desc_raw = (t.get('description') or '').strip()
        if notes and desc_raw:
            completion = f"{notes} | {desc_raw}"
        elif notes:
            completion = notes
        else:
            completion = desc_raw
        
        status_mark = {'待处理': '○', '进行中': '◐', '已完成': '●', '已中止': '✕', '未知': '?'}
        mark = status_mark.get(status, '?')
        
        item_style = ParagraphStyle('Item', fontName=FONT_NAME, fontSize=9, textColor=black, leading=14, spaceBefore=4, spaceAfter=4)
        item_text = f"{mark} <b>{task_name}</b>"
        story.append(Paragraph(item_text, item_style))
        
        detail_style = ParagraphStyle('Detail', fontName=FONT_NAME, fontSize=8, textColor=black, leading=12, leftIndent=20)
        detail_text = f"负责人：{owner[:10]}  |  进度：{progress}%  |  截止：{due[:12]}"
        story.append(Paragraph(detail_text, detail_style))
        
        # 完成情况单独一行显示（可能很长）
        if completion:
            comp_style = ParagraphStyle('Comp', fontName=FONT_NAME, fontSize=8, textColor=gray, leading=12, leftIndent=20)
            story.append(Paragraph(f"完成情况：{completion}", comp_style))
        
        story.append(Spacer(1, 4))
    
    total = len(tasks)
    completed = sum(1 for t in tasks if t.get('status') == 'completed')
    footer_style = ParagraphStyle('F', fontName=FONT_NAME, fontSize=9, textColor=black, alignment=1, spaceBefore=10)
    story.append(Paragraph(f"— 共 {total} 项，已完成 {completed} 项 —", footer_style))
    
    # 落款：日期 + 部门名称
    story.append(Spacer(1, 25))
    signature_style = ParagraphStyle('Sig', fontName=FONT_NAME, fontSize=10, textColor=black, alignment=2)
    story.append(Paragraph(datetime.now().strftime('%Y年%m月%d日'), signature_style))
    story.append(Spacer(1, 4))
    dept_style = ParagraphStyle('Dept', fontName=FONT_NAME, fontSize=10, textColor=black, alignment=2)
    story.append(Paragraph("XX公司·数据智能", dept_style))
    
    return story


def create_pdf_style5(tasks, project_name, styles, landscape=False):
    """风格5：时间轴式 - 含完成情况"""
    story = []
    status_map = {'pending': '待处理', 'in_progress': '进行中', 'completed': '已完成', 'cancelled': '已中止'}
    
    # 主标题 - 项目名称（醒目）
    title_style = ParagraphStyle('T', fontName=FONT_NAME, fontSize=18, textColor=HexColor('#1565C0'), spaceAfter=6, leading=22)
    story.append(Paragraph(f"<b>📅 {project_name or '任务时间轴'}</b>", title_style))
    
    story.append(Spacer(1, 4))
    
    sorted_tasks = sorted(tasks, key=lambda x: x.get('due_date') or '9999-99-99')
    
    prev_date = None
    for i, t in enumerate(sorted_tasks, 1):
        task_name = (t.get('name', '') or '未命名')
        owner = (t.get('assignee_name') or '-')
        status = status_map.get(t.get('status'), '未知')
        progress = t.get('progress', 0)
        due = t.get('due_date') or '未设定'
        # 完成情况：不截断，完整显示
        notes = (t.get('notes') or '').strip()
        desc_raw = (t.get('description') or '').strip()
        if notes and desc_raw:
            completion = f"{notes} | {desc_raw}"
        elif notes:
            completion = notes
        else:
            completion = desc_raw
        
        if due != prev_date and due != '未设定':
            date_header_style = ParagraphStyle('DH', fontName=FONT_NAME, fontSize=10, textColor=HexColor('#1565C0'), spaceBefore=10, spaceAfter=6)
            story.append(Paragraph(f"━━━ {due} ━━━", date_header_style))
            prev_date = due
        
        node_style = ParagraphStyle('Node', fontName=FONT_NAME, fontSize=9, textColor=HexColor('#333'), leading=13, leftIndent=15)
        node_text = f"▶ <b>{task_name}</b>"
        story.append(Paragraph(node_text, node_style))
        
        detail_style = ParagraphStyle('Det', fontName=FONT_NAME, fontSize=8, textColor=gray, leading=11, leftIndent=25)
        detail_text = f"{owner[:10]} | {status} | 进度{progress}%"
        story.append(Paragraph(detail_text, detail_style))
        
        # 完成情况单独一行显示（可能很长）
        if completion:
            comp_style = ParagraphStyle('Comp2', fontName=FONT_NAME, fontSize=8, textColor=gray, leading=11, leftIndent=25)
            story.append(Paragraph(f"完成：{completion}", comp_style))
        
        story.append(Spacer(1, 3))
    
    total = len(tasks)
    footer_style = ParagraphStyle('F', fontName=FONT_NAME, fontSize=8, textColor=gray, alignment=1, spaceBefore=12)
    story.append(Paragraph(f"生成时间：{datetime.now().strftime('%Y-%m-%d %H:%M')}  |  共 {total} 项任务", footer_style))
    
    # 落款：日期 + 部门名称
    story.append(Spacer(1, 25))
    signature_style = ParagraphStyle('Sig', fontName=FONT_NAME, fontSize=10, textColor=HexColor('#333'), alignment=2)
    story.append(Paragraph(datetime.now().strftime('%Y年%m月%d日'), signature_style))
    story.append(Spacer(1, 4))
    dept_style = ParagraphStyle('Dept', fontName=FONT_NAME, fontSize=10, textColor=HexColor('#1565C0'), alignment=2)
    story.append(Paragraph("XX公司·数据智能", dept_style))
    
    return story


def create_pdf(tasks, style, project_name, landscape=False):
    """创建PDF文档，支持横向模式"""
    buffer = io.BytesIO()
    
    from reportlab.lib.pagesizes import landscape as landscape_mode
    pagesize = landscape_mode(A4) if landscape else A4
    
    doc = SimpleDocTemplate(buffer, pagesize=pagesize, leftMargin=1.5*cm, rightMargin=1.5*cm, topMargin=1.5*cm, bottomMargin=1.5*cm)
    
    styles = getSampleStyleSheet()
    
    style = min(max(style, 1), 5)
    if style == 1:
        story = create_pdf_style1(tasks, project_name, styles, landscape)
    elif style == 2:
        story = create_pdf_style2(tasks, project_name, styles, landscape)
    elif style == 3:
        story = create_pdf_style3(tasks, project_name, styles, landscape)
    elif style == 4:
        story = create_pdf_style4(tasks, project_name, styles, landscape)
    else:
        story = create_pdf_style5(tasks, project_name, styles, landscape)
    
    doc.build(story)
    buffer.seek(0)
    return buffer


@app.route('/api/tasks/export-pdf', methods=['POST'])
def export_tasks_pdf():
    """导出任务PDF，支持状态筛选和横向模式"""
    data = request.get_json(silent=True) or request.json or {}
    tasks = data.get('tasks', [])
    style = data.get('style', 1)
    project_name = data.get('project_name', '全部项目')
    landscape = data.get('landscape', False)
    status_filter = data.get('status', 'all')
    
    # 根据状态筛选任务
    if status_filter != 'all':
        tasks = [t for t in tasks if t.get('status') == status_filter]
    
    if not tasks:
        status_names = {'all': '全部', 'pending': '待处理', 'in_progress': '进行中', 'completed': '已完成', 'cancelled': '已中止'}
        return jsonify({'error': f'没有{status_names.get(status_filter, status_filter)}状态的任务'}), 400
    
    try:
        pdf_buffer = create_pdf(tasks, style, project_name, landscape)
        
        status_names = {'all': '全部', 'pending': '待处理', 'in_progress': '进行中', 'completed': '已完成', 'cancelled': '已中止'}
        orient = '横向' if landscape else '纵向'
        filename = f"tasks_{status_names.get(status_filter, '全部')}_{orient}_{datetime.now().strftime('%Y%m%d')}.pdf"
        
        return send_file(
            pdf_buffer,
            mimetype='application/pdf',
            as_attachment=True,
            download_name=filename
        )
    except Exception as e:
        print(f"PDF生成错误: {e}")
        return jsonify({'error': str(e)}), 500

def upgrade_schema():
    """数据库schema升级 - 确保phase表有description列"""
    conn = get_db()
    cursor = conn.cursor()
    try:
        cursor.execute("PRAGMA table_info(phase)")
        columns = [row[1] for row in cursor.fetchall()]
        if 'description' not in columns:
            cursor.execute("ALTER TABLE phase ADD COLUMN description TEXT")
            conn.commit()
            print("✅ phase表新增description列")
    except Exception as e:
        print(f"⚠️ schema升级检查: {e}")
    conn.close()

if __name__ == '__main__':
    upgrade_schema()
    ensure_password_enc_column()   # 可逆密文列（供管理员查看密码）
    create_users_from_persons()
    print("🚀 项目管理系统启动...")
    print(f"   数据库: {DB_PATH}")
    print(f"   端口: 5236")
    print(f"   API: http://localhost:5236/api")
    app.run(host='0.0.0.0', port=5236, debug=False)