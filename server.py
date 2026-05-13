#!/usr/bin/env python3
"""
排课系统后端服务 (Flask)

排课计算逻辑集中于此，前端只负责展示与交互。
"""

import io
import json
import logging
import os
import random
import re
import secrets
from datetime import datetime
from typing import Optional

import pymysql
from pymysql.cursors import DictCursor

from flask import Flask, jsonify, request, send_from_directory, send_file
from werkzeug.exceptions import HTTPException

import schedule_xlsx

app = Flask(__name__)
logger = logging.getLogger(__name__)

# ─────────────────────────────────────────────
# CORS：允许前端跨域访问所有 /api/* 接口
# ─────────────────────────────────────────────
@app.after_request
def _add_cors_headers(response):
    response.headers['Access-Control-Allow-Origin'] = '*'
    response.headers['Access-Control-Allow-Methods'] = 'GET, POST, OPTIONS'
    response.headers['Access-Control-Allow-Headers'] = 'Content-Type, Authorization, X-Username'
    return response


@app.after_request
def _log_api_call(response):
    """把所有 /api/* 请求记录到 api_logs 表（失败时静默忽略，不影响正常响应）。"""
    if not request.path.startswith('/api/'):
        return response
    # OPTIONS 预检请求不记录
    if request.method == 'OPTIONS':
        return response
    username = (request.headers.get('X-Username') or '').strip()
    try:
        if _mysql_schema_ready:
            conn = _get_db()
            try:
                with conn.cursor() as cur:
                    cur.execute(
                        '''INSERT INTO api_logs (username, method, path, status_code, ip, called_at)
                           VALUES (%s, %s, %s, %s, %s, %s)''',
                        (username, request.method, request.path,
                         response.status_code, request.remote_addr, datetime.now()),
                    )
                conn.commit()
            finally:
                conn.close()
    except Exception:
        pass  # 日志写入失败不能影响正常请求
    return response

@app.route('/api/<path:path>', methods=['OPTIONS'])
def _cors_preflight(path):
    response = jsonify(ok=True)
    response.headers['Access-Control-Allow-Origin'] = '*'
    response.headers['Access-Control-Allow-Methods'] = 'GET, POST, OPTIONS'
    response.headers['Access-Control-Allow-Headers'] = 'Content-Type, Authorization'
    return response

# ─────────────────────────────────────────────
# MySQL 版本数据库（库名默认 paike_db）
# ─────────────────────────────────────────────

MYSQL_DB_NAME = os.environ.get('MYSQL_DATABASE', 'paike_db')


def _mysql_params(with_database: bool = True) -> dict:
    p = {
        'host': os.environ.get('MYSQL_HOST', '127.0.0.1'),
        'port': int(os.environ.get('MYSQL_PORT', '3306')),
        'user': os.environ.get('MYSQL_USER', 'paike_user'),       # 改成宝塔分配的用户名
        'password': os.environ.get('MYSQL_PASSWORD', ''),         # 通过环境变量提供数据库密码
        'charset': 'utf8mb4',
        'cursorclass': DictCursor,
    }
    if with_database:
        p['database'] = MYSQL_DB_NAME
    return p


def _get_db():
    return pymysql.connect(**_mysql_params(with_database=True))


def _ensure_database_exists() -> None:
    conn = pymysql.connect(**_mysql_params(with_database=False))
    try:
        with conn.cursor() as cur:
            cur.execute(
                f'CREATE DATABASE IF NOT EXISTS `{MYSQL_DB_NAME}` '
                'CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci'
            )
        conn.commit()
    finally:
        conn.close()


def _init_db() -> None:
    _ensure_database_exists()
    conn = _get_db()
    try:
        with conn.cursor() as cur:
            cur.execute('''
                CREATE TABLE IF NOT EXISTS schedule_versions (
                    id INT AUTO_INCREMENT PRIMARY KEY,
                    version_name VARCHAR(255) NOT NULL,
                    created_by VARCHAR(128) NOT NULL DEFAULT 'admin',
                    created_at VARCHAR(32) NOT NULL,
                    description TEXT NOT NULL,
                    state_data LONGTEXT NOT NULL
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
            ''')
            cur.execute('''
                CREATE TABLE IF NOT EXISTS user_states (
                    username VARCHAR(128) PRIMARY KEY,
                    state LONGTEXT NOT NULL,
                    updated_at DATETIME NOT NULL
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
            ''')
            cur.execute('''
                CREATE TABLE IF NOT EXISTS api_logs (
                    id BIGINT AUTO_INCREMENT PRIMARY KEY,
                    username VARCHAR(128) NOT NULL DEFAULT '',
                    method VARCHAR(10) NOT NULL,
                    path VARCHAR(512) NOT NULL,
                    status_code SMALLINT NOT NULL,
                    ip VARCHAR(64),
                    called_at DATETIME NOT NULL,
                    INDEX idx_al_username (username),
                    INDEX idx_al_called_at (called_at)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
            ''')
            cur.execute('''
                CREATE TABLE IF NOT EXISTS users (
                    username     VARCHAR(128) PRIMARY KEY,
                    password     VARCHAR(255) NOT NULL,
                    role         VARCHAR(32)  NOT NULL DEFAULT 'teacher',
                    bound_teacher VARCHAR(128) NOT NULL DEFAULT ''
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
            ''')
        conn.commit()
    finally:
        conn.close()


_mysql_schema_ready = False


def ensure_mysql_schema() -> Optional[str]:
    """尝试初始化 MySQL schema；每次调用都会重试（直到成功）。"""
    global _mysql_schema_ready
    if _mysql_schema_ready:
        return None
    try:
        _init_db()
        _mysql_schema_ready = True
        logger.info('MySQL 版本库已就绪 (database=%s)', MYSQL_DB_NAME)
        return None
    except Exception as e:
        logger.warning('MySQL 初始化失败，本次使用文件兜底: %s', e)
        return f'MySQL 不可用: {e}'

STATE_FILE = 'paike_state.json'
USERS_FILE = 'paike_users.json'
VERSIONS_FILE = 'schedule_versions.json'


def _file_versions_load() -> dict:
    if os.path.exists(VERSIONS_FILE):
        try:
            with open(VERSIONS_FILE, 'r', encoding='utf-8') as f:
                return json.load(f)
        except Exception:
            pass
    return {'versions': [], 'next_id': 1}


