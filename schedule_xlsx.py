#!/usr/bin/env python3
"""
课表 xlsx 导入/导出模块

负责在「finalGrid (前端/后端通用的二维课表 dict)」与「学校通用 xlsx 课表」之间互转。

xlsx 格式约定（与 2025-2026 学年下学期初一课表保持一致）：

* 单 sheet，所有内容拼贴在一张表里
* 上半部分「班级课表区」：每行块 3 个班级横向并排，每 10 行一组
    - 列布局: A-J (第1班) / L-U (第2班) / W-AF (第3班)
    - 每个班块 10 行: 表头(初一/N/师:/班主任/4月7日/开始) + 周/上下午 + 早/1..7
      + 一二三四五 5 天 + 1 行间隔
    - 单元格写单字科目缩写: 语数英政历地生信体音美健自班 ...
* 下半部分「教师个人课表区」: 每行块 3 位教师并排，第一列额外多了一个「科目」列
    - 单元格写带圈/带前缀班号: -1 -2 ... -9, -⒑ -⒒ ... -⒛, -① -② ...
    - 表示该老师那节课在哪个班上课
    - 我们「只导出，不导入」教师区(导入会忽略它)

为方便日后扩展，所有「科目缩写表」「班号字符表」「列布局常量」都集中放在本文件顶部。
"""

from __future__ import annotations

import io
import re
from collections import defaultdict, OrderedDict
from typing import Any, Dict, List, Optional, Tuple

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Border, Font, Side
from openpyxl.utils import get_column_letter


# ─────────────────────────────────────────────
# 常量: 科目缩写 ↔ 全称
# ─────────────────────────────────────────────
# 单字 → 全称。导入时用。
SUBJECT_ABBR_TO_FULL: "OrderedDict[str, str]" = OrderedDict([
    ("语", "语文"),
    ("数", "数学"),
    ("英", "英语"),
    ("政", "道德与法治"),
    ("历", "历史"),
    ("地", "地理"),
    ("生", "生物"),
    ("物", "物理"),   # 预留: 初二
    ("化", "化学"),   # 预留: 初三
    ("信", "信息技术"),
    ("体", "体育"),
    ("音", "音乐"),
    ("美", "美术"),
    ("健", "心理健康"),
    ("自", "自习"),
    ("班", "班会"),
])

# 全称 → 单字。导出时用。自动反转。
SUBJECT_FULL_TO_ABBR: Dict[str, str] = {v: k for k, v in SUBJECT_ABBR_TO_FULL.items()}


# ─────────────────────────────────────────────
# 常量: 教师区班号编码字符表
# ─────────────────────────────────────────────
# 教师区单元格里的班号有三套字符:
#   1-9       : 半角阿拉伯数字     "-1" "-2" ... "-9"
#   10-20     : 带括号汉字数字     "-⒑" "-⒒" "-⒓" "-⒔" "-⒕" "-⒖" "-⒗" "-⒘" "-⒙" "-⒚" "-⒛"
#   21-24..   : 带圈数字           "-①" "-②" "-③" "-④" ...
# 全部都带「-」前缀。
#
# 我们做一张「班号 → 字符」的映射表(导出用),反向表导入时备用(虽然我们暂不导入教师区)。
_CLASS_NUM_CHARS: Dict[int, str] = {}
# 1..9
for _i in range(1, 10):
    _CLASS_NUM_CHARS[_i] = str(_i)
# 10..20: ⒑⒒⒓⒔⒕⒖⒗⒘⒙⒚⒛  (Unicode PARENTHESIZED NUMBER TEN..TWENTY, U+2491..U+249B)
for _i, _ch in enumerate("⒑⒒⒓⒔⒕⒖⒗⒘⒙⒚⒛", start=10):
    _CLASS_NUM_CHARS[_i] = _ch
