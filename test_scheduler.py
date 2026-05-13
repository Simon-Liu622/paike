#!/usr/bin/env python3
"""
排课系统约束测试套件 (TDD)
============================
每个测试对应一个具体的排课约束，测试均直接调用服务端 HTTP 接口。

运行方式：
    pip install pytest requests
    # 先启动服务：python server.py
    pytest test_scheduler.py -v

环境变量：
    PAIKE_BASE_URL  服务地址，默认 http://localhost:5000
"""

import os
import json
import copy
import pytest
import requests

BASE = os.environ.get("PAIKE_BASE_URL", "http://localhost:5000")


# ─────────────────────────────────────────────────────────────
# 公共工具
# ─────────────────────────────────────────────────────────────

def make_grid(*classes):
    """生成空的 5天×7节 课表结构"""
    return {c: [[None] * 7 for _ in range(5)] for c in classes}


def cell(subject, teachers, *, manual=False, duration=1):
    """快速构造一个课表格子"""
    return {
        "subject": subject,
        "teachers": teachers if isinstance(teachers, list) else [teachers],
        "duration": duration,
        "conflicts": [],
        "isManual": manual,
    }


def rule(category, data, *, priority=5):
    """快速构造一条用户规则（data 为规则的 data 字段）"""
    return {
        "id": 1,
        "category": category,
        "data": {**data, "priority": priority},
    }


def run_schedule(raw_tasks, *, classes=None, teachers=None,
                 bzr_list=None, user_rules=None, final_grid=None):
    """调用 /api/schedule/run，返回 (finalGrid, log)"""
    classes   = classes   or list({c for t in raw_tasks for c in t["className"]})
    teachers  = teachers  or list({t for task in raw_tasks for t in task["teachers"] if t not in ("(无)", "(系统)")})
    grid      = final_grid if final_grid is not None else make_grid(*classes)
    resp = requests.post(
        f"{BASE}/api/schedule/run",
        json={
            "rawTasks":    raw_tasks,
            "finalGrid":   grid,
            "classList":   classes,
            "teacherList": teachers,
            "bzrList":     bzr_list or [],
            "userRules":   user_rules or [],
        },
        timeout=60,
    )
    resp.raise_for_status()
    data = resp.json()
    return data["finalGrid"], data.get("log", [])


def detect(final_grid, *, classes=None, teachers=None,
           raw_tasks=None, user_rules=None, bzr_list=None):
    """调用 /api/schedule/detect_conflicts，返回 (finalGrid, conflicts列表)"""
    classes  = classes  or list(final_grid.keys())
    teachers = teachers or []
    resp = requests.post(
        f"{BASE}/api/schedule/detect_conflicts",
        json={
            "finalGrid":   final_grid,
            "classList":   classes,
            "teacherList": teachers,
            "userRules":   user_rules or [],
            "rawTasks":    raw_tasks  or [],
            "bzrList":     bzr_list   or [],
        },
        timeout=30,
    )
    resp.raise_for_status()
    data = resp.json()
    return data["finalGrid"], data.get("conflicts", [])


def all_slots_for(grid, cls, subject):
    """返回某个班某科目被排到的所有 (day, period) 列表"""
    slots = []
    for d in range(5):
        for p in range(7):
            c = grid.get(cls, [[]])[d][p] if grid.get(cls) else None
            if c and c.get("subject") == subject:
                slots.append((d, p))
    return slots


def teacher_slots(grid, classes, teacher):
    """返回某教师跨所有班级的 {(day,period): [class...]} 映射"""
    result = {}
    for cls in classes:
        for d in range(5):
            for p in range(7):
                c = (grid.get(cls) or [[]])[d][p] if grid.get(cls) else None
                if c and teacher in c.get("teachers", []):
                    result.setdefault((d, p), []).append(cls)
    return result


# ─────────────────────────────────────────────────────────────
# 0. 基础健康检查
# ─────────────────────────────────────────────────────────────

class TestHealth:
    def test_server_is_up(self):
        """服务器正常启动并响应健康检查"""
        r = requests.get(f"{BASE}/api/health", timeout=5)
        assert r.status_code == 200
        assert r.json()["ok"] is True


# ─────────────────────────────────────────────────────────────
# 1. 基础排课：所有课时都能排完
# ─────────────────────────────────────────────────────────────