def _file_versions_dump(data: dict) -> None:
    with open(VERSIONS_FILE, 'w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def _file_version_list(username: str = '') -> list:
    data = _file_versions_load()
    rows = []
    for v in reversed(data['versions']):
        if username and v.get('created_by') != username:
            continue
        rows.append({
            'id': v['id'],
            'version_name': v['version_name'],
            'created_by': v['created_by'],
            'created_at': v['created_at'],
            'description': v['description'],
        })
    return rows


def _file_version_save(version_name: str, description: str, created_by: str, state: dict) -> int:
    data = _file_versions_load()
    new_id = data.get('next_id', 1)
    data['versions'].append({
        'id': new_id,
        'version_name': version_name,
        'created_by': created_by,
        'created_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        'description': description,
        'state_data': state,
    })
    data['next_id'] = new_id + 1
    _file_versions_dump(data)
    return new_id


def _file_version_get(version_id: int) -> Optional[dict]:
    data = _file_versions_load()
    for v in data['versions']:
        if v['id'] == version_id:
            return v
    return None


def _file_version_delete(version_id: int) -> None:
    data = _file_versions_load()
    data['versions'] = [v for v in data['versions'] if v['id'] != version_id]
    _file_versions_dump(data)

# ─────────────────────────────────────────────
# 工具函数
# ─────────────────────────────────────────────

def get_campus(class_name: str) -> str:
    match = re.search(r'\d+', str(class_name))
    num = int(match.group()) if match else 0
    return '木樨地' if num <= 20 else '京西'


def _subject_matches_venue_subjects(subject: str, subject_set: set) -> bool:
    """场地并发规则中的科目集合（含与 rule_applies 一致的别名）。"""
    if not subject or not subject_set:
        return False
    if subject in subject_set:
        return True
    aliases = [
        {"道德与法治", "政治", "道法"},
        {"心理健康", "健康", "心理"},
        {"信息技术", "信息", "微机"},
    ]
    for a in aliases:
        if subject in a and subject_set & a:
            return True
    return False


def _merge_venue_concurrent_rules(concur_rules: list) -> dict:
    """场地 1～5：多条规则合并为每场地一条（班级/科目并集，容量取最小）。"""
    merged: dict = {}
    for r in concur_rules:
        if not isinstance(r, dict) or r.get('mode') != 'venue':
            continue
        try:
            v = int(r.get('venue'))
        except (TypeError, ValueError):
            continue
        if v not in (1, 2, 3, 4, 5):
            continue
        cl = set(r.get('classes') or [])
        su = set(r.get('subjects') or [])
        if not cl or not su:
            continue
        try:
            cap = int(r.get('capacity') or 1)
        except (TypeError, ValueError):
            cap = 1
        cap = max(1, cap)
        if v not in merged:
            merged[v] = {'classes': set(), 'subjects': set(), 'capacity': cap}
        merged[v]['classes'] |= cl
        merged[v]['subjects'] |= su
        merged[v]['capacity'] = min(merged[v]['capacity'], cap)
    return merged


def _count_venue_classes_at_slot(grid: dict, vr: dict, d: int, p: int) -> int:
    n = 0
    for cls in vr['classes']:
        cell = safe_cell(grid, cls, d, p)
        if not cell:
            continue
        sub = cell.get('subject')
        if sub and _subject_matches_venue_subjects(sub, vr['subjects']):
            n += 1
    return n


def rule_applies(rule: dict, subject: str, teachers: list, bzr_list: list) -> bool:
    """判断规则 rule 是否命中当前科目/教师组合"""
    r_type = rule.get('type')
    targets = rule.get('targets', [])
    
    if r_type == 'subject':
        if subject in targets:
            return True
        # 【新增】：处理科目别名匹配，让“政治”规则能命中“道德与法治”
        aliases = [
            {"道德与法治", "政治", "道法"},
            {"心理健康", "健康", "心理"},
            {"信息技术", "信息", "微机"},
        ]
        for target in targets:
            for a in aliases:
                if subject in a and target in a:
                    return True
        return False
        
    if r_type == 'teacher':
        return any(t in targets for t in teachers)
    if r_type == 'role' and '班主任' in targets:
        return any(t in bzr_list for t in teachers)
    return False


def safe_cell(grid: dict, cls: str, d: int, p: int):
    row = grid.get(cls)
    if row is None:
        return None
    try:
        return row[d][p]
    except (IndexError, TypeError):
        return None


def ensure_class_week(grid: dict, cls: str) -> None:
    if cls not in grid or not isinstance(grid.get(cls), list):
        grid[cls] = [[None] * 7 for _ in range(5)]
        return
    row = grid[cls]
    while len(row) < 5:
        row.append([None] * 7)
    for d in range(5):
        if not isinstance(row[d], list):
            row[d] = [None] * 7
            continue
        while len(row[d]) < 7:
            row[d].append(None)


def _rule_days(rule_data: dict) -> list:
    """规则中的星期几（0=周一 … 4=周五）；未指定则全周。"""
    days = rule_data.get('days')
    if days is None or len(days) == 0:
        return [0, 1, 2, 3, 4]
    return list(days)


def _cell_teachers_for_class(task: dict, cls: str) -> list:
    """多班同步合并任务：各班格子写各班教师；否则用 task['teachers']。"""
    m = task.get('_sync_teachers_by_class')
    if isinstance(m, dict) and cls in m:
        return m[cls]
    return task.get('teachers', [])


def _cell_exempt_teacher_double_booking(cls: str, subj: str, d: int, user_rules: list) -> bool:
    """
    多班同步：不参与教师「分身」冲突检测的格子。
    若规则指定了星期几，则仅在这些天豁免。
    """
    if not user_rules:
        return False
    for r in user_rules:
        if not isinstance(r, dict):
            continue
        if r.get('category') != 'class_sync':
            continue
        data = r.get('data')
        if not isinstance(data, dict):
            continue
        if subj in data.get('subjects', []) and cls in data.get('classes', []):
            if d in _rule_days(data):
                return True
    return False


@app.route('/api/health', methods=['GET'])
def api_health():
    mysql_err = ensure_mysql_schema()
    return jsonify(
        ok=True,
        mysql_versions_ok=(mysql_err is None),
        mysql_error=mysql_err,
    )


@app.errorhandler(Exception)
def _handle_api_exception(e):
    if isinstance(e, HTTPException):
        return e
    if request.path.startswith('/api'):
        logger.exception('API 未捕获异常: %s', request.path)
        return jsonify(
            success=False,
            message=f'服务器内部错误: {e}',
            log=[f'服务器内部错误: {e}'],
        ), 500
    raise


# ─────────────────────────────────────────────
# 排课 API
# ─────────────────────────────────────────────

@app.route('/api/schedule/auto_pe', methods=['POST'])
def auto_schedule_pe():
    data = request.get_json(silent=True) or {}
    final_grid: dict = data.get('finalGrid') or {}
    raw_tasks: list = data.get('rawTasks') or []
    teacher_list: list = data.get('teacherList') or []
    class_list: list = data.get('classList') or []
    user_rules: list = data.get('userRules') or []
    bzr_list: list = data.get('bzrList') or []

    # 【修改】：提取禁排、锁定，以及每日最高课时规则
    active_rules = [r for r in user_rules if isinstance(r, dict)]
    R_BLOCK = [r.get('data') for r in active_rules if r.get('category') == 'block' and isinstance(r.get('data'), dict)]
    R_WHITE = [r.get('data') for r in active_rules if r.get('category') == 'whitelist' and isinstance(r.get('data'), dict)]
    R_DAILYMAX = [r.get('data') for r in active_rules if r.get('category') == 'daily_max' and isinstance(r.get('data'), dict)]

    log = ['开始排体育课...']
    for cls in class_list:
        ensure_class_week(final_grid, cls)

    pe_tasks = [t for t in raw_tasks if isinstance(t, dict) and t.get('subject') == '体育']
    if not pe_tasks:
        log.append('⚠️ 没有找到体育课任务！')
        return jsonify(success=False, message='没有体育课任务', log=log, finalGrid=final_grid)

    teacher_groups: dict[str, list] = {}
    for task in pe_tasks:
        key = ','.join(sorted(task['teachers']))
        teacher_groups.setdefault(key, []).append(task)

    for cls in class_list:
        for d in range(5):
            for p in range(7):
                cell = safe_cell(final_grid, cls, d, p)
                if cell and cell.get('subject') == '体育' and not cell.get('isManual'):
                    final_grid[cls][d][p] = None

    t_occ = {t: [[False] * 7 for _ in range(5)] for t in teacher_list}
    for cls in class_list:
        for d in range(5):
            for p in range(7):
                cell = safe_cell(final_grid, cls, d, p)
                if cell and cell.get('isManual'):
                    for t in cell.get('teachers', []):
                        if t not in ('(无)', '(系统)') and t in t_occ:
                            t_occ[t][d][p] = True

    all_placed = True
    for key, group in teacher_groups.items():
        teachers = group[0]['teachers']
        periods_needed = group[0]['periods']
        all_classes: list = []
        for task in group:
            for cls in task['className']:
                if cls not in all_classes:
                    all_classes.append(cls)

        for lesson_idx in range(periods_needed):
            slots = [(d, p) for d in range(5) for p in range(7)]
            random.shuffle(slots)
            placed = False
            for d, p in slots:
                class_ok = all(
                    not safe_cell(final_grid, cls, d, p)
                    for cls in all_classes if cls in final_grid
                )
                teacher_ok = all(
                    t in ('(无)', '(系统)') or not t_occ.get(t, [[False]*7]*5)[d][p]
                    for t in teachers
                )

                rule_ok = True
                for r in R_BLOCK:
                    if rule_applies(r, '体育', teachers, bzr_list) and d in r.get('days', []) and p in r.get('periods', []):
                        rule_ok = False
                        break
                if rule_ok:
                    for r in R_WHITE:
                        if rule_applies(r, '体育', teachers, bzr_list) and (d not in r.get('days', []) or p not in r.get('periods', [])):
                            rule_ok = False
                            break
                
                # 【新增】：校验每日最高课时 (针对科目维度)
                if rule_ok:
                    for dm_r in R_DAILYMAX:
                        if dm_r.get('type') == 'subject' and rule_applies(dm_r, '体育', teachers, bzr_list) and d in dm_r.get('days', []):
                            for cls in all_classes:
                                if cls in final_grid:
                                    existing_subj_count = sum(
                                        safe_cell(final_grid, cls, d, pp).get('duration', 1)
                                        for pp in range(7)
                                        if safe_cell(final_grid, cls, d, pp) and safe_cell(final_grid, cls, d, pp).get('subject') == '体育'
                                    )
                                    if existing_subj_count + 1 > dm_r.get('value', 99):
                                        rule_ok = False
                                        break
                        if not rule_ok: break

                if class_ok and teacher_ok and rule_ok:
                    for task in group:
                        for cls in task['className']:
                            if cls in final_grid:
                                final_grid[cls][d][p] = {
                                    'subject': '体育', 'teachers': task['teachers'],
                                    'duration': 1, 'conflicts': [], 'isManual': False,
                                }
                    for t in teachers:
                        if t not in ('(无)', '(系统)') and t in t_occ:
                            t_occ[t][d][p] = True
                    placed = True
                    break
            if not placed:
                all_placed = False
                log.append(f'⚠️ 老师组 [{key}] 第 {lesson_idx+1} 节体育课找不到合适时间！(可能受规则限制)')

    log.append('✅ 体育课全部排完！可手工调整后点击【锁定体育课】' if all_placed
               else '⚠️ 部分体育课无法安排，请手工调整')
    return jsonify(success=True, finalGrid=final_grid, log=log)

@app.route('/api/schedule/auto_special', methods=['POST'])
def auto_schedule_special():
    """
    优先排特定科目：复用 /run 的完整规则求解器，只是把目标科目以外的课
    临时"伪锁定"避免被求解器清掉，同时把 raw_tasks 过滤为只剩目标科目，
    跑完后再把伪锁定标记还原。这样所有规则（consecutive / sync / max_days /
    concurrent / commute / fixed / class_sync / ...）都能生效。
    """
    data = request.get_json(silent=True) or {}
    final_grid: dict = data.get('finalGrid') or {}
    raw_tasks: list = data.get('rawTasks') or []
    teacher_list: list = data.get('teacherList') or []
    class_list: list = data.get('classList') or []
    subject_list: list = data.get('subjectList', [])
    subject_name: str = data.get('subjectName') or ''
    user_rules: list = data.get('userRules') or []
    bzr_list: list = data.get('bzrList') or []

    for cls in class_list:
        ensure_class_week(final_grid, cls)

    log = [f'开始排「{subject_name}」课，复用完整规则求解器...']
    if not subject_name.strip():
        log.append('⚠️ 缺少科目名')
        return jsonify(success=False, log=log, finalGrid=final_grid)

    # 1. 找到目标科目的真实名称（兼容前端模糊匹配）
    target_tasks = [t for t in raw_tasks
                    if t['subject'] == subject_name
                    or subject_name in t['subject']
                    or t['subject'] in subject_name]
    if not target_tasks:
        matched = next((s for s in subject_list if subject_name in s or s in subject_name), None)
        if matched:
            target_tasks = [t for t in raw_tasks if t['subject'] == matched]
    if not target_tasks:
        log.append(f'⚠️ 没有找到 {subject_name} 课任务！已有科目: {", ".join(subject_list)}')
        return jsonify(success=False, log=log, finalGrid=final_grid)
    actual_subject = target_tasks[0]['subject']

    # 2. 清除该科目当前所有非手工排课（要重排）
    for cls in class_list:
        for d in range(5):
            for p in range(7):
                cell = safe_cell(final_grid, cls, d, p)
                if cell and cell.get('subject') == actual_subject and not cell.get('isManual'):
                    final_grid[cls][d][p] = None

    # 3. 把所有"非目标科目、非手工"的格子伪锁定为 isManual=True，
    #    防止 _run_schedule_core 把它们清空（求解器会清所有非手工格子）。
    #    用 _autoSpecialPseudoLock 标记以便事后还原。
    for cls in class_list:
        for d in range(5):
            for p in range(7):
                cell = safe_cell(final_grid, cls, d, p)
                if cell and not cell.get('isManual') and cell.get('subject') != actual_subject:
                    cell['isManual'] = True
                    cell['_autoSpecialPseudoLock'] = True

    # 4. 过滤 raw_tasks 只保留目标科目的任务（其他科目已在 final_grid 里被伪锁定）
    filtered_raw_tasks = [t for t in raw_tasks if t['subject'] == actual_subject]

    # 5. 调用完整求解器
    try:
        final_grid = _run_schedule_core(
            raw_tasks=filtered_raw_tasks,
            final_grid=final_grid,
            class_list=class_list,
            teacher_list=teacher_list,
            bzr_list=bzr_list,
            user_rules=user_rules,
            log=log,
        )
    finally:
        # 6. 还原伪锁定标记
        for cls in class_list:
            for d in range(5):
                for p in range(7):
                    cell = safe_cell(final_grid, cls, d, p)
                    if cell and cell.get('_autoSpecialPseudoLock'):
                        cell['isManual'] = False
                        del cell['_autoSpecialPseudoLock']

    log.append(f'✅ {subject_name} 课已按完整规则排完，可手工调整后点击【锁定】')
    return jsonify(success=True, finalGrid=final_grid, log=log)
# =========================================================================
# 【修改核心】使用闭包与退让循环包裹原有的回溯推演算法
# =========================================================================
@app.route('/api/schedule/run', methods=['POST'])
def run_scheduler():
    """
    主排课引擎 endpoint：薄壳，解析 payload 后调用 _run_schedule_core。
    """
    print(f'[run_scheduler] 收到请求，Content-Length={request.content_length}', flush=True)
    data = request.get_json(silent=True) or {}
    print(f'[run_scheduler] 解析完成，classList={len(data.get("classList") or [])}班', flush=True)

    raw_tasks: list = data.get('rawTasks') or []
    final_grid: dict = data.get('finalGrid') or {}
    class_list: list = data.get('classList') or []
    teacher_list: list = data.get('teacherList') or []
    bzr_list: list = data.get('bzrList', [])
    user_rules: list = data.get('userRules', [])

    log = ['引擎启动... 全局推演中，请稍候...']
    final_grid = _run_schedule_core(
        raw_tasks=raw_tasks,
        final_grid=final_grid,
        class_list=class_list,
        teacher_list=teacher_list,
        bzr_list=bzr_list,
        user_rules=user_rules,
        log=log,
    )
    return jsonify(success=True, finalGrid=final_grid, log=log)

def _run_schedule_core(raw_tasks, final_grid, class_list, teacher_list, bzr_list, user_rules, log):
    """
    主排课引擎核心：带完整约束的回溯 CSP 求解器。
    引入高速重试机制与教师负荷启发式排序，无解时自动舍弃低优先级规则。
    """
    for cls in class_list:
        ensure_class_week(final_grid, cls)

    import time as _time
    _deadline = _time.time() + 25

    global_fallback_data = {}

    def attempt_schedule(min_prio):
        """单次推演：尝试使用 >= min_prio 的规则进行排课"""
        nonlocal final_grid
        # 1. 还原非手工格子
        for cls in class_list:
            for d in range(5):
                for p in range(7):
                    cell = safe_cell(final_grid, cls, d, p)
                    if cell and not cell.get('isManual'):
                        final_grid[cls][d][p] = None

        active_rules = [r for r in user_rules if isinstance(r, dict) and r.get('data', {}).get('priority', 3) >= min_prio]

        def rules_of(cat):
            out = []
            for r in active_rules:
                if not isinstance(r, dict) or r.get('category') != cat:
                    continue
                d = r.get('data')
                if isinstance(d, dict):
                    out.append(d)
            return out

        R_BLOCK      = rules_of('block')
        R_WHITE      = rules_of('whitelist') + rules_of('fixed')
        R_CONS       = rules_of('consecutive')
        R_SYNC       = rules_of('sync')
        R_CLASS_SYNC = rules_of('class_sync')
        R_DAILYMAX   = rules_of('daily_max')
        R_MAXDAYS    = rules_of('max_days')
        R_CONCUR     = rules_of('concurrent')
        merged_venue = _merge_venue_concurrent_rules(R_CONCUR)
        R_CONCUR_CAMPUS = [r for r in R_CONCUR if r.get('mode') != 'venue']
        R_COMMUTE    = rules_of('commute')

        # 预处理跨校区规则：为每条规则建立 class→campus 映射
        for _cr in R_COMMUTE:
            _bindings = _cr.get('campusBindings', [])
            _ctc: dict = {}
            for _b in _bindings:
                for _cls in _b.get('classes', []):
                    _ctc[_cls] = _b['campus']
            _cr['_class_to_campus'] = _ctc

        working = [dict(t) for t in raw_tasks]
        
        # 预计算：统计每个老师的总课时，用于启发式优化的权重排序
        t_total_periods = {t: 0 for t in teacher_list}
        for task in working:
            for t in task['teachers']:
                if t not in ('(无)', '(系统)'):
                    t_total_periods.setdefault(t, 0)
                    t_total_periods[t] += task.get('periods', 0)

        for r in R_SYNC:
            for task in working:
                if rule_applies(r, task['subject'], task['teachers'], bzr_list):
                    grp = [t for t in working
                           if t['subject'] == task['subject']
                           and ','.join(t['teachers']) == ','.join(task['teachers'])]
                    if len(grp) > 1:
                        mx = max(t['periods'] for t in grp)
                        for t in grp:
                            t['periods'] = mx

        all_sync_rules = R_CLASS_SYNC
        for r in all_sync_rules:
            r_classes  = r.get('classes', [])
            r_subjects = r.get('subjects', [])
            r_days     = _rule_days(r)
            
            for subj in r_subjects:
                member_tasks = [
                    t for t in working
                    if t['subject'] == subj and any(cls in r_classes for cls in t['className'])
                ]
                if len(member_tasks) < 2:
                    continue
                
                common_periods = min(t['periods'] for t in member_tasks)
                # 仅在与「所选星期数」相等的课时上做多班同步；其余课时拆回各班独立排。
                # 例：只选周二 → 只有 1 节在周二合班同步，其它节次不在周二、各班各自排。
                merge_count = min(common_periods, len(r_days))
                if merge_count <= 0:
                    continue
                
                extras = []  
                for t in member_tasks:
                    diff = t['periods'] - merge_count
                    if diff > 0:
                        for c in t['className']:
                            extras.append({
                                'className': [c],
                                'subject': subj,
                                'teachers': list(t['teachers']),
                                'periods': diff,
                                '_is_sync_group': False
                            })
                            
                all_cls = []
                all_teachers = []
                teachers_by_class: dict = {}
                for t in member_tasks:
                    for c in t['className']:
                        if c not in all_cls:
                            all_cls.append(c)
                        teachers_by_class[c] = list(t['teachers'])
                    for tc in t['teachers']:
                        if tc not in all_teachers:
                            all_teachers.append(tc)
                        
                member_tasks[0]['className'] = all_cls
                member_tasks[0]['teachers']  = all_teachers
                member_tasks[0]['periods']   = merge_count
                member_tasks[0]['_is_sync_group'] = True  
                member_tasks[0]['_sync_days'] = r_days
                member_tasks[0]['_sync_teachers_by_class'] = teachers_by_class
                
                for t in member_tasks[1:]:
                    working.remove(t)
                
                for ext in extras:
                    working.append(ext)

        for cls in class_list:
            for d in range(5):
                for p in range(7):
                    cell = safe_cell(final_grid, cls, d, p)
                    if not (cell and cell.get('isManual')): continue
                    for task in working:
                        if task.get('_is_sync_group'): continue
                        if task['subject'] == cell['subject'] and cls in task['className']:
                            if task['periods'] > 0: task['periods'] -= 1
                            break
                            
        for task in working:
            if not task.get('_is_sync_group'): continue
            for d in range(5):
                for p in range(7):
                    all_locked = True
                    for cls in task['className']:
                        cell = safe_cell(final_grid, cls, d, p)
                        if not (cell and cell.get('isManual') and cell.get('subject') == task['subject']):
                            all_locked = False
                            break
                    if all_locked and task['periods'] > 0:
                        task['periods'] -= 1

        def make_lessons():
            ls = []
            for t in working:
                if t['periods'] <= 0: continue
                cons = next((r for r in R_CONS if rule_applies(r, t['subject'], t['teachers'], bzr_list)), None)
                mode = cons.get('mode') if cons else None
                if mode == 'must_block':
                    for i in range(t['periods'] // 2):
                        ls.append({**t, 'duration': 2, 'isFirst': i == 0})
                    if t['periods'] % 2:
                        ls.append({**t, 'duration': 1, 'isFirst': False})
                elif mode == 'exact_one_block' and t['periods'] >= 2:
                    ls.append({**t, 'duration': 2, 'isFirst': True})
                    for _ in range(t['periods'] - 2):
                        ls.append({**t, 'duration': 1, 'isFirst': False})
                else:
                    for i in range(t['periods']):
                        ls.append({**t, 'duration': 1, 'isFirst': i == 0})
            
            # 【核心优化】：获取该任务下所有老师的最大课时负担
            def task_teacher_load(x):
                valid_t = [tc for tc in x['teachers'] if tc not in ('(无)', '(系统)')]
                return max([t_total_periods.get(tc, 0) for tc in valid_t]) if valid_t else 0

            # 【核心优化】：打分排序，最难排的（合班、连堂、课最多的老师）优先分配
            ls.sort(key=lambda x: (
                -(len(x['className']) > 1) * 1000,
                -(x['duration'] == 2) * 100,
                +(x['subject'] in ('自习', '班会', '劳动', '阅读')) * 500, # 填缝课沉底
                -task_teacher_load(x) * 10, # 课越多的老师，越早给ta排
                random.random() # 同级随机乱序，为蒙特卡洛重试提供多样性
            ))
            return ls

        lessons = make_lessons()

        t_occ   = {t: [[False]*7 for _ in range(5)] for t in teacher_list}
        t_daily = {t: [0]*5                          for t in teacher_list}
        t_days  = {t: set()                          for t in teacher_list}
        subj_occ = {}
        for r in R_CONCUR_CAMPUS:
            if r.get('type') == 'subject':
                for s in r.get('targets', []):
                    if s not in subj_occ:
                        subj_occ[s] = {'木樨地': [[0]*7 for _ in range(5)], '京西':   [[0]*7 for _ in range(5)], 'ALL':    [[0]*7 for _ in range(5)]}

        for cls in class_list:
            for d in range(5):
                for p in range(7):
                    cell = safe_cell(final_grid, cls, d, p)
                    if cell and cell.get('isManual'):
                        for t in cell.get('teachers', []):
                            if t not in ('(无)', '(系统)') and t in t_occ:
                                t_occ[t][d][p] = True
                                t_daily[t][d] += 1
                                t_days[t].add(d)
                        subj = cell['subject']
                        if subj in subj_occ:
                            campus = get_campus(cls)
                            subj_occ[subj][campus][d][p] += 1
                            subj_occ[subj]['ALL'][d][p]   += 1

        def is_valid(task: dict, d: int, p: int) -> bool:
            if task['duration'] == 2 and p in (3, 6):
                return False

            campus = get_campus(task['className'][0]) if task['className'] else 'ALL'
            for offset in range(task['duration']):
                pp = p + offset
                if not all(not safe_cell(final_grid, cls, d, pp) for cls in task['className'] if cls in final_grid):
                    return False
                
                if not all(t in ('(无)', '(系统)') or not t_occ.get(t, [[False]*7]*5)[d][pp] for t in task['teachers']):
                    return False
                    
                for r in R_BLOCK:
                    if rule_applies(r, task['subject'], task['teachers'], bzr_list) and d in r['days'] and pp in r['periods']:
                        return False
                for r in R_WHITE:
                    if rule_applies(r, task['subject'], task['teachers'], bzr_list) and (d not in r['days'] or pp not in r['periods']):
                        return False
                if task['subject'] in subj_occ:
                    conc_r = next((r for r in R_CONCUR_CAMPUS if rule_applies(r, task['subject'], task['teachers'], bzr_list) and r.get('campus') in ('ALL', campus)), None)
                    if conc_r and subj_occ[task['subject']][campus][d][pp] >= conc_r['value']:
                        return False

                for _vid, vr in merged_venue.items():
                    if not any(c in vr['classes'] for c in task['className']):
                        continue
                    if not _subject_matches_venue_subjects(task['subject'], vr['subjects']):
                        continue
                    n_venue = _count_venue_classes_at_slot(final_grid, vr, d, pp)
                    if n_venue >= vr['capacity']:
                        return False

            cons_r = next((r for r in R_CONS if rule_applies(r, task['subject'], task['teachers'], bzr_list) and d in r.get('days', [])), None)
            if task['duration'] == 1 and cons_r:
                mode = cons_r.get('mode')
                if mode in ('no_block', 'exact_one_block'):
                    for cls in task['className']:
                        if cls in final_grid:
                            prev = safe_cell(final_grid, cls, d, p - 1) if p > 0 else None
                            nxt  = safe_cell(final_grid, cls, d, p + 1) if p + 1 < 7 else None
                            if (prev and prev.get('subject') == task['subject']) or (nxt  and nxt.get('subject')  == task['subject']):
                                return False

            for r in R_CLASS_SYNC:
                r_classes  = r.get('classes', [])
                r_subjects = r.get('subjects', [])
                r_days     = _rule_days(r)
                
                if task['subject'] not in r_subjects: continue
                if not any(cls in r_classes for cls in task['className']): continue
                
                if task.get('_is_sync_group'):
                    if d not in r_days:
                        return False
                else:
                    if len(r_days) < 5 and d in r_days:
                        return False

            for dm_r in R_DAILYMAX:
                if dm_r.get('type') == 'subject' and rule_applies(dm_r, task['subject'], task['teachers'], bzr_list) and d in dm_r.get('days', []):
                    for cls in task['className']:
                        if cls in final_grid:
                            existing_subj_count = sum(
                                safe_cell(final_grid, cls, d, pp).get('duration', 1)
                                for pp in range(7)
                                if safe_cell(final_grid, cls, d, pp) and safe_cell(final_grid, cls, d, pp).get('subject') == task['subject']
                            )
                            if existing_subj_count + task['duration'] > dm_r['value']:
                                return False

            for t in task['teachers']:
                if t in ('(无)', '(系统)'): continue
                dm_r = next((r for r in R_DAILYMAX if r.get('type') != 'subject' and rule_applies(r, task['subject'], [t], bzr_list) and d in r['days']), None)
                if dm_r and t_daily.get(t, [0]*5)[d] + task['duration'] > dm_r['value']:
                    return False
                md_r = next((r for r in R_MAXDAYS if rule_applies(r, task['subject'], [t], bzr_list)), None)
                if md_r and d not in t_days.get(t, set()) and len(t_days.get(t, set())) >= md_r['value']:
                    return False
                for cm_r in R_COMMUTE:
                    ctc = cm_r.get('_class_to_campus', {})
                    if not ctc:
                        continue
                    my_cls = task['className'][0] if task['className'] else ''
                    my_campus = ctc.get(my_cls)
                    if not my_campus:
                        continue
                    buf = int(cm_r.get('value', 1))
                    end_p = p + task['duration'] - 1
                    for pp in range(max(0, p - buf), min(7, end_p + buf + 1)):
                        if p <= pp <= end_p:
                            continue
                        for cls in class_list:
                            cell = safe_cell(final_grid, cls, d, pp)
                            if cell and t in cell.get('teachers', []):
                                other_campus = ctc.get(cls)
                                if other_campus and other_campus != my_campus:
                                    return False
            return True
            
        def place(task, d, p):
            campus = get_campus(task['className'][0]) if task['className'] else 'ALL'
            for offset in range(task['duration']):
                for cls in task['className']:
                    if cls in final_grid:
                        final_grid[cls][d][p+offset] = {
                            'subject': task['subject'], 'teachers': _cell_teachers_for_class(task, cls),
                            'duration': task['duration'], 'conflicts': [], 'isManual': False,
                        }
                for t in task['teachers']:
                    if t not in ('(无)', '(系统)') and t in t_occ:
                        t_occ[t][d][p+offset] = True
                        t_daily[t][d] += 1
                if task['subject'] in subj_occ:
                    subj_occ[task['subject']][campus][d][p+offset] += 1
                    subj_occ[task['subject']]['ALL'][d][p+offset]   += 1
            backup = {}
            for t in task['teachers']:
                if t not in ('(无)', '(系统)') and t in t_days:
                    backup[t] = d in t_days[t]
                    t_days[t].add(d)
            return backup

        def unplace(task, d, p, backup):
            campus = get_campus(task['className'][0]) if task['className'] else 'ALL'
            for offset in range(task['duration']):
                for cls in task['className']:
                    if cls in final_grid:
                        final_grid[cls][d][p+offset] = None
                for t in task['teachers']:
                    if t not in ('(无)', '(系统)') and t in t_occ:
                        t_occ[t][d][p+offset] = False
                        t_daily[t][d] -= 1
                if task['subject'] in subj_occ:
                    subj_occ[task['subject']][campus][d][p+offset] -= 1
                    subj_occ[task['subject']]['ALL'][d][p+offset]   -= 1
            for t, had in backup.items():
                if not had and t in t_days:
                    t_days[t].discard(d)

        all_slots = frozenset((d, p) for d in range(5) for p in range(7))
        t_free, cls_free = {}, {}
        for t in teacher_list: t_free[t] = set(all_slots)
        for cls in class_list:
            cls_free[cls] = set()
            for d in range(5):
                for p in range(7):
                    if not safe_cell(final_grid, cls, d, p):
                        cls_free[cls].add((d, p))

        t_remaining = {}
        for task in lessons:
            for t in task['teachers']:
                if t not in ('(无)', '(系统)'):
                    t_remaining[t] = t_remaining.get(t, 0) + task['duration']

        cls_remaining = {cls: 0 for cls in class_list}
        for task in lessons:
            for cls in task['className']:
                cls_remaining[cls] = cls_remaining.get(cls, 0) + task['duration']

        def _update_free_place(task, d, p):
            for offset in range(task['duration']):
                slot = (d, p + offset)
                for cls in task['className']:
                    cls_free.get(cls, set()).discard(slot)
                    cls_remaining[cls] = cls_remaining.get(cls, 0) - 1
                for t in task['teachers']:
                    if t not in ('(无)', '(系统)'):
                        t_free.get(t, set()).discard(slot)
                        t_remaining[t] = t_remaining.get(t, 0) - 1

        def _update_free_unplace(task, d, p):
            for offset in range(task['duration']):
                slot = (d, p + offset)
                for cls in task['className']:
                    if cls in cls_free: cls_free[cls].add(slot)
                    cls_remaining[cls] = cls_remaining.get(cls, 0) + 1
                for t in task['teachers']:
                    if t not in ('(无)', '(系统)'):
                        if t in t_free: t_free[t].add(slot)
                        t_remaining[t] = t_remaining.get(t, 0) + 1

        def _forward_check_ok(task, d, p) -> bool:
            for offset in range(task['duration']):
                slot = (d, p + offset)
                for cls in task['className']:
                    if len(cls_free.get(cls, set())) - 1 < cls_remaining.get(cls, 0) - 1: return False
                for t in task['teachers']:
                    if t in ('(无)', '(系统)'): continue
                    if len(t_free.get(t, set())) - 1 < t_remaining.get(t, 0) - 1: return False
            return True

        def _candidate_slots(task):
            fixed_r = next((r for r in R_WHITE if rule_applies(r, task['subject'], task['teachers'], bzr_list) and len(r['days']) == 1 and len(r['periods']) == 1), None)
            if fixed_r and task.get('isFirst'):
                return [(fixed_r['days'][0], fixed_r['periods'][0])]

            candidate = set(all_slots)
            for cls in task['className']: candidate &= cls_free.get(cls, set())
            for t in task['teachers']:
                if t not in ('(无)', '(系统)'): candidate &= t_free.get(t, set())

            if task.get('_is_sync_group'):
                if task.get('_sync_days') is not None:
                    candidate = {dp for dp in candidate if dp[0] in task.get('_sync_days')}
            else:
                for r in R_CLASS_SYNC:
                    r_classes  = r.get('classes', [])
                    r_subjects = r.get('subjects', [])
                    r_days     = _rule_days(r)
                    if task['subject'] in r_subjects and any(c in r_classes for c in task['className']):
                        if len(r_days) < 5:
                            candidate = {dp for dp in candidate if dp[0] not in r_days}

            if not candidate: return []

            sync_preferred = set()
            for r in R_CLASS_SYNC:
                r_classes = r.get('classes', [])
                if task['subject'] not in r.get('subjects', []): continue
                if not any(cls in r_classes for cls in task['className']): continue
                for peer_cls in r_classes:
                    if peer_cls in task['className']: continue
                    for d in range(5):
                        for p in range(7):
                            peer_cell = safe_cell(final_grid, peer_cls, d, p)
                            if peer_cell and peer_cell.get('subject') == task['subject']:
                                sync_preferred.add((d, p))

            prefer_spread_r = next((r for r in R_CONS if rule_applies(r, task['subject'], task['teachers'], bzr_list) and r.get('mode') == 'prefer_spread'), None)
            spread_weight = prefer_spread_r.get('priority', 3) if prefer_spread_r else 0

            def slot_score(dp):
                d, p = dp
                score = 0.0
                if sync_preferred and dp in sync_preferred: score -= 100
                day_load = sum(sum(1 for pp in range(7) if safe_cell(final_grid, cls, d, pp)) for cls in task['className'] if cls in final_grid)
                score += day_load
                if prefer_spread_r and task['duration'] == 1:
                    for cls in task['className']:
                        if cls not in final_grid: continue
                        same_day_count = sum(1 for pp in range(7) if safe_cell(final_grid, cls, d, pp) and safe_cell(final_grid, cls, d, pp).get('subject') == task['subject'])
                        if same_day_count >= 1: score += 20 * same_day_count * spread_weight
                        prev = safe_cell(final_grid, cls, d, p - 1) if p > 0 else None
                        nxt  = safe_cell(final_grid, cls, d, p + 1) if p < 6 else None
                        if (prev and prev.get('subject') == task['subject']) or (nxt  and nxt.get('subject')  == task['subject']):
                            score += 30 * spread_weight
                score += random.random() * 0.5
                return score

            return sorted(candidate, key=slot_score)

        def solve_greedy() -> bool:
            failed = []
            for task in lessons:
                if _time.time() > _deadline: return False
                placed = False
                for d, p in _candidate_slots(task):
                    if is_valid(task, d, p) and _forward_check_ok(task, d, p):
                        backup = place(task, d, p)
                        _update_free_place(task, d, p)
                        placed = True
                        break
                if not placed:
                    failed.append(task)
            if not failed: return True

            for task in failed:
                if _time.time() > _deadline: return False
                slots = list(_candidate_slots(task))
                if not slots: slots = [(d, p) for d in range(5) for p in range(7)]
                if not task.get('_is_sync_group'):
                    random.shuffle(slots)
                placed = False
                for d, p in slots:
                    if is_valid(task, d, p):
                        place(task, d, p)
                        _update_free_place(task, d, p)
                        placed = True
                        break
                if not placed: return False
            return True

        success = solve_greedy()

        global_fallback_data['lessons'] = lessons
        global_fallback_data['t_occ'] = t_occ
        global_fallback_data['R_BLOCK_all'] = [r.get('data') for r in user_rules if isinstance(r, dict) and r.get('category') == 'block' and isinstance(r.get('data'), dict)]

        return success, _time.time() > _deadline

    # ================= 【核心优化】：蒙特卡洛多重并行推演循环 =================
    success = False
    for p in range(1, 6):
        if _time.time() > _deadline:
            log.append('⏱️ 排课超时（25s），跳过后续退让直接兜底...')
            break
        
        log.append(f'> 正在推演满足优先级 >= P{p} 的排课方案 (启用高速重试引擎)...')
        
        suc = False
        attempts = 0
        # 在规定时间内，疯狂打乱任务顺序重试，只要撞对一次就立刻破局退出
        while _time.time() < _deadline:
            attempts += 1
            suc, timeout = attempt_schedule(p)
            if suc or timeout:
                break
                
        if suc:
            msg = f'✅ 在优先级 >= P{p} 的约束下成功求解！(共推演了 {attempts} 个平行时间线)'
            if p > 1: msg += f'（系统已自动舍弃了 P{p-1} 及以下的规则）'
            log.append(msg)
            success = True
            break

    if not success:
        log.append('🚨 全部降级推演仍存冲突，启动强制兜底模式（课表将标红冲突违规）...')
        for cls in class_list:
            for d in range(5):
                for p in range(7):
                    cell = safe_cell(final_grid, cls, d, p)
                    if cell and not cell.get('isManual'):
                        final_grid[cls][d][p] = None
                        
        lessons = global_fallback_data.get('lessons', [])
        t_occ   = global_fallback_data.get('t_occ', {t: [[False]*7 for _ in range(5)] for t in teacher_list})
        R_BLOCK_all = global_fallback_data.get('R_BLOCK_all', [])

        for task in lessons:
            placed = False
            for d in range(5):
                if placed: break
                for p in range(7):
                    if placed: break
                    can_fit = True
                    for offset in range(task['duration']):
                        if not all(not safe_cell(final_grid, cls, d, p+offset) for cls in task['className'] if cls in final_grid):
                            can_fit = False; break
                        if not all(t in ('(无)', '(系统)') or not t_occ.get(t, [[False]*7]*5)[d][p+offset] for t in task['teachers']):
                            can_fit = False; break
                    if can_fit:
                        for offset in range(task['duration']):
                            for cls in task['className']:
                                if cls in final_grid:
                                    final_grid[cls][d][p+offset] = {'subject': task['subject'], 'teachers': _cell_teachers_for_class(task, cls), 'duration': task['duration'], 'conflicts': [], 'isManual': False}
                            for t in task['teachers']:
                                if t not in ('(无)', '(系统)') and t in t_occ: t_occ[t][d][p+offset] = True
                        placed = True
            if not placed:
                if task.get('_is_sync_group'):
                    for _ in range(task['duration']):
                        single_placed = False
                        for d in range(5):
                            if single_placed: break
                            for p in range(7):
                                if all(not safe_cell(final_grid, cls, d, p) for cls in task['className'] if cls in final_grid):
                                    for cls in task['className']:
                                        if cls in final_grid:
                                            final_grid[cls][d][p] = {'subject': task['subject'], 'teachers': _cell_teachers_for_class(task, cls), 'duration': 1, 'conflicts': ['sync_forced'], 'isManual': False}
                                    single_placed = True
                                    break
                else:
                    for _ in range(task['duration']):
                        single_placed = False
                        for d in range(5):
                            if single_placed: break
                            for p in range(7):
                                if all(not safe_cell(final_grid, cls, d, p) for cls in task['className'] if cls in final_grid):
                                    for cls in task['className']:
                                        if cls in final_grid: final_grid[cls][d][p] = {'subject': task['subject'], 'teachers': _cell_teachers_for_class(task, cls), 'duration': 1, 'conflicts': [], 'isManual': False}
                                    for t in task['teachers']:
                                        if t not in ('(无)', '(系统)') and t in t_occ: t_occ[t][d][p] = True
                                    single_placed = True
                                    break
                        if not single_placed:
                            fd, fp = random.randint(0, 4), random.randint(0, 6)
                            for cls in task['className']:
                                if cls in final_grid: final_grid[cls][fd][fp] = {'subject': task['subject'], 'teachers': _cell_teachers_for_class(task, cls), 'duration': 1, 'conflicts': [], 'isManual': False}
                            
        _mark_conflicts(final_grid, class_list, teacher_list, raw_tasks, bzr_list, R_BLOCK_all, user_rules)
        log.append('⚠️ 强排完成，冲突课已标红（可点「刷新冲突探测」查看详情）')

    return final_grid

def _mark_conflicts(final_grid, class_list, teacher_list, raw_tasks, bzr_list, r_block, user_rules=None):
    DAYS = ['周一', '周二', '周三', '周四', '周五']
    joint_groups: dict = {}
    for rt in raw_tasks:
        if len(rt.get('className', [])) > 1:
            key = (rt['subject'], ','.join(sorted(rt['teachers'])))
            joint_groups.setdefault(key, []).append(frozenset(rt['className']))

    for cls in class_list:
        for d in range(5):
            for p in range(7):
                cell = safe_cell(final_grid, cls, d, p)
                if cell:
                    cell['conflicts'] = []

    for t in teacher_list:
        if t in ('(无)', '(系统)'):
            continue
        for d in range(5):
            for p in range(7):
                active_cls = []
                for cls in class_list:
                    cell = safe_cell(final_grid, cls, d, p)
                    # 【修改】：跳过对体育课的教师分身检测；多班同步合班豁免
                    if cell and t in cell.get('teachers', []) and cell.get('subject') != '体育':
                        if _cell_exempt_teacher_double_booking(cls, cell['subject'], d, user_rules or []):
                            continue
                        active_cls.append(cls)
                if len(active_cls) <= 1:
                    continue

                groups = []  
                for cls in active_cls:
                    cell = safe_cell(final_grid, cls, d, p)
                    subj = cell['subject']
                    t_key = ','.join(sorted(cell.get('teachers', [])))
                    merged = False
                    for g in groups:
                        rep_cls = g[0]
                        rep_cell = safe_cell(final_grid, rep_cls, d, p)
                        rep_subj = rep_cell['subject']
                        rep_key  = ','.join(sorted(rep_cell.get('teachers', [])))
                        if subj == rep_subj and t_key == rep_key:
                            jkey = (subj, t_key)
                            in_same = any(cls in jg and rep_cls in jg for jg in joint_groups.get(jkey, []))
                            if in_same:
                                g.append(cls)
                                merged = True
                                break
                    if not merged:
                        groups.append([cls])

                if len(groups) > 1:
                    group_labels = [g[0] if len(g) == 1 else f'合班({",".join(g)})' for g in groups]
                    msg = f'🔥 [分身] {t} 同时在 {DAYS[d]} 第 {p+1} 节给 {" / ".join(group_labels)} 上课'
                    for cls in active_cls:
                        cell = safe_cell(final_grid, cls, d, p)
                        if cell and msg not in cell['conflicts']:
                            cell['conflicts'].append(msg)

    for cls in class_list:
        for d in range(5):
            for p in range(7):
                cell = safe_cell(final_grid, cls, d, p)
                # 【修改】：跳过对体育课的规则违规检测
                if not cell or cell.get('subject') == '体育':
                    continue
                for r in r_block:
                    if rule_applies(r, cell['subject'], cell.get('teachers', []), bzr_list) \
                            and d in r['days'] and p in r['periods']:
                        msg = f'🚫 [禁排违规] {cls}'
                        if msg not in cell['conflicts']:
                            cell['conflicts'].append(msg)

@app.route('/api/schedule/detect_conflicts', methods=['POST'])
def detect_conflicts():
    data = request.get_json(silent=True) or {}
    final_grid: dict = data.get('finalGrid') or {}
    class_list: list = data.get('classList') or []
    teacher_list: list = data.get('teacherList') or []
    user_rules: list = data.get('userRules', [])
    raw_tasks: list = data.get('rawTasks', [])
    bzr_list: list = data.get('bzrList', [])

    for cls in class_list:
        ensure_class_week(final_grid, cls)

    DAYS = ['周一', '周二', '周三', '周四', '周五']
    R_BLOCK = [
        r['data'] for r in user_rules
        if isinstance(r, dict) and r.get('category') == 'block' and isinstance(r.get('data'), dict)
    ]
    error_list = []

    for cls in class_list:
        for d in range(5):
            for p in range(7):
                cell = safe_cell(final_grid, cls, d, p)
                if cell:
                    cell['conflicts'] = []

    joint_groups_dc: dict = {}
    for rt in raw_tasks:
        if len(rt.get('className', [])) > 1:
            jkey = (rt['subject'], ','.join(sorted(rt['teachers'])))
            joint_groups_dc.setdefault(jkey, []).append(frozenset(rt['className']))

    for t in teacher_list:
        if t in ('(无)', '(系统)'):
            continue
        for d in range(5):
            for p in range(7):
                # 过滤体育课；多班同步（合班日）豁免教师分身检测
                active_cls = []
                for cls in class_list:
                    cell = safe_cell(final_grid, cls, d, p)
                    if not cell or t not in cell.get('teachers', []) or cell.get('subject') == '体育':
                        continue
                    if _cell_exempt_teacher_double_booking(cls, cell.get('subject'), d, user_rules):
                        continue
                    active_cls.append(cls)
                if len(active_cls) <= 1:
                    continue
                groups = []
                for cls in active_cls:
                    cell = safe_cell(final_grid, cls, d, p)
                    subj   = cell['subject']
                    t_key  = ','.join(sorted(cell.get('teachers', [])))
                    merged = False
                    for g in groups:
                        rep_cell = safe_cell(final_grid, g[0], d, p)
                        if rep_cell['subject'] == subj and ','.join(sorted(rep_cell.get('teachers',[]))) == t_key:
                            jkey = (subj, t_key)
                            if any(cls in jg and g[0] in jg for jg in joint_groups_dc.get(jkey, [])):
                                g.append(cls)
                                merged = True
                                break
                    if not merged:
                        groups.append([cls])
                if len(groups) > 1:
                    labels = [g[0] if len(g)==1 else f'合班({",".join(g)})' for g in groups]
                    msg = f'🔥 [分身] {t} 同时在 {DAYS[d]} 第 {p+1} 节给 {" / ".join(labels)} 上课'
                    error_list.append(msg)
                    for cls in active_cls:
                        cell = safe_cell(final_grid, cls, d, p)
                        if cell and msg not in cell['conflicts']:
                            cell['conflicts'].append(msg)

    for cls in class_list:
        for d in range(5):
            for p in range(7):
                cell = safe_cell(final_grid, cls, d, p)
                # 【修改】：校验禁排等规则时过滤掉体育课
                if not cell or cell.get('subject') == '体育':
                    continue
                for r in R_BLOCK:
                    if rule_applies(r, cell['subject'], cell.get('teachers', []), bzr_list) \
                            and d in r['days'] and p in r['periods']:
                        msg = f'🚫 [禁排违规] {cls}'
                        if msg not in cell['conflicts']:
                            cell['conflicts'].append(msg)
                            error_list.append(msg)

    return jsonify(finalGrid=final_grid, conflicts=error_list)

# ─────────────────────────────────────────────
# 课表 xlsx 导入 / 导出
# ─────────────────────────────────────────────

@app.route('/api/schedule/import_xlsx', methods=['POST'])
def schedule_import_xlsx():
    if 'file' not in request.files:
        return jsonify(success=False, message='未收到上传文件 (字段名应为 file)'), 400
    f = request.files['file']
    if not f.filename:
        return jsonify(success=False, message='上传文件名为空'), 400

    # 【新增】：获取前端传来的现有 rawTasks（人事安排）
    raw_tasks_str = request.form.get('rawTasks')
    existing_tasks = []
    if raw_tasks_str:
        try:
            existing_tasks = json.loads(raw_tasks_str)
        except Exception:
            pass

    try:
        # 将 existing_tasks 一并交给底层解析
        result = schedule_xlsx.import_xlsx(f.read(), existing_tasks=existing_tasks)
    except Exception as e:
        logger.exception('解析 xlsx 失败')
        return jsonify(success=False, message=f'解析失败: {e}'), 400

    return jsonify(success=True, **result)


@app.route('/api/template/hr_xlsx', methods=['GET'])
def download_hr_template_xlsx():
    """下载人事 Excel 空白模板（与「导入人事 Excel」格式一致）。"""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'static', '人事导入模板.xlsx')
    if not os.path.isfile(path):
        logger.error('人事模板缺失: %s', path)
        return jsonify(success=False, message='服务器上未找到人事模板文件'), 404
    return send_file(
        path,
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        as_attachment=True,
        download_name='人事导入模板.xlsx',
    )


@app.route('/api/schedule/export_xlsx', methods=['POST'])
def schedule_export_xlsx():
    data = request.get_json(silent=True) or {}
    final_grid = data.get('finalGrid') or {}
    if not final_grid:
        return jsonify(success=False, message='没有课表数据可导出'), 400

    class_list = data.get('classList') or list(final_grid.keys())
    bzr_map    = data.get('bzrMap')    or {}
    raw_tasks  = data.get('rawTasks')  or []
    grade_label = data.get('gradeLabel') or '初一'
    classes_for_teacher_scan = data.get('classesForTeacherScan')
    teacher_filter = data.get('teacherFilter')

    try:
        xlsx_bytes = schedule_xlsx.export_xlsx(
            final_grid,
            class_list=class_list,
            bzr_map=bzr_map,
            raw_tasks=raw_tasks,
            grade_label=grade_label,
            classes_for_teacher_scan=classes_for_teacher_scan,
            teacher_filter=teacher_filter,
        )
    except Exception as e:
        logger.exception('导出 xlsx 失败')
        return jsonify(success=False, message=f'导出失败: {e}'), 500

    filename = f"课表_{datetime.now().strftime('%Y%m%d')}.xlsx"
    return send_file(
        io.BytesIO(xlsx_bytes),
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        as_attachment=True,
        download_name=filename,
    )


# ─────────────────────────────────────────────
# 课表版本管理 API
# ─────────────────────────────────────────────

@app.route('/api/versions/save', methods=['POST'])
def version_save():
    d = request.get_json(silent=True) or {}
    version_name = (d.get('versionName') or '').strip()
    description  = (d.get('description')  or '').strip()
    # 优先取请求头中的用户名，其次取 body 里的 createdBy
    created_by   = (request.headers.get('X-Username') or d.get('createdBy') or 'admin').strip()
    state        = d.get('state')

    if not version_name:
        return jsonify(success=False, message='版本名称不能为空')
    if not state:
        return jsonify(success=False, message='没有课表数据可保存')

    mysql_err = ensure_mysql_schema()
    if not mysql_err:
        created_at = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        conn = _get_db()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    'INSERT INTO schedule_versions (version_name, created_by, created_at, description, state_data) '
                    'VALUES (%s, %s, %s, %s, %s)',
                    (version_name, created_by, created_at, description,
                     json.dumps(state, ensure_ascii=False))
                )
                new_id = cur.lastrowid
            conn.commit()
        finally:
            conn.close()
    else:
        new_id = _file_version_save(version_name, description, created_by, state)

    return jsonify(success=True, id=new_id,
                   message=f'版本「{version_name}」保存成功')