# 21..50: ①②③..  (CIRCLED DIGIT ONE..., 但①是 U+2460 = 1; 我们这里用作 21 起的偏移)
# 注意原文件用 ①=21,②=22,③=23,④=24 这种映射,我们沿用
for _i, _ch in enumerate("①②③④⑤⑥⑦⑧⑨⑩⑪⑫⑬⑭⑮⑯⑰⑱⑲⑳", start=21):
    _CLASS_NUM_CHARS[_i] = _ch


def class_num_to_char(num: int) -> str:
    """把班号(整数)转成教师区使用的字符。范围外回退为 '(num)'。"""
    return _CLASS_NUM_CHARS.get(num, f"({num})")


# ─────────────────────────────────────────────
# 常量: 班级区列布局
# ─────────────────────────────────────────────
# 每行块 3 个班横排,每个班占用的列范围 (1-indexed, openpyxl 风格)
# 块 1: A(1)..J(10)        班号列=C(3), 班主任列=E(5), 课表数据起始列=C(3)
# 块 2: L(12)..U(21)       班号列=N(14), 班主任列=P(16), 课表数据起始列=N(14)
# 块 3: W(23)..AF(32)      班号列=Y(25), 班主任列=AA(27), 课表数据起始列=Y(25)
CLASS_BLOCK_COLS: List[Dict[str, int]] = [
    {"label": 1,  "num": 3,  "bzr": 5,  "weekday_label": 1,  "data_start": 2},   # A..J,  早=B
    {"label": 12, "num": 14, "bzr": 16, "weekday_label": 12, "data_start": 13},  # L..U,  早=M
    {"label": 23, "num": 25, "bzr": 27, "weekday_label": 23, "data_start": 24},  # W..AF, 早=X
]
# data_start 对应「早」列;早+1..7 共 8 列。我们的 finalGrid 只有节次 1..7(7 列),
# 所以实际写课程的列范围是 data_start+1 .. data_start+7。

# 教师区列布局: 同上 3 列分布,但每个块多了一个最左侧的「科目」列(label 列正前 1 格)
# 而且整体右边多 1 列(第 8 节)。
TEACHER_BLOCK_COLS: List[Dict[str, int]] = [
    {"label": 1,  "subject": 1, "school": 2,  "name": 5,  "data_start": 2, "data_end": 10},  # A..J
    {"label": 12, "subject": 12, "school": 13, "name": 16, "data_start": 13, "data_end": 21}, # L..U
    {"label": 23, "subject": 23, "school": 24, "name": 27, "data_start": 24, "data_end": 32}, # W..AF
]

# 一个班级行块的高度(行数)
CLASS_BLOCK_HEIGHT = 10
# 一个教师行块的高度
TEACHER_BLOCK_HEIGHT = 12

WEEKDAY_LABELS = ["一", "二", "三", "四", "五"]
PERIOD_HEADERS = ["早", "1", "2", "3", "4", "5", "6", "7"]
PERIOD_HEADERS_TEACHER = ["早", "1", "2", "3", "4", "5", "6", "7", "8"]


# ─────────────────────────────────────────────
# 工具
# ─────────────────────────────────────────────
# --- 新增：处理表格中别名的兼容匹配 ---
def _match_subject(s1: str, s2: str) -> bool:
    if not s1 or not s2: return False
    if s1 == s2: return True
    aliases = [
        {"道德与法治", "政治", "道法"},
        {"心理健康", "健康", "心理"},
        {"信息技术", "信息", "微机"},
    ]
    for a in aliases:
        if s1 in a and s2 in a: return True
    return False

def get_teachers_for_class_subject(cls_name: str, subject_full: str, existing_tasks: list) -> list:
    for t in existing_tasks:
        if cls_name in t.get("className", []):
            if _match_subject(t.get("subject"), subject_full):
                return t.get("teachers", [])
    return []