class TestBasicScheduling:
    """最基本的排课能力：无规则时，所有课时应全部落槽"""

    def test_single_class_all_placed(self):
        """单班 5 门课，排课后每门课课时数正确"""
        tasks = [
            {"className": ["初一1班"], "subject": "语文", "teachers": ["张老师"], "periods": 5},
            {"className": ["初一1班"], "subject": "数学", "teachers": ["李老师"], "periods": 4},
            {"className": ["初一1班"], "subject": "英语", "teachers": ["王老师"], "periods": 4},
            {"className": ["初一1班"], "subject": "自习", "teachers": ["(无)"],   "periods": 22},
        ]
        grid, log = run_schedule(tasks)
        for d in range(5):
            for p in range(7):
                assert grid["初一1班"][d][p] is not None, f"空格子: 周{d+1} 第{p+1}节"

    def test_multi_class_all_placed(self):
        """两个班的课时都能排满"""
        tasks = [
            {"className": ["初一1班"], "subject": "数学", "teachers": ["李老师"], "periods": 5},
            {"className": ["初一1班"], "subject": "自习", "teachers": ["(无)"],   "periods": 30},
            {"className": ["初一2班"], "subject": "数学", "teachers": ["赵老师"], "periods": 5},
            {"className": ["初一2班"], "subject": "自习", "teachers": ["(无)"],   "periods": 30},
        ]
        grid, _ = run_schedule(tasks)
        for cls in ["初一1班", "初一2班"]:
            filled = sum(1 for d in range(5) for p in range(7) if grid[cls][d][p])
            assert filled == 35, f"{cls} 只排了 {filled}/35 节"

    def test_returns_valid_grid_structure(self):
        """返回的 finalGrid 结构为 5×7"""
        tasks = [{"className": ["A班"], "subject": "数学", "teachers": ["T"], "periods": 1},
                 {"className": ["A班"], "subject": "自习", "teachers": ["(无)"], "periods": 34}]
        grid, _ = run_schedule(tasks)
        assert "A班" in grid
        assert len(grid["A班"]) == 5
        for row in grid["A班"]:
            assert len(row) == 7


# ─────────────────────────────────────────────────────────────
# 2. 教师冲突约束：同一教师同一时间只能在一个班
# ─────────────────────────────────────────────────────────────

class TestTeacherConflict:
    """同一教师不能同时出现在两个不同班级"""

    def test_no_teacher_double_booking(self):
        """同一教师教两个班，排课后不能出现分身"""
        tasks = [
            {"className": ["初一1班"], "subject": "数学", "teachers": ["刘老师"], "periods": 4},
            {"className": ["初一1班"], "subject": "自习", "teachers": ["(无)"],   "periods": 31},
            {"className": ["初一2班"], "subject": "数学", "teachers": ["刘老师"], "periods": 4},
            {"className": ["初一2班"], "subject": "自习", "teachers": ["(无)"],   "periods": 31},
        ]
        grid, _ = run_schedule(tasks, classes=["初一1班", "初一2班"], teachers=["刘老师"])
        occ = teacher_slots(grid, ["初一1班", "初一2班"], "刘老师")
        conflicts = {slot: clss for slot, clss in occ.items() if len(clss) > 1}
        assert not conflicts, f"刘老师存在分身冲突: {conflicts}"

    def test_detect_conflicts_catches_teacher_double(self):
        """detect_conflicts 能识别出手动制造的教师分身"""
        grid = make_grid("A班", "B班")
        grid["A班"][0][0] = cell("数学", "王老师")
        grid["B班"][0][0] = cell("数学", "王老师")   # 故意制造分身
        _, conflicts = detect(grid, classes=["A班", "B班"], teachers=["王老师"])
        assert any("王老师" in c for c in conflicts), "未检测到王老师的分身冲突"

    def test_joint_pe_teacher_no_false_conflict(self):
        """体育合班教师在同一时间上多个班，不应报冲突（体育豁免）"""
        grid = make_grid("A班", "B班")
        grid["A班"][1][2] = cell("体育", ["男教师", "女教师"])
        grid["B班"][1][2] = cell("体育", ["男教师", "女教师"])
        _, conflicts = detect(grid, classes=["A班", "B班"], teachers=["男教师", "女教师"])
        assert not any("男教师" in c or "女教师" in c for c in conflicts), \
            "体育合班被误报为冲突"


# ─────────────────────────────────────────────────────────────
# 3. 禁排规则 (block)
# ─────────────────────────────────────────────────────────────