@app.route('/api/versions/list', methods=['GET'])
def version_list():
    username = (request.headers.get('X-Username') or '').strip()
    mysql_err = ensure_mysql_schema()
    if not mysql_err:
        conn = _get_db()
        try:
            with conn.cursor() as cur:
                if username:
                    cur.execute(
                        'SELECT id, version_name, created_by, created_at, description '
                        'FROM schedule_versions WHERE created_by = %s ORDER BY id DESC',
                        (username,)
                    )
                else:
                    cur.execute(
                        'SELECT id, version_name, created_by, created_at, description '
                        'FROM schedule_versions ORDER BY id DESC'
                    )
                rows = cur.fetchall()
        finally:
            conn.close()
        return jsonify(success=True, versions=rows)
    else:
        rows = _file_version_list(username=username)
        return jsonify(success=True, versions=rows)


@app.route('/api/versions/restore', methods=['POST'])
def version_restore():
    d = request.get_json(silent=True) or {}
    version_id = d.get('id')
    username = (request.headers.get('X-Username') or '').strip()
    if not version_id:
        return jsonify(success=False, message='缺少版本 ID')

    mysql_err = ensure_mysql_schema()
    if not mysql_err:
        conn = _get_db()
        try:
            with conn.cursor() as cur:
                cur.execute('SELECT * FROM schedule_versions WHERE id = %s', (version_id,))
                row = cur.fetchone()
        finally:
            conn.close()
        if not row:
            return jsonify(success=False, message='版本不存在')
        if username and row['created_by'] != username:
            return jsonify(success=False, message='无权限回滚他人的版本'), 403
        state = json.loads(row['state_data'])
        version_name = row['version_name']
    else:
        row = _file_version_get(int(version_id))
        if not row:
            return jsonify(success=False, message='版本不存在')
        if username and row.get('created_by') != username:
            return jsonify(success=False, message='无权限回滚他人的版本'), 403
        state = row['state_data']
        version_name = row['version_name']

    return jsonify(success=True, state=state,
                   versionName=version_name,
                   message=f'已回滚到版本「{version_name}」')