def _resolve_cls_name_by_bzr(bzr: str, existing_tasks: List[Dict[str, Any]]) -> Optional[str]:
    """通过班主任姓名在 existing_tasks 中反查真实班级名。

    当课表序号（1/2/3）与人事文件班号（25/26/27）不一致时，
    用班主任姓名作为桥梁找到对应班级。
    """
    if not bzr or not existing_tasks:
        return None
    counts: Dict[str, int] = defaultdict(int)
    for t in existing_tasks:
        if bzr in t.get("teachers", []):
            for cn in t.get("className", []):
                counts[cn] += 1
    if not counts:
        return None
    return max(counts, key=lambda c: counts[c])
# -----------------------------------

def _norm(s: Any) -> str:
    """单元格值规范化为字符串。None/空白/数字都处理掉。"""
    if s is None:
        return ""
    return str(s).strip()


def _cell_text_width_units(value: Any) -> float:
    """估算单元格在 Excel 中需要的列宽（openpyxl 列宽单位约为默认字体下单字符宽度；中文等宽字按约 2 倍计）。"""
    if value is None:
        return 0.0
    t = str(value)
    if not t.strip():
        return 0.0
    w = 0.0
    for ch in t:
        if ord(ch) < 128:
            w += 1.05
        else:
            w += 2.05
    return w + 1.5


def _autofit_sheet_columns(ws: Any, max_col: int = 32, min_width: float = 3.0, max_width: float = 52.0) -> None:
    """根据已写入单元格内容，为各列设置宽度。"""
    max_row = ws.max_row or 1
    for col_idx in range(1, max_col + 1):
        letter = get_column_letter(col_idx)
        best = min_width
        for row in range(1, max_row + 1):
            cell = ws.cell(row=row, column=col_idx)
            v = cell.value
            if v is None:
                continue
            tw = _cell_text_width_units(v)
            if tw > best:
                best = tw
        ws.column_dimensions[letter].width = min(best, max_width)


def _extract_grade(cls_name: str) -> str:
    """从班级名称中提取年级前缀，如 '初一1班' → '初一'，'高二3班' → '高二'，'一年级1班' → '一年级'。"""
    m = re.match(r'^(初[一二三]|高[一二三]|[一二三四五六七八九]年级|\d+年级)', cls_name)
    return m.group(1) if m else ''


def _parse_class_name(grade: str, num: Any) -> str:
    """把表头里的 ('初一', 1) 拼成 '初一1班'。"""
    n = _norm(num)
    if not n:
        return ""
    # 数字单元格可能是 '1' 也可能是 1.0
    try:
        n = str(int(float(n)))
    except (TypeError, ValueError):
        pass
    return f"{_norm(grade)}{n}班"


def _abbr_to_subject(abbr: str) -> Optional[str]:
    """单字 → 全称。无法识别返回 None。"""
    abbr = _norm(abbr)
    if not abbr:
        return None
    # 取首字符,容错"班会"这种被人手填了两字的情况
    ch = abbr[0]
    return SUBJECT_ABBR_TO_FULL.get(ch)


def _subject_to_abbr(subject: str) -> str:
    """全称 → 单字。无法识别原样返回(取首字)。"""
    if not subject:
        return ""
    return SUBJECT_FULL_TO_ABBR.get(subject, subject[0])


# ─────────────────────────────────────────────
# 导入: xlsx → finalGrid + 推导 rawTasks/classList/...
# ─────────────────────────────────────────────