class TestBlockRule:
    """禁排规则：指定教师/科目在指定时间段不能排课"""

    def test_block_subject_specific_slot(self):
        """禁止数学排在周一第1节，排课后该槽不应有数学"""
        tasks = [
            {"className": ["初一1班"], "subject": "数学", "teachers": ["T"], "periods": 4},
            {"className": ["初一1班"], "subject": "自习", "teachers": ["(无)"], "periods": 31},
        ]
        r = rule("block", {"type": "subject", "targets": ["数学"],
                            "days": [0], "periods": [0]})
        grid, _ = run_schedule(tasks, user_rules=[r])
        cell_val = grid["初一1班"][0][0]
        assert cell_val is None or cell_val.get("subject") != "数学", \
            "禁排规则无效：数学出现在周一第1节"

    def test_block_teacher_multiple_slots(self):
        """禁止张老师在周五排课，排课后周五不应有张老师"""
        tasks = [
            {"className": ["初一1班"], "subject": "语文", "teachers": ["张老师"], "periods": 3},
            {"className": ["初一1班"], "subject": "自习", "teachers": ["(无)"], "periods": 32},
        ]
        r = rule("block", {"type": "teacher", "targets": ["张老师"],
                            "days": [4], "periods": list(range(7))})
        grid, _ = run_schedule(tasks, user_rules=[r])
        for p in range(7):
            c = grid["初一1班"][4][p]
            assert not (c and "张老师" in c.get("teachers", [])), \
                f"张老师出现在禁排的周五第{p+1}节"

    def test_block_role_bzr(self):
        """禁止班主任在周一第1节排课"""
        tasks = [
            {"className": ["初一1班"], "subject": "班会", "teachers": ["班主任甲"], "periods": 1},
            {"className": ["初一1班"], "subject": "自习", "teachers": ["(无)"], "periods": 34},
        ]
        r = rule("block", {"type": "role", "targets": ["班主任"],
                            "days": [0], "periods": [0]})
        grid, _ = run_schedule(tasks,
                                bzr_list=["班主任甲"],
                                user_rules=[r])
        c = grid["初一1班"][0][0]
        assert not (c and "班主任甲" in c.get("teachers", [])), \
            "班主任甲出现在禁排的周一第1节"

    def test_detect_block_violation(self):
        """detect_conflicts 能识别违反禁排规则的格子"""
        grid = make_grid("A班")
        grid["A班"][0][0] = cell("数学", "T")
        r = rule("block", {"type": "subject", "targets": ["数学"],
                            "days": [0], "periods": [0]})
        _, conflicts = detect(grid, user_rules=[r])
        assert any("禁排" in c for c in conflicts), "未检测到禁排违规"


# ─────────────────────────────────────────────────────────────
# 4. 锁定/白名单规则 (whitelist / fixed)
# ─────────────────────────────────────────────────────────────

class TestWhitelistRule:
    """锁定规则：指定科目只能排在指定时间段"""

    def test_whitelist_confines_subject(self):
        """数学只能排在上午(节次0-3)，排课后下午不应有数学"""
        tasks = [
            {"className": ["初一1班"], "subject": "数学", "teachers": ["T"], "periods": 4},
            {"className": ["初一1班"], "subject": "自习", "teachers": ["(无)"], "periods": 31},
        ]
        r = rule("whitelist", {"type": "subject", "targets": ["数学"],
                                "days": list(range(5)), "periods": [0, 1, 2, 3]})
        grid, _ = run_schedule(tasks, user_rules=[r])
        for d in range(5):
            for p in range(4, 7):
                c = grid["初一1班"][d][p]
                assert not (c and c.get("subject") == "数学"), \
                    f"数学出现在锁定范围外: 周{d+1}第{p+1}节"

    def test_fixed_rule_pins_class_meeting(self):
        """班会 fixed 规则：强制固定在周五第7节"""
        tasks = [
            {"className": ["初一1班"], "subject": "班会", "teachers": ["T"], "periods": 1},
            {"className": ["初一1班"], "subject": "自习", "teachers": ["(无)"], "periods": 34},
        ]
        r = rule("fixed", {"subject": "班会", "day": 4, "period": 6, "priority": 5})
        # fixed 规则通过白名单机制实现（days/periods 单元素）
        r2 = rule("whitelist", {"type": "subject", "targets": ["班会"],
                                 "days": [4], "periods": [6]})
        grid, _ = run_schedule(tasks, user_rules=[r2])
        c = grid["初一1班"][4][6]
        assert c and c.get("subject") == "班会", "班会未被固定在周五第7节"


# ─────────────────────────────────────────────────────────────
# 5. 进度齐头规则 (sync)
# ─────────────────────────────────────────────────────────────

class TestSyncRule:
    """进度齐头：同科目同教师的各班课时数取最大值对齐"""

    def test_sync_equalizes_periods(self):
        """1班语文4节、2班语文3节，sync后2班也应扩充为4节"""
        tasks = [
            {"className": ["初一1班"], "subject": "语文", "teachers": ["陈老师"], "periods": 4},
            {"className": ["初一1班"], "subject": "自习", "teachers": ["(无)"], "periods": 31},
            {"className": ["初一2班"], "subject": "语文", "teachers": ["陈老师"], "periods": 3},
            {"className": ["初一2班"], "subject": "自习", "teachers": ["(无)"], "periods": 32},
        ]
        r = rule("sync", {"type": "subject", "targets": ["语文"],
                           "days": list(range(5)), "periods": list(range(7))})
        grid, _ = run_schedule(tasks, user_rules=[r])
        slots1 = all_slots_for(grid, "初一1班", "语文")
        slots2 = all_slots_for(grid, "初一2班", "语文")
        assert len(slots1) == len(slots2) == 4, \
            f"sync后 1班{len(slots1)}节，2班{len(slots2)}节（应均为4节）"


# ─────────────────────────────────────────────────────────────
# 6. 多班同步排课规则 (class_sync)
# ─────────────────────────────────────────────────────────────