@app.route('/api/versions/delete', methods=['POST'])
def version_delete():
    d = request.get_json(silent=True) or {}
    version_id = d.get('id')
    username = (request.headers.get('X-Username') or '').strip()
    if not version_id:
        return jsonify(success=False, message='缺少版本 ID')

    mysql_err = ensure_mysql_schema()
    if not mysql_err:
        conn = _get_db()
        try:
            # 先查归属再删除
            with conn.cursor() as cur:
                cur.execute(
                    'SELECT created_by FROM schedule_versions WHERE id = %s', (version_id,)
                )
                row = cur.fetchone()
            if not row:
                return jsonify(success=False, message='版本不存在')
            if username and row['created_by'] != username:
                return jsonify(success=False, message='无权限删除他人的版本'), 403
            with conn.cursor() as cur:
                cur.execute('DELETE FROM schedule_versions WHERE id = %s', (version_id,))
            conn.commit()
        finally:
            conn.close()
    else:
        row = _file_version_get(int(version_id))
        if row and username and row.get('created_by') != username:
            return jsonify(success=False, message='无权限删除他人的版本'), 403
        _file_version_delete(int(version_id))

    return jsonify(success=True)


# ─────────────────────────────────────────────
# 用户认证 & 状态持久化接口（本地文件实现）
# ─────────────────────────────────────────────

