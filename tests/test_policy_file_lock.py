# -*- coding: utf-8 -*-
"""跨进程写锁 + 写入语义 + 去重工具 单测（隔离：不接触真实飞书表）

覆盖：
1. `file_lock.cross_process_lock` —— 可重入、跨进程互斥、超时返回 False
2. `writer.PolicyWriter.write_persons` —— **纯新增语义**（2026-12-02）
   · 表里已有同一人 → 仍然新增一行（不替换）
   · 不做全表扫描（不调用 search_records / list_records）
   · 批内同一人只写一行
3. `worker_status` —— 一人多条时「当前有效记录」的判定口径
4. `dedup_workers` —— 分组、主行挑选、字段合并、姓名修正
"""
import os
import subprocess
import sys
import tempfile
import unittest
from typing import Any, Dict, List

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.stdout.reconfigure(encoding="utf-8")

from policy_analysis import dedup_workers as dw  # noqa: E402
from policy_analysis.file_lock import cross_process_lock, is_held  # noqa: E402
from policy_analysis.worker_status import WorkerStatusIndex  # noqa: E402
from policy_analysis.writer import PolicyWriter, text_value  # noqa: E402


# ==================== 1. 跨进程锁 ====================

class TestCrossProcessLock(unittest.TestCase):
    def test_reentrant_same_process(self):
        """同一进程嵌套获取同一把锁不应自锁"""
        with cross_process_lock("unit_reentrant", timeout=2) as outer:
            self.assertTrue(outer)
            self.assertTrue(is_held("unit_reentrant"))
            with cross_process_lock("unit_reentrant", timeout=2) as inner:
                self.assertTrue(inner)
            # 内层退出不应释放外层
            self.assertTrue(is_held("unit_reentrant"))
        self.assertFalse(is_held("unit_reentrant"))

    def test_cross_process_mutual_exclusion(self):
        """另一个进程持锁时，本进程应在超时后拿到 False"""
        repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        holder = os.path.join(tempfile.mkdtemp(), "holder.py")
        with open(holder, "w", encoding="utf-8") as f:
            f.write(
                "import sys, time\n"
                "sys.path.insert(0, %r)\n"
                "from policy_analysis.file_lock import cross_process_lock\n"
                "with cross_process_lock('unit_mutex', timeout=10) as ok:\n"
                "    print('held', ok, flush=True)\n"
                "    time.sleep(6)\n" % repo
            )
        proc = subprocess.Popen([sys.executable, holder],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            self.assertEqual(proc.stdout.readline().strip(), b"held True")
            with cross_process_lock("unit_mutex", timeout=1.0) as ok:
                self.assertFalse(ok, "对方持锁时不应拿到锁")
        finally:
            proc.wait(timeout=30)

    def test_lock_released_after_exit(self):
        """退出临界区后应能立即再次获取"""
        with cross_process_lock("unit_release", timeout=2) as ok:
            self.assertTrue(ok)
        with cross_process_lock("unit_release", timeout=2) as ok2:
            self.assertTrue(ok2, "锁应在退出时释放")


# ==================== 2. write_persons 的「纯新增」语义 ====================

class _FakeClient:
    """按 table_id 分表；记录 create/update 调用"""

    def __init__(self, worker_records: List[dict] = None):
        self.worker_records = list(worker_records or [])
        self.created: List[dict] = []
        self.updated: List[dict] = []
        self.search_calls = 0
        self.list_calls = 0

    def get_token(self) -> str:
        return "fake"

    def list_records(self, table_id: str = "", page_size: int = 500, **kw):
        self.list_calls += 1
        return list(self.worker_records)

    def search_records(self, table_id: str = "", field_names=None, **kw):
        self.search_calls += 1
        return list(self.worker_records)

    def batch_create(self, records: List[dict], table_id: str = "", **kw):
        out = []
        for i, r in enumerate(records):
            rid = "recNEW%03d" % i
            self.created.append({"record_id": rid, "fields": r.get("fields", {})})
            out.append({"record_id": rid, "fields": r.get("fields", {})})
        return out

    def batch_update(self, records: List[dict], table_id: str = "", **kw):
        self.updated.extend(records)
        return list(records)


class TestWritePersonsAppendOnly(unittest.TestCase):
    """2026-12-02：入库语义 = 纯新增，不替换"""

    def _person(self, name="张三", id_no="110101199001011234", **kw):
        p = {"name": name, "id_number": id_no, "status": "正常"}
        p.update(kw)
        return p

    def test_existing_person_is_not_replaced(self):
        """表里已有同一人 → 仍然**新增**一行，绝不 update"""
        client = _FakeClient([
            {"record_id": "recExisting", "fields": {
                "姓名": "张三", "证件号码": "110101199001011234"}},
        ])
        writer = PolicyWriter(client)
        stat = writer.write_persons([self._person()], {})

        self.assertEqual(stat["created"], 1, "已有同一人也应新增一行")
        self.assertEqual(stat["updated"], 0, "不再做替换")
        self.assertEqual(len(client.created), 1)
        self.assertEqual(len(client.updated), 0, "不应调用 batch_update")

    def test_no_full_table_scan(self):
        """纯新增不需要全表索引 → 不应触发 search_records / list_records"""
        client = _FakeClient([
            {"record_id": "recExisting", "fields": {
                "姓名": "张三", "证件号码": "110101199001011234"}},
        ])
        writer = PolicyWriter(client)
        writer.write_persons([self._person()], {})

        self.assertEqual(client.search_calls, 0, "不应全表检索")
        self.assertEqual(client.list_calls, 0, "不应全表列举")

    def test_new_person_created(self):
        client = _FakeClient([])
        writer = PolicyWriter(client)
        stat = writer.write_persons([self._person()], {})
        self.assertEqual(stat["created"], 1)
        self.assertEqual(len(client.created), 1)

    def test_batch_internal_duplicate_removed(self):
        """同一份保单里同一人出现两次 → 只写一行"""
        client = _FakeClient([])
        writer = PolicyWriter(client)
        stat = writer.write_persons(
            [self._person(), self._person(), self._person()], {})
        self.assertEqual(stat["created"], 1, "批内同一人应去重")
        self.assertEqual(len(client.created), 1)

    def test_batch_key_prefers_id_number(self):
        """批内去重键：优先证件号；同证件号不同姓名也算同一人"""
        client = _FakeClient([])
        writer = PolicyWriter(client)
        stat = writer.write_persons(
            [self._person(name="张三"), self._person(name="李四")], {})
        self.assertEqual(stat["created"], 1, "同证件号不同姓名应视为同一人")

    def test_batch_key_falls_back_to_name(self):
        """证件号缺失时退回按姓名去重"""
        client = _FakeClient([])
        writer = PolicyWriter(client)
        stat = writer.write_persons(
            [{"name": "王五", "id_number": "", "status": "正常"},
             {"name": "王五", "id_number": "", "status": "正常"}], {})
        self.assertEqual(stat["created"], 1)

    def test_person_without_name_and_id_skipped(self):
        """姓名与证件号都为空 → 跳过"""
        client = _FakeClient([])
        writer = PolicyWriter(client)
        stat = writer.write_persons([{"name": "", "id_number": ""}], {})
        self.assertEqual(stat["created"], 0)
        self.assertEqual(len(client.created), 0)

    def test_empty_persons_returns_zero(self):
        client = _FakeClient([])
        writer = PolicyWriter(client)
        stat = writer.write_persons([], {})
        self.assertEqual(stat["created"], 0)
        self.assertEqual(stat["updated"], 0)

    def test_write_failure_reports_error(self):
        """写入异常 → created=-1 且带 error，不静默吞掉"""
        class _Boom(_FakeClient):
            def batch_create(self, records, table_id="", **kw):
                raise RuntimeError("boom")

        client = _Boom([])
        writer = PolicyWriter(client)
        stat = writer.write_persons([self._person()], {})
        self.assertEqual(stat["created"], -1)
        self.assertIn("error", stat)

    def test_lock_is_taken_inside_write(self):
        """写入过程必须持有跨进程锁（串行化两个进程的写入）"""
        client = _FakeClient([])
        writer = PolicyWriter(client)
        seen = {}

        orig = client.batch_create

        def spy(records, table_id="", **kw):
            seen["held"] = is_held("worker_insurance")
            return orig(records, table_id=table_id, **kw)

        client.batch_create = spy
        writer.write_persons([self._person()], {})
        self.assertTrue(seen.get("held"), "写入时必须持有 worker_insurance 锁")


# ==================== 3. worker_status：一人多条的有效状态判定 ====================

class TestWorkerStatusIndex(unittest.TestCase):
    def _rec(self, rid, name, id_no, status, start, **extra):
        f = {"姓名": name, "证件号码": id_no, "状态": status, "起始时间": start}
        f.update(extra)
        return {"record_id": rid, "fields": f}

    def test_picks_latest_start_as_current(self):
        recs = [
            self._rec("r1", "张三", "X1", "正常", 1787760000000),
            self._rec("r2", "张三", "X1", "失效", 1795708800000),
        ]
        idx = WorkerStatusIndex.from_records(recs)
        cur = idx.get("X1")
        self.assertIsNotNone(cur)
        self.assertEqual(cur.record_id, "r2", "应取起始时间最新的一条")
        self.assertFalse(cur.is_normal, "当前为失效 → 不算参保中")
        self.assertFalse(idx.is_normal("X1"))

    def test_history_keeps_all_rows(self):
        recs = [
            self._rec("r1", "张三", "X1", "正常", 1787760000000),
            self._rec("r2", "张三", "X1", "失效", 1795708800000),
        ]
        idx = WorkerStatusIndex.from_records(recs)
        self.assertEqual(len(idx.history("X1")), 2, "一人多行都要保留")

    def test_without_normal_filters_absent_and_invalid(self):
        recs = [
            self._rec("r1", "张三", "X1", "正常", 1787760000000),
            self._rec("r2", "李四", "X2", "失效", 1795708800000),
        ]
        idx = WorkerStatusIndex.from_records(recs)
        out = idx.without_normal(["X1", "X2", "X3"])
        self.assertEqual(sorted(out), ["X2", "X3"],
                         "X1 当前正常应保留；X2 失效、X3 未参保应挑出")

    def test_records_without_id_number_are_not_indexed_by_id(self):
        recs = [self._rec("r1", "无号人", "", "正常", 1787760000000)]
        idx = WorkerStatusIndex.from_records(recs)
        self.assertIsNone(idx.get(""))
        self.assertEqual(idx.total_records, 1)


# ==================== 4. 去重逻辑 ====================

class TestDedupWorkers(unittest.TestCase):
    def test_to_ms_handles_int_and_string(self):
        self.assertEqual(dw._to_ms(1794758400000), 1794758400000)
        self.assertEqual(dw._to_ms(1794758400), 1794758400000)
        self.assertEqual(dw._to_ms("2026-11-16"), 1794758400000)
        self.assertEqual(dw._to_ms("2026/11/16"), 1794758400000)
        self.assertEqual(dw._to_ms(""), 0)
        self.assertEqual(dw._to_ms(None), 0)

    def test_group_by_id_number_not_name(self):
        """同名不同证件号不得合并；同证件号不同姓名必须合并"""
        recs = [
            {"record_id": "r1", "fields": {"姓名": "居民身份", "证件号码": "X1"}},
            {"record_id": "r2", "fields": {"姓名": "徐成强", "证件号码": "X1"}},
            {"record_id": "r3", "fields": {"姓名": "李四", "证件号码": "X2"}},
        ]
        groups = dw.group_records(recs)
        self.assertEqual(len(groups), 2)
        self.assertEqual(len(groups[("id", "X1")]), 2)

    def test_pick_keep_uses_latest_start(self):
        recs = [
            {"record_id": "old", "fields": {"起始时间": 1787760000000, "新增时间": 1}},
            {"record_id": "new", "fields": {"起始时间": 1795708800000, "新增时间": 2}},
        ]
        self.assertEqual(dw.pick_keep(recs)["record_id"], "new")

    def test_plan_merge_fills_missing_batch_no_only_same_policy(self):
        keep = {"record_id": "k", "fields": {"姓名": "张三", "保单号": "P1"}}
        other_same = {"record_id": "o1", "fields": {"批单号": "B1", "保单号": "P1"}}
        other_diff = {"record_id": "o2", "fields": {"批单号": "B2", "保单号": "P2"}}
        patch = dw.plan_merge(keep, [other_same, other_diff])
        self.assertEqual(patch.get("批单号"), "B1")

    def test_plan_merge_fixes_suspicious_name(self):
        keep = {"record_id": "k", "fields": {"姓名": "居民身份"}}
        other = {"record_id": "o", "fields": {"姓名": "徐成强"}}
        patch = dw.plan_merge(keep, [other])
        self.assertEqual(patch.get("姓名"), "徐成强")

    def test_is_suspicious_name(self):
        self.assertTrue(dw._is_suspicious_name("居民身份"))
        self.assertTrue(dw._is_suspicious_name("身份证"))
        self.assertTrue(dw._is_suspicious_name(""))
        self.assertFalse(dw._is_suspicious_name("徐成强"))
        self.assertFalse(dw._is_suspicious_name("唐远洪"))


class TestTextValue(unittest.TestCase):
    def test_plain_string(self):
        self.assertEqual(text_value("张三"), "张三")

    def test_rich_text_segments(self):
        self.assertEqual(
            text_value([{"text": "张", "type": "text"}, {"text": "三", "type": "text"}]),
            "张三")

    def test_none(self):
        self.assertEqual(text_value(None), "")


# ==================== 5. 静态方法误用 self 的守卫 ====================

class TestNoSelfInStaticMethod(unittest.TestCase):
    """回归防护：`@staticmethod` 里写 `self.xxx` → 运行时 NameError

    2026-12-02 实测踩坑：`ai_analyzer._number_crosscheck` 是 staticmethod，
    内部却写了 `self._is_prefix_related(...)` →
    NameError: name 'self' is not defined
    → 该保单记录连续失败 3 次后被永久放弃，watcher 每 30s 空转一次告警。
    """

    def test_no_self_usage_in_static_methods(self):
        import ast
        import os

        pkg = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "policy_analysis",
        )
        offenders = []
        for fn in sorted(os.listdir(pkg)):
            if not fn.endswith(".py"):
                continue
            path = os.path.join(pkg, fn)
            tree = ast.parse(open(path, encoding="utf-8").read())
            for node in ast.walk(tree):
                if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                decs = {getattr(d, "id", getattr(d, "attr", "")) for d in node.decorator_list}
                if "staticmethod" not in decs:
                    continue
                for sub in ast.walk(node):
                    if (isinstance(sub, ast.Attribute)
                            and isinstance(sub.value, ast.Name)
                            and sub.value.id == "self"):
                        offenders.append("%s::%s line %d" % (fn, node.name, sub.lineno))
        self.assertEqual(offenders, [], "静态方法里误用 self: %s" % offenders)

    def test_number_crosscheck_resolves_class_static_method(self):
        """`_number_crosscheck` 是 staticmethod，内部调用同类 staticmethod

        ⚠️ 2026-12-02 实测：这里曾写成 `self._is_prefix_related(...)`（NameError: self）
        → 又改成裸函数名 `_is_prefix_related(...)`（同样 NameError）。
        正确写法是 `AIAnalyzer._is_prefix_related(...)`。
        本用例直接跑到那个分支，确保不会再写错引用形式。
        """
        import policy_analysis.policy_number_rules as pnr
        from policy_analysis.ai_analyzer import AIAnalyzer

        orig = pnr.resolve_policy_numbers
        pnr.resolve_policy_numbers = lambda text, fn: ("", "7116013100260154699001", "批单")
        try:
            result = {
                "main_policy_number": "",
                "batch_policy_number": "71160131002601546990010",
                "policy_type": "批单",
                "warnings": [],
            }
            AIAnalyzer._number_crosscheck(result, "正文", "批单.pdf", False)
            # 互为前缀 → 保留更完整的那个
            self.assertEqual(result["batch_policy_number"], "71160131002601546990010")
            self.assertTrue(result["warnings"], "应记录一条告警")
        finally:
            pnr.resolve_policy_numbers = orig


if __name__ == "__main__":
    unittest.main(verbosity=2)