class TestClassSyncRule:
    """多班同步：指定多个班的同一科目必须排在完全相同的时间槽"""

    def test_class_sync_same_slots(self):
        """1~3班的数学必须排在同一时间段"""
        classes = ["初一1班", "初一2班", "初一3班"]
        tasks = []
        for cls, teacher in zip(classes, ["T1", "T2", "T3"]):
            tasks.append({"className": [cls], "subject": "数学", "teachers": [teacher], "periods": 4})
            tasks.append({"className": [cls], "subject": "自习", "teachers": ["(无)"], "periods": 31})

        r = rule("class_sync", {
            "classes": classes,
            "subjects": ["数学"],
        })
        grid, _ = run_schedule(tasks, classes=classes, teachers=["T1","T2","T3"],
                                user_rules=[r])

        slots = {cls: set(all_slots_for(grid, cls, "数学")) for cls in classes}
        assert slots["初一1班"] == slots["初一2班"] == slots["初一3班"], \
            f"class_sync 失败，各班数学时间不一致: {slots}"

    def test_class_sync_allows_different_teachers(self):
        """多班同步时每个班仍使用自己的教师，不能串班"""
        classes = ["A班", "B班"]
        tasks = [
            {"className": ["A班"], "subject": "数学", "teachers": ["T_A"], "periods": 2},
            {"className": ["A班"], "subject": "自习", "teachers": ["(无)"], "periods": 33},
            {"className": ["B班"], "subject": "数学", "teachers": ["T_B"], "periods": 2},
            {"className": ["B班"], "subject": "自习", "teachers": ["(无)"], "periods": 33},
        ]
        r = rule("class_sync", {"classes": ["A班", "B班"], "subjects": ["数学"]})
        grid, _ = run_schedule(tasks, classes=["A班","B班"], teachers=["T_A","T_B"],
                                user_rules=[r])
        for d in range(5):
            for p in range(7):
                ca = grid["A班"][d][p]
                cb = grid["B班"][d][p]
                if ca and ca.get("subject") == "数学":
                    assert ca.get("teachers") == ["T_A"], "A班数学老师不对"
                if cb and cb.get("subject") == "数学":
                    assert cb.get("teachers") == ["T_B"], "B班数学老师不对"

    def test_class_sync_no_teacher_conflict_reported(self):
        """多班同步排课后，detect_conflicts 不应报教师冲突（各班老师不同）"""
        classes = ["A班", "B班"]
        tasks = [
            {"className": ["A班"], "subject": "数学", "teachers": ["T_A"], "periods": 2},
            {"className": ["A班"], "subject": "自习", "teachers": ["(无)"], "periods": 33},
            {"className": ["B班"], "subject": "数学", "teachers": ["T_B"], "periods": 2},
            {"className": ["B班"], "subject": "自习", "teachers": ["(无)"], "periods": 33},
        ]
        r = rule("class_sync", {"classes": ["A班", "B班"], "subjects": ["数学"]})
        grid, _ = run_schedule(tasks, classes=classes, teachers=["T_A","T_B"],
                                user_rules=[r])
        _, conflicts = detect(grid, classes=classes, teachers=["T_A","T_B"],
                               user_rules=[r], raw_tasks=tasks)
        teacher_conflicts = [c for c in conflicts if "分身" in c]
        assert not teacher_conflicts, f"多班同步后误报教师冲突: {teacher_conflicts}"

    def test_class_sync_same_teacher_conflict_exempt(self):
        """多班同步：同一教师教多个合班班级时，冲突探测不报教师分身"""
        classes = ["A班", "B班"]
        tasks = [
            {"className": ["A班"], "subject": "数学", "teachers": ["王老师"], "periods": 2},
            {"className": ["A班"], "subject": "自习", "teachers": ["(无)"], "periods": 33},
            {"className": ["B班"], "subject": "数学", "teachers": ["王老师"], "periods": 2},
            {"className": ["B班"], "subject": "自习", "teachers": ["(无)"], "periods": 33},
        ]
        r = rule("class_sync", {"classes": ["A班", "B班"], "subjects": ["数学"]})
        grid, _ = run_schedule(tasks, classes=classes, teachers=["王老师"],
                                user_rules=[r])
        _, conflicts = detect(grid, classes=classes, teachers=["王老师"],
                               user_rules=[r], raw_tasks=tasks)
        teacher_conflicts = [c for c in conflicts if "分身" in c and "王老师" in c]
        assert not teacher_conflicts, f"合班同一教师被误报分身: {teacher_conflicts}"

    def test_class_sync_day_constraint_wed_only(self):
        """多班同步指定仅周三：只有 1 节在周三合班同步；其余数学节次独立排且不可在周三"""
        classes = ["A班", "B班"]
        tasks = [
            {"className": ["A班"], "subject": "数学", "teachers": ["T_A"], "periods": 2},
            {"className": ["A班"], "subject": "自习", "teachers": ["(无)"], "periods": 33},
            {"className": ["B班"], "subject": "数学", "teachers": ["T_B"], "periods": 2},
            {"className": ["B班"], "subject": "自习", "teachers": ["(无)"], "periods": 33},
        ]
        r = rule("class_sync", {"classes": classes, "subjects": ["数学"], "days": [2]})
        grid, _ = run_schedule(tasks, classes=classes, teachers=["T_A", "T_B"],
                                user_rules=[r])
        for cls in classes:
            wed_slots = [(d, p) for d in range(5) for p in range(7)
                         if grid[cls][d][p] and grid[cls][d][p].get("subject") == "数学" and d == 2]
            non_wed_slots = [(d, p) for d in range(5) for p in range(7)
                             if grid[cls][d][p] and grid[cls][d][p].get("subject") == "数学" and d != 2]
            assert len(wed_slots) == 1, f"{cls} 应在周三有且仅有 1 节数学(合班同步): {wed_slots}"
            assert len(non_wed_slots) == 1, f"{cls} 应有 1 节数学在非周三独立排: {non_wed_slots}"
        slots_a = set(all_slots_for(grid, "A班", "数学"))
        slots_b = set(all_slots_for(grid, "B班", "数学"))
        wed_common = {(d, p) for (d, p) in slots_a & slots_b if d == 2}
        assert len(wed_common) == 1, f"两班周三应对齐 1 节数学: A={slots_a} B={slots_b}"