def import_xlsx(file_bytes: bytes, existing_tasks: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    wb = load_workbook(io.BytesIO(file_bytes), data_only=True)
    ws = wb[wb.sheetnames[0]]
    max_row = ws.max_row

    final_grid: Dict[str, List[List[Optional[Dict[str, Any]]]]] = {}
    class_list: List[str] = []
    bzr_map: Dict[str, str] = {}
    subject_set = set()
    warnings: List[str] = []

    row = 1
    while row <= max_row:
        block_found_any = False
        for blk in CLASS_BLOCK_COLS:
            label = _norm(ws.cell(row=row, column=blk["label"]).value)
            num   = _norm(ws.cell(row=row, column=blk["num"]).value)
            if not label or not num:
                continue
            if not re.match(r"^[初高].$", label) and not re.match(r"^\d+年级$", label):
                continue
            try:
                int(float(num))
            except (TypeError, ValueError):
                continue

            cls_name = _parse_class_name(label, num)
            bzr      = _norm(ws.cell(row=row, column=blk["bzr"]).value)

            # 当课表序号与人事文件班号不一致时（如课表写 1/2/3 但人事文件是 25/26/27），
            # 通过班主任姓名反查真实班级名
            if existing_tasks and bzr:
                existing_cls_names = {cn for t in existing_tasks for cn in t.get("className", [])}
                if cls_name not in existing_cls_names:
                    resolved = _resolve_cls_name_by_bzr(bzr, existing_tasks)
                    if resolved:
                        cls_name = resolved

            if cls_name in final_grid:
                warnings.append(f"班级 {cls_name} 重复出现,已忽略后一次")
                continue

            class_list.append(cls_name)
            if bzr: bzr_map[cls_name] = bzr

            grid = [[None] * 7 for _ in range(5)]
            data_start_col = blk["data_start"]
            for d in range(5):
                weekday_row = row + 3 + d  
                for p in range(7):
                    col = data_start_col + 1 + p
                    abbr = _norm(ws.cell(row=weekday_row, column=col).value)
                    if not abbr:
                        continue
                    full = _abbr_to_subject(abbr)
                    if not full:
                        warnings.append(f"班级 {cls_name} 周{WEEKDAY_LABELS[d]}第{p+1}节: 无法识别科目 '{abbr}'")
                        continue
                    
                    # 【核心修改】：通过人事安排匹配老师
                    teachers = []
                    if existing_tasks:
                        teachers = get_teachers_for_class_subject(cls_name, full, existing_tasks)
                        
                    grid[d][p] = {
                        "subject":   full,
                        "teachers":  teachers,  # 现在这里不再是空数组了
                        "duration":  1,
                        "conflicts": [],
                        "isManual":  False,
                    }
                    subject_set.add(full)

            final_grid[cls_name] = grid
            block_found_any = True

        if not block_found_any:
            break
        row += CLASS_BLOCK_HEIGHT

    # 如果传了已有的人事任务，直接复用其教师等名单，否则再自己反推
    if existing_tasks:
        raw_tasks = existing_tasks
        teacher_set = set()
        for t in raw_tasks:
            for tch in t.get("teachers", []):
                if tch and tch not in ('(无)', '(系统)'):
                    teacher_set.add(tch)
        teacher_list = list(teacher_set)
        for t in raw_tasks:
            if t.get("subject"):
                subject_set.add(t.get("subject"))
    else:
        raw_tasks_map: Dict[Tuple[str, str], int] = defaultdict(int)
        for cls in class_list:
            for d in range(5):
                for p in range(7):
                    cell = final_grid[cls][d][p]
                    if cell: raw_tasks_map[(cls, cell["subject"])] += 1
        raw_tasks = [{"className": [cls], "subject": subj, "teachers": [], "periods": p} for (cls, subj), p in raw_tasks_map.items()]
        teacher_list = []

    return {
        "finalGrid":   final_grid,
        "classList":   class_list,
        "subjectList": sorted(subject_set, key=lambda s: list(SUBJECT_ABBR_TO_FULL.values()).index(s) if s in SUBJECT_ABBR_TO_FULL.values() else 999),
        "bzrList":     list(bzr_map.values()),
        "bzrMap":      bzr_map,
        "rawTasks":    raw_tasks,
        "teacherList": teacher_list,
        "warnings":    warnings,
    }

# ─────────────────────────────────────────────
# 导出: finalGrid (+ rawTasks/bzrMap) → xlsx 字节
# ─────────────────────────────────────────────

def export_xlsx(
    final_grid: Dict[str, List[List[Optional[Dict[str, Any]]]]],
    class_list: Optional[List[str]] = None,
    bzr_map: Optional[Dict[str, str]] = None,
    raw_tasks: Optional[List[Dict[str, Any]]] = None,
    grade_label: str = "初一",
    school_label: str = "学校名",
    start_date_label: str = "4月7日",
    classes_for_teacher_scan: Optional[List[str]] = None,
    teacher_filter: Optional[List[str]] = None,
) -> bytes:
    """
    把 finalGrid 写成 xlsx,完整还原原始格式(班级区 + 教师区)。
    teacher 信息从 raw_tasks 反查;如果 raw_tasks 为空或某 (班,科目) 无对应,
    教师区会按「科目」整体聚合,不分老师。

    classes_for_teacher_scan: 扫描教师课表时遍历的班级列表。默认与 class_list 相同。
        「仅导出变更」时可将 class_list 缩为有改动的班,同时把本参数设为全校班级,
        以便教师个人课表里仍显示其在各班的全貌。
    teacher_filter: 若提供,只导出这些教师的个人课表块(仍基于 final_grid 全量扫描)。
    """
    bzr_map = bzr_map or {}
    raw_tasks = raw_tasks or []
    if class_list is None:
        class_list = list(final_grid.keys())

    scan_cls = classes_for_teacher_scan if classes_for_teacher_scan is not None else class_list
    scan_cls = [c for c in scan_cls if c in final_grid]
    if not scan_cls:
        scan_cls = list(final_grid.keys())

    teacher_filter_set: Optional[set] = set(teacher_filter) if teacher_filter else None

    # 构造 (班名, 科目全称) → 老师列表 的反查
    cls_subj_to_teachers: Dict[Tuple[str, str], List[str]] = {}
    for t in raw_tasks:
        subj = t.get("subject", "")
        teachers = list(t.get("teachers") or [])
        for c in (t.get("className") or []):
            key = (c, subj)
            # 多个 task 落同一格的话(理论上不会)合并去重
            existing = cls_subj_to_teachers.setdefault(key, [])
            for tch in teachers:
                if tch and tch not in existing:
                    existing.append(tch)

    # 构造班号: 尝试从班名 "初一12班" 里抽数字
    def class_to_num(cls_name: str) -> Optional[int]:
        m = re.search(r"(\d+)", cls_name)
        return int(m.group(1)) if m else None

    # 班号映射: 班级区 + 教师区可能出现的班都要覆盖,否则教师区班号缩写会缺失
    class_num_map: Dict[str, int] = {}
    for c in set(class_list) | set(scan_cls):
        n = class_to_num(c)
        if n is not None:
            class_num_map[c] = n

    wb = Workbook()
    ws = wb.active
    # 从实际班级列表中提取年级作为 sheet 标题
    all_grades = sorted(set(_extract_grade(c) for c in class_list if _extract_grade(c)))
    ws.title = all_grades[0] if len(all_grades) == 1 else (grade_label if not all_grades else '、'.join(all_grades))

    # 样式
    thin = Side(style="thin", color="999999")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    center = Alignment(horizontal="center", vertical="center")
    bold = Font(bold=True)

    def set_cell(r: int, c: int, value: Any, *, bordered: bool = True, bold_text: bool = False):
        cell = ws.cell(row=r, column=c, value=value)
        cell.alignment = center
        if bordered:
            cell.border = border
        if bold_text:
            cell.font = bold
        return cell

    # ─────────────────── 班级区 ───────────────────
    # 每行块 3 个班并排,块高 10 行
    for blk_idx, cls_name in enumerate(class_list):
        block_row_idx = blk_idx // 3                    # 第几行块 (0-based)
        col_blk = CLASS_BLOCK_COLS[blk_idx % 3]
        top_row = 1 + block_row_idx * CLASS_BLOCK_HEIGHT

        label_col       = col_blk["label"]
        num_col         = col_blk["num"]
        bzr_col         = col_blk["bzr"]
        data_start_col  = col_blk["data_start"]

        # 第 1 行: 表头  「初一 | N | 师: | 班主任 | 4月7日 |   | 开始」
        cls_grade = _extract_grade(cls_name) or grade_label
        set_cell(top_row, label_col, cls_grade, bordered=False, bold_text=True)
        set_cell(top_row, num_col,   class_num_map.get(cls_name, ""), bordered=False, bold_text=True)
        set_cell(top_row, num_col + 1, "师:", bordered=False)
        set_cell(top_row, bzr_col,   bzr_map.get(cls_name, ""), bordered=False)
        set_cell(top_row, bzr_col + 3, start_date_label, bordered=False)
        set_cell(top_row, bzr_col + 5, "开始", bordered=False)

        # 第 2 行: 「周 | 北京8中 上午 |   |   |   |   | 下午」
        set_cell(top_row + 1, label_col, "周", bold_text=True)
        set_cell(top_row + 1, data_start_col, "上午")
        set_cell(top_row + 1, data_start_col + 5, "下午")

        # 第 3 行: 节次表头 「早 1 2 3 4 5 6 7」
        for i, h in enumerate(PERIOD_HEADERS):
            set_cell(top_row + 2, data_start_col + i, h, bold_text=True)

        # 第 4..8 行: 5 天 × 7 节
        grid = final_grid.get(cls_name) or [[None]*7 for _ in range(5)]
        for d in range(5):
            r = top_row + 3 + d
            set_cell(r, label_col, WEEKDAY_LABELS[d], bold_text=True)
            # 早列空着但要画框
            set_cell(r, data_start_col, "")
            for p in range(7):
                cell = grid[d][p] if d < len(grid) and p < len(grid[d]) else None
                abbr = _subject_to_abbr(cell["subject"]) if cell else ""
                set_cell(r, data_start_col + 1 + p, abbr)

    # ─────────────────── 教师区 ───────────────────
    # 收集所有 (科目, 教师) → [(班, d, p), ...]
    # 仅在能取到真实老师时才生成教师区。如果 raw_tasks 完全没老师信息(例如 finalGrid
    # 是从 xlsx 导入回来的、没经过人事 Excel),教师区会被整体跳过——否则全部老师
    # 都会塌成 "(未知)" 一个块,视觉上毫无意义。
    teacher_slots: "OrderedDict[Tuple[str, str], List[Tuple[str, int, int]]]" = OrderedDict()

    # 按 SUBJECT_ABBR_TO_FULL 的顺序聚科目,这样导出顺序稳定
    subject_order = {full: i for i, full in enumerate(SUBJECT_ABBR_TO_FULL.values())}

    # 第一遍: 把每个 finalGrid 单元格归属到 (subject, teacher)
    grid_assignments: List[Tuple[str, str, str, int, int]] = []  # subject, teacher, cls, d, p
    has_any_real_teacher = False
    for cls in scan_cls:
        grid = final_grid.get(cls) or []
        for d in range(5):
            for p in range(7):
                if d >= len(grid) or p >= len(grid[d]):
                    continue
                cell = grid[d][p]
                if not cell:
                    continue
                subj = cell["subject"]
                # cell 里的 teachers 优先,其次 raw_tasks 反查
                teachers = list(cell.get("teachers") or [])
                if not teachers:
                    teachers = list(cls_subj_to_teachers.get((cls, subj), []))
                if teachers:
                    has_any_real_teacher = True
                else:
                    # 没有任何老师信息 → 暂用占位
                    teachers = ["(未知)"]
                for tch in teachers:
                    if teacher_filter_set is not None and tch not in teacher_filter_set:
                        continue
                    grid_assignments.append((subj, tch, cls, d, p))

    if not has_any_real_teacher:
        # 整张表都没有老师信息,跳过教师区
        _autofit_sheet_columns(ws)
        buf = io.BytesIO()
        wb.save(buf)
        return buf.getvalue()

    # 排序: 科目顺序 → 老师姓名
    grid_assignments.sort(
        key=lambda x: (subject_order.get(x[0], 999), x[1])
    )

    for subj, tch, cls, d, p in grid_assignments:
        teacher_slots.setdefault((subj, tch), []).append((cls, d, p))

    # 写教师区: 在班级区下方留 1 空行后开始
    # 班级区总行数 = ceil(len(class_list)/3) * CLASS_BLOCK_HEIGHT
    class_block_rows = ((len(class_list) + 2) // 3) * CLASS_BLOCK_HEIGHT
    teacher_top_row = class_block_rows + 2  # 1 空行

    # 在教师区上方加一个标题行(参考原文件 L90 的「教师个人课表」)
    set_cell(teacher_top_row - 1, CLASS_BLOCK_COLS[1]["label"], "教师个人课表", bordered=False, bold_text=True)

    teacher_items = list(teacher_slots.items())
    for blk_idx, ((subj, tch), slots) in enumerate(teacher_items):
        block_row_idx = blk_idx // 3
        col_blk = TEACHER_BLOCK_COLS[blk_idx % 3]
        top_row = teacher_top_row + block_row_idx * TEACHER_BLOCK_HEIGHT

        subject_col    = col_blk["subject"]
        school_col     = col_blk["school"]
        name_col       = col_blk["name"]
        data_start_col = col_blk["data_start"]

        # 第 1 行: 「语 | 初一 | 师: | 老师名 | 4月7日 | 开始」
        # 从该教师所教班级中提取年级
        tch_grades = sorted(set(_extract_grade(c) for c, _, _ in slots if _extract_grade(c)))
        tch_grade_label = tch_grades[0] if len(tch_grades) == 1 else (', '.join(tch_grades) if tch_grades else grade_label)
        set_cell(top_row, subject_col,    _subject_to_abbr(subj), bordered=False, bold_text=True)
        set_cell(top_row, school_col,     tch_grade_label, bordered=False)
        set_cell(top_row, school_col + 2, "师:", bordered=False)
        set_cell(top_row, name_col,       tch, bordered=False)
        set_cell(top_row, name_col + 3,   start_date_label, bordered=False)
        set_cell(top_row, name_col + 5,   "开始", bordered=False)

        # 第 4 行(教师区比班级区在表头与表格之间多 2 行间隔,参考原文件):
        # 这里我们简化为: 表头 1 行 + 空 2 行 + 周/上下午 + 节次表头 + 5 天数据
        set_cell(top_row + 3, col_blk["label"], "周", bold_text=True)
        set_cell(top_row + 3, data_start_col,    "上午")
        set_cell(top_row + 3, data_start_col + 5, "下午")

        for i, h in enumerate(PERIOD_HEADERS_TEACHER):
            set_cell(top_row + 4, data_start_col + i, h, bold_text=True)

        # 5 天 × 8 节(教师区第 8 节通常是晚自习,我们 finalGrid 没有,留空)
        # 同一节可能有多个班(合堂),拼接成一格 "-1-3-5"
        slot_lookup: Dict[Tuple[int, int], List[str]] = defaultdict(list)
        for cls, d, p in slots:
            num = class_num_map.get(cls)
            if num is None:
                continue
            slot_lookup[(d, p)].append(class_num_to_char(num))

        for d in range(5):
            r = top_row + 5 + d
            set_cell(r, col_blk["label"], WEEKDAY_LABELS[d], bold_text=True)
            set_cell(r, data_start_col, "")  # 早列
            for p in range(7):
                nums = slot_lookup.get((d, p), [])
                value = ("-" + "-".join(nums)) if nums else ""
                set_cell(r, data_start_col + 1 + p, value)
            # 第 8 节 (晚自习) 留空
            set_cell(r, data_start_col + 8, "")

    _autofit_sheet_columns(ws)

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()