# ─────────────────────────────────────────────
# 用户管理：优先 MySQL，降级到带文件锁的 JSON 文件
# ─────────────────────────────────────────────

import fcntl  # Linux/Mac 文件锁，解决多 worker 并发写问题

_DEFAULT_ADMIN_PASSWORD = os.environ.get('ADMIN_DEFAULT_PASSWORD') or secrets.token_urlsafe(32)
_DEFAULT_ADMIN = {'username': 'admin', 'role': 'admin',
                  'password': _DEFAULT_ADMIN_PASSWORD, 'bound_teacher': ''}


def _load_users() -> list:
    """从 MySQL 读取用户列表；MySQL 不可用时降级到 JSON 文件（容错损坏）。"""
    err = ensure_mysql_schema()
    if not err:
        try:
            conn = _get_db()
            try:
                with conn.cursor() as cur:
                    cur.execute('SELECT username, password, role, bound_teacher FROM users')
                    rows = cur.fetchall()
            finally:
                conn.close()
            if rows:
                return list(rows)
            # 表为空时，尝试从文件迁移一次
            file_users = _load_users_from_file()
            if file_users:
                _migrate_users_to_mysql(file_users)
                return file_users
            return [_DEFAULT_ADMIN]
        except Exception as e:
            logger.warning('_load_users MySQL 读取失败，降级到文件: %s', e)
    return _load_users_from_file()