# ─────────────────────────────────────────────────────────────
# 7. 连堂与散排规则 (consecutive)
# ─────────────────────────────────────────────────────────────

class TestConsecutiveRule:
    """连排/散排约束"""

    def test_must_block_creates_consecutive_pair(self):
        """must_block 模式：含2节课时的科目应该有至少一对相邻节次"""
        tasks = [
            {"className": ["A班"], "subject": "物理", "teachers": ["T"], "periods": 2},
            {"className": ["A班"], "subject": "自习", "teachers": ["(无)"], "periods": 33},
        ]
        r = rule("consecutive", {"type": "subject", "targets": ["物理"],
                                   "days": list(range(5)), "mode": "must_block"})
        grid, _ = run_schedule(tasks, user_rules=[r])
        slots = all_slots_for(grid, "A班", "物理")
        assert len(slots) == 2, f"物理课时数异常: {slots}"
        # 两节应当相邻（同天且节次差=1）
        (d1, p1), (d2, p2) = sorted(slots)
        assert d1 == d2 and p2 - p1 == 1, \
            f"must_block 未形成连排: {slots}"

    def test_no_block_prevents_consecutive(self):
        """no_block 模式：同一天内同科目不能相邻"""
        tasks = [
            {"className": ["A班"], "subject": "数学", "teachers": ["T"], "periods": 3},
            {"className": ["A班"], "subject": "自习", "teachers": ["(无)"], "periods": 32},
        ]
        r = rule("consecutive", {"type": "subject", "targets": ["数学"],
                                   "days": list(range(5)), "mode": "no_block"})
        grid, _ = run_schedule(tasks, user_rules=[r])
        slots = sorted(all_slots_for(grid, "A班", "数学"))
        for i in range(len(slots) - 1):
            d1, p1 = slots[i]
            d2, p2 = slots[i + 1]
            assert not (d1 == d2 and p2 - p1 == 1), \
                f"no_block 违规：数学连排在 周{d1+1}第{p1+1}节 & 第{p2+1}节"

    def test_exact_one_block_has_exactly_one_consecutive_pair(self):
        """exact_one_block：只能有且仅有一对连排"""
        tasks = [
            {"className": ["A班"], "subject": "化学", "teachers": ["T"], "periods": 4},
            {"className": ["A班"], "subject": "自习", "teachers": ["(无)"], "periods": 31},
        ]
        r = rule("consecutive", {"type": "subject", "targets": ["化学"],
                                   "days": list(range(5)), "mode": "exact_one_block"})
        grid, _ = run_schedule(tasks, user_rules=[r])
        slots = sorted(all_slots_for(grid, "A班", "化学"))
        pairs = sum(
            1 for i in range(len(slots)-1)
            if slots[i][0] == slots[i+1][0] and slots[i+1][1] - slots[i][1] == 1
        )
        assert pairs == 1, f"exact_one_block 应有1对连排，实际有{pairs}对: {slots}"


# ─────────────────────────────────────────────────────────────
# 8. 每日最高课时规则 (daily_max)
# ─────────────────────────────────────────────────────────────

class TestDailyMaxRule:
    """每日最高课时：限制某教师/科目每天出现次数"""

    def test_daily_max_teacher(self):
        """限制李老师每天最多上2节数学"""
        tasks = [
            {"className": ["A班"], "subject": "数学", "teachers": ["李老师"], "periods": 6},
            {"className": ["A班"], "subject": "自习", "teachers": ["(无)"], "periods": 29},
        ]
        r = rule("daily_max", {"type": "teacher", "targets": ["李老师"],
                                "days": list(range(5)), "value": 2})
        grid, _ = run_schedule(tasks, user_rules=[r])
        for d in range(5):
            count = sum(
                1 for p in range(7)
                if grid["A班"][d][p] and "李老师" in grid["A班"][d][p].get("teachers", [])
            )
            assert count <= 2, f"李老师周{d+1}上了{count}节，超过每日最高2节"

    def test_daily_max_subject(self):
        """限制数学每天最多1节"""
        tasks = [
            {"className": ["A班"], "subject": "数学", "teachers": ["T"], "periods": 5},
            {"className": ["A班"], "subject": "自习", "teachers": ["(无)"], "periods": 30},
        ]
        r = rule("daily_max", {"type": "subject", "targets": ["数学"],
                                "days": list(range(5)), "value": 1})
        grid, _ = run_schedule(tasks, user_rules=[r])
        for d in range(5):
            count = sum(
                1 for p in range(7)
                if grid["A班"][d][p] and grid["A班"][d][p].get("subject") == "数学"
            )
            assert count <= 1, f"数学周{d+1}出现{count}次，超过每日上限1次"


# ─────────────────────────────────────────────────────────────
# 9. 每周驻校天数规则 (max_days)
# ─────────────────────────────────────────────────────────────

class TestMaxDaysRule:
    """每周最多驻校天数：教师有课的天数不超过指定值"""

    def test_max_days_teacher(self):
        """限制王老师每周最多驻校3天"""
        tasks = [
            {"className": ["A班"], "subject": "历史", "teachers": ["王老师"], "periods": 5},
            {"className": ["A班"], "subject": "自习", "teachers": ["(无)"], "periods": 30},
        ]
        r = rule("max_days", {"type": "teacher", "targets": ["王老师"], "value": 3})
        grid, _ = run_schedule(tasks, user_rules=[r])
        days_with_class = set(
            d for d in range(5) for p in range(7)
            if grid["A班"][d][p] and "王老师" in grid["A班"][d][p].get("teachers", [])
        )
        assert len(days_with_class) <= 3, \
            f"王老师驻校{len(days_with_class)}天，超过3天上限"


# ─────────────────────────────────────────────────────────────
# 10. 场地并发容量规则 (concurrent)
# ─────────────────────────────────────────────────────────────

class TestConcurrentRule:
    """场地并发：同一时间段同一科目的班级数不超过限制"""

    def test_concurrent_limit(self):
        """音乐课最多1个班同时上（并发=1），5个班不能同一时间"""
        classes = [f"初一{i}班" for i in range(1, 6)]
        tasks = []
        teachers = [f"T{i}" for i in range(1, 6)]
        for cls, t in zip(classes, teachers):
            tasks.append({"className": [cls], "subject": "音乐", "teachers": [t], "periods": 1})
            tasks.append({"className": [cls], "subject": "自习", "teachers": ["(无)"], "periods": 34})

        r = rule("concurrent", {"type": "subject", "targets": ["音乐"],
                                  "campus": "ALL", "value": 1})
        grid, _ = run_schedule(tasks, classes=classes, teachers=teachers, user_rules=[r])

        for d in range(5):
            for p in range(7):
                music_classes = [
                    cls for cls in classes
                    if grid[cls][d][p] and grid[cls][d][p].get("subject") == "音乐"
                ]
                assert len(music_classes) <= 1, \
                    f"周{d+1}第{p+1}节同时有{len(music_classes)}个班上音乐: {music_classes}"

    def test_concurrent_limit_2(self):
        """信息课最多2个班同时（并发=2），验证上限遵守"""
        classes = [f"A{i}" for i in range(1, 5)]
        tasks = []
        for i, cls in enumerate(classes):
            tasks.append({"className": [cls], "subject": "信息", "teachers": [f"T{i}"], "periods": 1})
            tasks.append({"className": [cls], "subject": "自习", "teachers": ["(无)"], "periods": 34})

        r = rule("concurrent", {"type": "subject", "targets": ["信息"],
                                  "campus": "ALL", "value": 2})
        grid, _ = run_schedule(tasks, classes=classes,
                                teachers=[f"T{i}" for i in range(4)], user_rules=[r])
        for d in range(5):
            for p in range(7):
                info_cls = [c for c in classes if grid[c][d][p] and grid[c][d][p].get("subject") == "信息"]
                assert len(info_cls) <= 2, f"信息并发超限: 周{d+1}第{p+1}节有{len(info_cls)}班"


# ─────────────────────────────────────────────────────────────
# 11. 跨校区通勤缓冲规则 (commute)
# ─────────────────────────────────────────────────────────────