def _load_users_from_file() -> list:
    """读取 JSON 文件，容忍损坏（损坏时返回默认管理员）。"""
    if not os.path.exists(USERS_FILE):
        return [_DEFAULT_ADMIN]
    try:
        with open(USERS_FILE, 'r', encoding='utf-8') as f:
            fcntl.flock(f, fcntl.LOCK_SH)
            try:
                return json.load(f)
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)
    except (json.JSONDecodeError, ValueError) as e:
        logger.error('paike_users.json 损坏，备份后重建: %s', e)
        # 备份损坏文件
        import shutil
        shutil.copy(USERS_FILE, USERS_FILE + '.bak')
        return [_DEFAULT_ADMIN]
    except Exception as e:
        logger.error('读取 paike_users.json 失败: %s', e)
        return [_DEFAULT_ADMIN]


def _save_users_to_file(users: list) -> None:
    """带文件锁写入 JSON，防止多进程并发损坏。"""
    with open(USERS_FILE, 'w', encoding='utf-8') as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            json.dump(users, f, ensure_ascii=False, indent=2)
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def _migrate_users_to_mysql(users: list) -> None:
    """将 JSON 文件里的用户一次性迁移到 MySQL。"""
    try:
        conn = _get_db()
        try:
            with conn.cursor() as cur:
                for u in users:
                    cur.execute(
                        '''INSERT IGNORE INTO users (username, password, role, bound_teacher)
                           VALUES (%s, %s, %s, %s)''',
                        (u.get('username'), u.get('password'),
                         u.get('role', 'teacher'), u.get('bound_teacher', ''))
                    )
            conn.commit()
            logger.info('用户数据已从 JSON 文件迁移到 MySQL，共 %d 条', len(users))
        finally:
            conn.close()
    except Exception as e:
        logger.warning('用户迁移到 MySQL 失败: %s', e)


def _get_user(username: str) -> Optional[dict]:
    """按用户名查单个用户。"""
    err = ensure_mysql_schema()
    if not err:
        try:
            conn = _get_db()
            try:
                with conn.cursor() as cur:
                    cur.execute(
                        'SELECT username, password, role, bound_teacher FROM users WHERE username=%s',
                        (username,)
                    )
                    return cur.fetchone()
            finally:
                conn.close()
        except Exception as e:
            logger.warning('_get_user MySQL 失败: %s', e)
    # 文件降级
    for u in _load_users_from_file():
        if u.get('username') == username:
            return u
    return None


def _create_user(username: str, password: str, role: str) -> None:
    """创建新用户。"""
    err = ensure_mysql_schema()
    if not err:
        try:
            conn = _get_db()
            try:
                with conn.cursor() as cur:
                    cur.execute(
                        '''INSERT INTO users (username, password, role, bound_teacher)
                           VALUES (%s, %s, %s, '')''',
                        (username, password, role)
                    )
                conn.commit()
                return
            finally:
                conn.close()
        except Exception as e:
            logger.warning('_create_user MySQL 失败，降级到文件: %s', e)
    # 文件降级（带锁）
    users = _load_users_from_file()
    users.append({'username': username, 'password': password,
                  'role': role, 'bound_teacher': ''})
    _save_users_to_file(users)