class TestCommuteRule:
    """通勤缓冲：跨校区教师在相邻节次间需要缓冲"""

    def test_commute_buffer_prevents_adjacent_cross_campus(self):
        """
        跨校区教师（木樨地班1节 + 京西班1节）在同一天，
        若通勤缓冲=1，则两节之间至少隔1节空档。
        班级编号≤20为木樨地，>20为京西。
        """
        tasks = [
            # 木樨地
            {"className": ["初一1班"], "subject": "数学", "teachers": ["跨校老师"], "periods": 2},
            {"className": ["初一1班"], "subject": "自习",  "teachers": ["(无)"],    "periods": 33},
            # 京西
            {"className": ["初一21班"], "subject": "数学", "teachers": ["跨校老师"], "periods": 2},
            {"className": ["初一21班"], "subject": "自习",  "teachers": ["(无)"],    "periods": 33},
        ]
        r = rule("commute", {"type": "teacher", "targets": ["跨校老师"],
                               "days": list(range(5)), "value": 1})
        grid, _ = run_schedule(
            tasks,
            classes=["初一1班", "初一21班"],
            teachers=["跨校老师"],
            user_rules=[r],
        )
        # 收集跨校老师在两个校区的上课时间
        mux_slots = [(d, p) for d in range(5) for p in range(7)
                     if grid["初一1班"][d][p] and "跨校老师" in grid["初一1班"][d][p].get("teachers", [])]
        jx_slots  = [(d, p) for d in range(5) for p in range(7)
                     if grid["初一21班"][d][p] and "跨校老师" in grid["初一21班"][d][p].get("teachers", [])]
        for d1, p1 in mux_slots:
            for d2, p2 in jx_slots:
                if d1 == d2:
                    assert abs(p1 - p2) > 1, \
                        f"跨校老师在同一天相邻上课: 木樨地第{p1+1}节 vs 京西第{p2+1}节"


# ─────────────────────────────────────────────────────────────
# 12. 规则优先级退让机制
# ─────────────────────────────────────────────────────────────

class TestRulePriority:
    """高优先级规则应在排课冲突时被优先满足，低优先级可被放弃"""

    def test_high_priority_rule_satisfied(self):
        """
        P5 规则（班会固定周五第7节）在有充足空间时必须被满足
        """
        tasks = [
            {"className": ["A班"], "subject": "班会", "teachers": ["T"], "periods": 1},
            {"className": ["A班"], "subject": "自习", "teachers": ["(无)"], "periods": 34},
        ]
        r = rule("whitelist", {"type": "subject", "targets": ["班会"],
                                "days": [4], "periods": [6]}, priority=5)
        grid, _ = run_schedule(tasks, user_rules=[r])
        c = grid["A班"][4][6]
        assert c and c.get("subject") == "班会", "P5 班会固定规则未被满足"

    def test_low_priority_rule_can_be_dropped(self):
        """
        P1 规则（数学只能排第7节）和P5规则（数学也要排满5节）冲突时，
        系统应能完成排课（低优先级规则被自动舍弃）
        """
        tasks = [
            {"className": ["A班"], "subject": "数学", "teachers": ["T"], "periods": 5},
            {"className": ["A班"], "subject": "自习", "teachers": ["(无)"], "periods": 30},
        ]
        # P1 低优先级规则：数学只能排在节次6（第7节），但只有5个位置，排不满
        r_low = rule("whitelist", {"type": "subject", "targets": ["数学"],
                                    "days": list(range(5)), "periods": [6]}, priority=1)
        grid, log = run_schedule(tasks, user_rules=[r_low])
        # 排课应成功（低优先级规则被降级舍弃）
        math_count = sum(
            1 for d in range(5) for p in range(7)
            if grid["A班"][d][p] and grid["A班"][d][p].get("subject") == "数学"
        )
        assert math_count == 5, f"排课后数学只有{math_count}节，应有5节（低优先级规则应被舍弃）"


# ─────────────────────────────────────────────────────────────
# 13. 手动锁定课 (isManual) 不被覆盖
# ─────────────────────────────────────────────────────────────

class TestManualLock:
    """手动固排的课（isManual=True）在自动排课时应保持不变"""

    def test_manual_cell_preserved(self):
        """手动锁定的课不被自动排课覆盖"""
        grid = make_grid("A班")
        grid["A班"][0][0] = cell("语文", "张老师", manual=True)

        tasks = [
            {"className": ["A班"], "subject": "语文", "teachers": ["张老师"], "periods": 3},
            {"className": ["A班"], "subject": "数学", "teachers": ["李老师"], "periods": 4},
            {"className": ["A班"], "subject": "自习", "teachers": ["(无)"], "periods": 28},
        ]
        result_grid, _ = run_schedule(tasks, final_grid=grid)
        c = result_grid["A班"][0][0]
        assert c and c.get("subject") == "语文", "手动锁定的语文课被覆盖了"
        assert c.get("isManual") is True, "isManual 标记丢失"

    def test_manual_deducts_from_periods(self):
        """手动锁定1节语文后，剩余只需再排2节语文"""
        grid = make_grid("A班")
        grid["A班"][0][0] = cell("语文", "张老师", manual=True)

        tasks = [
            {"className": ["A班"], "subject": "语文", "teachers": ["张老师"], "periods": 3},
            {"className": ["A班"], "subject": "自习", "teachers": ["(无)"], "periods": 32},
        ]
        result_grid, _ = run_schedule(tasks, final_grid=grid)
        total_chinese = sum(
            1 for d in range(5) for p in range(7)
            if result_grid["A班"][d][p] and result_grid["A班"][d][p].get("subject") == "语文"
        )
        assert total_chinese == 3, f"语文共{total_chinese}节，期望3节（含1节手动锁定）"