def _update_bound_teacher(username: str, bound_teacher: str) -> None:
    """更新用户绑定的教师名。"""
    err = ensure_mysql_schema()
    if not err:
        try:
            conn = _get_db()
            try:
                with conn.cursor() as cur:
                    cur.execute(
                        'UPDATE users SET bound_teacher=%s WHERE username=%s',
                        (bound_teacher, username)
                    )
                conn.commit()
                return
            finally:
                conn.close()
        except Exception as e:
            logger.warning('_update_bound_teacher MySQL 失败，降级到文件: %s', e)
    # 文件降级（带锁）
    users = _load_users_from_file()
    for u in users:
        if u.get('username') == username:
            u['bound_teacher'] = bound_teacher
    _save_users_to_file(users)


@app.route('/api/login', methods=['POST'])
def login():
    d = request.get_json(silent=True) or {}
    username = (d.get('username') or '').strip()
    password = (d.get('password') or '').strip()
    user = _get_user(username)
    if user and user.get('password') == password:
        return jsonify(success=True, user={k: v for k, v in user.items() if k != 'password'})
    return jsonify(success=False, message='用户名或密码错误')


ADMIN_INVITE_CODE = os.environ.get('ADMIN_INVITE_CODE', '')


@app.route('/api/register', methods=['POST'])
def register():
    d = request.get_json(silent=True) or {}
    username = (d.get('username') or '').strip()
    password = (d.get('password') or '').strip()
    invite_code = (d.get('inviteCode') or '').strip()

    if not username or not password:
        return jsonify(success=False, message='用户名或密码不能为空')
    if _get_user(username):
        return jsonify(success=False, message='用户名已存在')

    if invite_code:
        if invite_code != ADMIN_INVITE_CODE:
            return jsonify(success=False, message='邀请码错误')
        role = 'admin'
    else:
        role = 'teacher'

    _create_user(username, password, role)
    role_label = '管理员' if role == 'admin' else '普通教师'
    return jsonify(success=True, message=f'注册成功，角色：{role_label}')


@app.route('/api/users', methods=['GET'])
def get_users():
    users = _load_users()
    return jsonify(users=[{k: v for k, v in u.items() if k != 'password'} for u in users])


@app.route('/api/bind_user', methods=['POST'])
def bind_user():
    d = request.get_json(silent=True) or {}
    _update_bound_teacher(
        d.get('username', ''),
        d.get('bound_teacher', '')
    )
    return jsonify(success=True)


def _state_file_for(username: str) -> str:
    """返回该用户的 JSON 兜底文件路径（MySQL 不可用时使用）。"""
    safe = re.sub(r'[^\w\-]', '_', username) if username else 'unknown'
    return f'paike_state_{safe}.json'


@app.route('/api/save_state', methods=['POST'])
def save_state():
    d = request.get_json(silent=True) or {}
    if 'state' not in d:
        return jsonify(success=False, message='缺少 state'), 400
    username = (request.headers.get('X-Username') or '').strip() or 'unknown'
    state_json = json.dumps(d['state'], ensure_ascii=False)
    now = datetime.now()

    # 优先写 MySQL
    err = ensure_mysql_schema()
    if not err:
        try:
            conn = _get_db()
            try:
                with conn.cursor() as cur:
                    cur.execute(
                        '''INSERT INTO user_states (username, state, updated_at)
                           VALUES (%s, %s, %s)
                           ON DUPLICATE KEY UPDATE state=%s, updated_at=%s''',
                        (username, state_json, now, state_json, now),
                    )
                conn.commit()
            finally:
                conn.close()
            return jsonify(success=True)
        except Exception as e:
            logger.warning('save_state MySQL 写入失败，降级到文件: %s', e)

    # 兜底：写入该用户专属 JSON 文件
    with open(_state_file_for(username), 'w', encoding='utf-8') as f:
        f.write(state_json)
    return jsonify(success=True)


@app.route('/api/load_state', methods=['GET'])
def load_state():
    username = (request.headers.get('X-Username') or '').strip() or 'unknown'

    # 优先从 MySQL 读取
    err = ensure_mysql_schema()
    if not err:
        try:
            conn = _get_db()
            try:
                with conn.cursor() as cur:
                    cur.execute(
                        'SELECT state FROM user_states WHERE username=%s', (username,)
                    )
                    row = cur.fetchone()
            finally:
                conn.close()
            if row:
                return jsonify(success=True, state=json.loads(row['state']))
            return jsonify(success=False)
        except Exception as e:
            logger.warning('load_state MySQL 读取失败，降级到文件: %s', e)

    # 兜底：读取该用户专属 JSON 文件
    path = _state_file_for(username)
    if os.path.exists(path):
        with open(path, 'r', encoding='utf-8') as f:
            return jsonify(success=True, state=json.load(f))
    return jsonify(success=False)


# ─────────────────────────────────────────────
# 使用说明文档
# ─────────────────────────────────────────────

MANUAL_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'static', '使用说明.docx')


@app.route('/api/manual', methods=['GET'])
def get_manual():
    """下载使用说明 Word 文档。"""
    if not os.path.isfile(MANUAL_FILE):
        return jsonify(success=False, message='使用说明文档尚未上传'), 404
    return send_file(
        MANUAL_FILE,
        mimetype='application/vnd.openxmlformats-officedocument.wordprocessingml.document',
        as_attachment=True,
        download_name='使用说明.docx',
    )


@app.route('/api/manual/raw', methods=['GET'])
def get_manual_raw():
    """以二进制流返回使用说明文档（供前端预览用）。"""
    if not os.path.isfile(MANUAL_FILE):
        return jsonify(success=False, message='使用说明文档尚未上传'), 404
    return send_file(
        MANUAL_FILE,
        mimetype='application/vnd.openxmlformats-officedocument.wordprocessingml.document',
        as_attachment=False,
    )


@app.route('/api/manual', methods=['POST'])
def upload_manual():
    """上传/替换使用说明文档。"""
    if 'file' not in request.files:
        return jsonify(success=False, message='未收到上传文件'), 400
    f = request.files['file']
    if not f.filename:
        return jsonify(success=False, message='文件名为空'), 400
    if not f.filename.lower().endswith('.docx'):
        return jsonify(success=False, message='仅支持 .docx 格式'), 400
    f.save(MANUAL_FILE)
    return jsonify(success=True, message='使用说明上传成功')


@app.route('/api/manual/exists', methods=['GET'])
def manual_exists():
    """检查使用说明文档是否已上传。"""
    return jsonify(exists=os.path.isfile(MANUAL_FILE))


# ─────────────────────────────────────────────
# 静态页面
# ─────────────────────────────────────────────

@app.route('/')
def index():
    return send_from_directory('.', 'index.html')


if __name__ == '__main__':
    app.run(debug=True, port=5000, host='0.0.0.0')