# ─────────────────────────────────────────────────────────────
# 14. 连排不跨午休节次边界
# ─────────────────────────────────────────────────────────────

class TestNoBridgeNoon:
    """连排(duration=2)不能从节次3跨到4（午休前后不连排）或从节次6跨到下一天"""

    def test_consecutive_does_not_cross_noon(self):
        """must_block 连排不跨越午休（节次3→4不连）"""
        tasks = [
            {"className": ["A班"], "subject": "美术", "teachers": ["T"], "periods": 2},
            {"className": ["A班"], "subject": "自习", "teachers": ["(无)"], "periods": 33},
        ]
        r = rule("consecutive", {"type": "subject", "targets": ["美术"],
                                   "days": list(range(5)), "mode": "must_block"})
        grid, _ = run_schedule(tasks, user_rules=[r])
        slots = all_slots_for(grid, "A班", "美术")
        assert len(slots) == 2
        (d1, p1), (d2, p2) = sorted(slots)
        # 不允许 p1=3, p2=4（跨午休）
        assert not (d1 == d2 and p1 == 3 and p2 == 4), \
            "连排课跨越了午休（节次3→4）"

    def test_consecutive_does_not_wrap_day(self):
        """连排不能从一天第7节延伸到下一天第1节"""
        tasks = [
            {"className": ["A班"], "subject": "美术", "teachers": ["T"], "periods": 2},
            {"className": ["A班"], "subject": "自习", "teachers": ["(无)"], "periods": 33},
        ]
        r = rule("consecutive", {"type": "subject", "targets": ["美术"],
                                   "days": list(range(5)), "mode": "must_block"})
        grid, _ = run_schedule(tasks, user_rules=[r])
        slots = sorted(all_slots_for(grid, "A班", "美术"))
        (d1, p1), (d2, p2) = slots
        assert d1 == d2, f"连排横跨了两天: 周{d1+1}第{p1+1}节 → 周{d2+1}第{p2+1}节"


# ─────────────────────────────────────────────────────────────
# 15. 科目别名匹配
# ─────────────────────────────────────────────────────────────

class TestSubjectAliases:
    """规则中"政治"应能命中科目"道德与法治"等别名"""

    def test_alias_block_applies(self):
        """禁排'政治'应同时阻止'道德与法治'排在指定位置"""
        tasks = [
            {"className": ["A班"], "subject": "道德与法治", "teachers": ["T"], "periods": 2},
            {"className": ["A班"], "subject": "自习", "teachers": ["(无)"], "periods": 33},
        ]
        r = rule("block", {"type": "subject", "targets": ["政治"],
                             "days": [0], "periods": [0]})
        grid, _ = run_schedule(tasks, user_rules=[r])
        c = grid["A班"][0][0]
        assert not (c and c.get("subject") == "道德与法治"), \
            "别名匹配失败：道德与法治出现在禁排位置"


# ─────────────────────────────────────────────────────────────
# 16. 多规则组合
# ─────────────────────────────────────────────────────────────

class TestMultipleRulesCombined:
    """多条规则同时生效时，所有规则均应被遵守"""

    def test_block_and_daily_max_combined(self):
        """禁排+每日最高同时生效"""
        tasks = [
            {"className": ["A班"], "subject": "数学", "teachers": ["T"], "periods": 5},
            {"className": ["A班"], "subject": "自习", "teachers": ["(无)"], "periods": 30},
        ]
        block_r  = rule("block",     {"type": "subject", "targets": ["数学"],
                                       "days": [0], "periods": [0]})
        daily_r  = rule("daily_max", {"type": "subject", "targets": ["数学"],
                                       "days": list(range(5)), "value": 1})
        grid, _ = run_schedule(tasks, user_rules=[block_r, daily_r])

        # 禁排约束
        c = grid["A班"][0][0]
        assert not (c and c.get("subject") == "数学"), "禁排规则失效"

        # 每日最高约束
        for d in range(5):
            cnt = sum(1 for p in range(7)
                      if grid["A班"][d][p] and grid["A班"][d][p].get("subject") == "数学")
            assert cnt <= 1, f"每日最高失效：周{d+1}有{cnt}节数学"


# ─────────────────────────────────────────────────────────────
# 入口
# ─────────────────────────────────────────────────────────────

if __name__ == "__main__":
    import subprocess, sys
    sys.exit(subprocess.call(["pytest", __file__, "-v", "--tb=short"]))