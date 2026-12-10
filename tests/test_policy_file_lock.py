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


class TestWritePersonsReplace(unittest.TestCase):
    """2026-12-07 回滚：入库语义恢复为「按姓名+证件号替换」

    背景：2026-12-02 曾改为「一律新增，一人多条」，现按用户要求取消，
    回到「命中已有记录 → batch_update 替换；未命中 → batch_create 新增」。
    """

    def _person(self, name="张三", id_no="110101199001011234", **kw):
        p = {"name": name, "id_number": id_no, "status": "正常"}
        p.update(kw)
        return p

    def test_existing_person_is_replaced(self):
        """表里已有同一人 → batch_update 替换，绝不重复新增"""
        client = _FakeClient([
            {"record_id": "recExisting", "fields": {
                "姓名": "张三", "证件号码": "110101199001011234"}},
        ])
        writer = PolicyWriter(client)
        stat = writer.write_persons([self._person()], {}, gate=False)

        self.assertEqual(stat["created"], 0, "命中已有行不应新增")
        self.assertEqual(stat["updated"], 1, "应替换已有行")
        self.assertEqual(len(client.created), 0)
        self.assertEqual(client.updated[0]["record_id"], "recExisting")

    def test_all_history_rows_of_same_person_replaced(self):
        """同一人在表里有多条历史行 → 全部替换（保持数据一致）"""
        client = _FakeClient([
            {"record_id": "recA", "fields": {
                "姓名": "张三", "证件号码": "110101199001011234"}},
            {"record_id": "recB", "fields": {
                "姓名": "张三", "证件号码": "110101199001011234"}},
        ])
        writer = PolicyWriter(client)
        stat = writer.write_persons([self._person()], {}, gate=False)
        self.assertEqual(stat["updated"], 2)
        self.assertEqual({u["record_id"] for u in client.updated}, {"recA", "recB"})

    def test_full_table_index_is_built(self):
        """替换语义必须先建全表索引 → 应触发一次轻量检索"""
        client = _FakeClient([])
        writer = PolicyWriter(client)
        writer.write_persons([self._person()], {}, gate=False)
        self.assertEqual(client.search_calls, 1, "应构建一次全表去重索引")

    def test_stale_external_index_is_rebuilt_inside_lock(self):
        """锁外旧索引不含该人 → 必须在锁内重建后改为 update，而不是重复 create"""
        client = _FakeClient([
            {"record_id": "recExisting", "fields": {
                "姓名": "张三", "证件号码": "110101199001011234"}},
        ])
        writer = PolicyWriter(client)
        stale_index = {}          # 锁外快照：空的 → 会误判「不存在」
        stat = writer.write_persons([self._person()], {}, index=stale_index, gate=False)
        self.assertEqual(stat["created"], 0, "锁外索引必须被锁内重建，不应重复创建")
        self.assertEqual(stat["updated"], 1)
        self.assertEqual(len(client.created), 0)
        # 重建后的索引应回填到调用方同一个对象
        self.assertIn("张三|110101199001011234", stale_index)

    def test_fresh_index_used_when_caller_holds_lock(self):
        """调用方已持锁且索引在锁内构建 → 直接复用，不再全表扫描"""
        client = _FakeClient([
            {"record_id": "recExisting", "fields": {
                "姓名": "张三", "证件号码": "110101199001011234"}},
        ])
        writer = PolicyWriter(client)
        with cross_process_lock("worker_insurance", timeout=5):
            idx = writer._build_existing_index()
            scans_before = client.search_calls
            stat = writer.write_persons([self._person()], {}, index=idx, gate=False)
        self.assertEqual(stat["updated"], 1)
        self.assertEqual(client.search_calls, scans_before, "持锁时不应重复全表扫描")

    def test_index_maintained_for_next_file(self):
        """新增成功的记录应写回索引，后续文件不再重复建行"""
        client = _FakeClient([])
        writer = PolicyWriter(client)
        idx = writer._build_existing_index()
        with cross_process_lock("worker_insurance", timeout=5):
            first = writer.write_persons([self._person()], {}, index=idx, gate=False)
            second = writer.write_persons([self._person()], {}, index=idx, gate=False)
        self.assertEqual(first["created"], 1)
        self.assertEqual(second["created"], 0, "第二批应命中索引做替换")
        self.assertEqual(second["updated"], 1)

    def test_new_person_created_when_absent(self):
        client = _FakeClient([])
        writer = PolicyWriter(client)
        stat = writer.write_persons([self._person()], {}, gate=False)
        self.assertEqual(stat["created"], 1)
        self.assertEqual(len(client.created), 1)

    def test_batch_internal_duplicate_removed(self):
        """同一份保单里同一人出现两次 → 只写一行"""
        client = _FakeClient([])
        writer = PolicyWriter(client)
        stat = writer.write_persons(
            [self._person(), self._person(), self._person()], {}, gate=False)
        self.assertEqual(stat["created"], 1, "批内同一人应去重")
        self.assertEqual(len(client.created), 1)

    def test_dedup_key_is_name_plus_id(self):
        """去重键 = 姓名|证件号：同证件号不同姓名视为不同人（两行）"""
        client = _FakeClient([])
        writer = PolicyWriter(client)
        stat = writer.write_persons(
            [self._person(name="张三"), self._person(name="李四")], {}, gate=False)
        self.assertEqual(stat["created"], 2)

    def test_empty_name_falls_back_to_id_only(self):
        """姓名为空但证件号相同 → 同一人，只写一行"""
        client = _FakeClient([])
        writer = PolicyWriter(client)
        stat = writer.write_persons(
            [{"name": "", "id_number": "X9"}, {"name": "", "id_number": "X9"}], {}, gate=False)
        self.assertEqual(stat["created"], 1)

    def test_person_without_name_and_id_skipped(self):
        """姓名与证件号都为空 → 跳过"""
        client = _FakeClient([])
        writer = PolicyWriter(client)
        stat = writer.write_persons([{"name": "", "id_number": ""}], {}, gate=False)
        self.assertEqual(stat["created"], 0)
        self.assertEqual(len(client.created), 0)

    def test_empty_persons_returns_zero(self):
        client = _FakeClient([])
        writer = PolicyWriter(client)
        stat = writer.write_persons([], {}, gate=False)
        self.assertEqual(stat["created"], 0)
        self.assertEqual(stat["updated"], 0)

    def test_write_failure_reports_error(self):
        """写入异常 → created=-1 且带 error，不静默吞掉"""
        class _Boom(_FakeClient):
            def batch_create(self, records, table_id="", **kw):
                raise RuntimeError("boom")

        client = _Boom([])
        writer = PolicyWriter(client)
        stat = writer.write_persons([self._person()], {}, gate=False)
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
        writer.write_persons([self._person()], {}, gate=False)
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

    def test_pick_keep_prefers_longest_span(self):
        """2026-12-07：保留保险期间**跨度最长**的一行（即使它起始更早）"""
        d = 86400000
        recs = [
            # 90 天，起始更早
            {"record_id": "long", "fields": {"起始时间": 1787760000000,
                                             "起止时间": 1787760000000 + 90 * d}},
            # 31 天，起始更新
            {"record_id": "new", "fields": {"起始时间": 1787760000000 + 91 * d,
                                            "起止时间": 1787760000000 + 122 * d}},
        ]
        self.assertEqual(dw.pick_keep(recs)["record_id"], "long",
                         "应保留跨度 90 天的那行，而不是起始最新的 31 天那行")

    def test_pick_keep_falls_back_to_latest_start_when_span_tied(self):
        """跨度打平（纯重复写入）→ 按起始时间最新兜底"""
        recs = [
            {"record_id": "old", "fields": {"起始时间": 1787760000000, "新增时间": 1}},
            {"record_id": "new", "fields": {"起始时间": 1795708800000, "新增时间": 2}},
        ]
        self.assertEqual(dw.pick_keep(recs)["record_id"], "new")

    def test_pick_keep_handles_missing_dates(self):
        """起止时间缺失 → 跨度按 0 处理，不抛异常"""
        recs = [{"record_id": "a", "fields": {}},
                {"record_id": "b", "fields": {"姓名": "张三"}}]
        self.assertIn(dw.pick_keep(recs)["record_id"], ("a", "b"))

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


class TestBuildPlanMultiPolicy(unittest.TestCase):
    """回归防护：同一个人的**不同保单**不得被当成重复行删掉

    2026-12-08 实测：53 组「同证件号多行」里，
    只有 18 组是内容完全相同的真重复；
    13 组是「同一人多份保单」（李光亮 9 月单 …162 + 10 月单 …182；
    太保 FT0017BM 与 FN008VJV 并存），是合法历史，删了就丢数据。
    另有 22 组状态矛盾（旧单失效 / 新单正常），也不能删。
    """

    D = 86400000

    def _rec(self, rid, id_no, policy, batch="", start=None, end=None, status="正常"):
        f = {"姓名": "张三", "证件号码": id_no, "保单号": policy,
             "批单号": batch, "状态": status}
        if start is not None:
            f["起始时间"] = start
        if end is not None:
            f["起止时间"] = end
        return {"record_id": rid, "fields": f}

    def test_policy_identity_distinguishes_policy_number(self):
        a = {"保单号": "P1", "批单号": "", "起始时间": 1000, "起止时间": 2000}
        b = {"保单号": "P2", "批单号": "", "起始时间": 1000, "起止时间": 2000}
        self.assertNotEqual(dw.policy_identity(a), dw.policy_identity(b))

    def test_policy_identity_distinguishes_batch_no(self):
        a = {"保单号": "P1", "批单号": "B1", "起始时间": 1000, "起止时间": 2000}
        b = {"保单号": "P1", "批单号": "B2", "起始时间": 1000, "起止时间": 2000}
        self.assertNotEqual(dw.policy_identity(a), dw.policy_identity(b))

    def test_policy_identity_same_when_all_equal(self):
        a = {"保单号": "P1", "批单号": "B1", "起始时间": 1000, "起止时间": 2000}
        b = {"保单号": "P1", "批单号": "B1", "起始时间": 1000, "起止时间": 2000}
        self.assertEqual(dw.policy_identity(a), dw.policy_identity(b))

    def test_identical_rows_are_deduped(self):
        """同证件号 + 同保单 + 同期间 → 真重复，删到只剩一条"""
        recs = [
            self._rec("r1", "X1", "P1", start=1000, end=2000),
            self._rec("r2", "X1", "P1", start=1000, end=2000),
        ]
        plan = dw.build_plan(recs)
        self.assertEqual(len(plan["to_delete"]), 1)
        self.assertEqual(len(plan["kept"]), 1)

    def test_different_policy_never_deleted(self):
        """同一人两份不同保单 → 各留一行，一条都不删"""
        recs = [
            self._rec("r1", "X1", "P1", start=1000, end=2000),
            self._rec("r2", "X1", "P2", start=3000, end=4000),
        ]
        plan = dw.build_plan(recs)
        self.assertEqual(plan["to_delete"], [], "跨保单绝不能删")
        self.assertEqual(len(plan["multi_policy"]), 1)

    def test_mixed_case_dedupes_within_policy_only(self):
        """P1 有 2 条重复 + P2 只有 1 条 → 只删 P1 的 1 条"""
        recs = [
            self._rec("a1", "X1", "P1", start=1000, end=2000),
            self._rec("a2", "X1", "P1", start=1000, end=2000),
            self._rec("b1", "X1", "P2", start=3000, end=4000),
        ]
        plan = dw.build_plan(recs)
        self.assertEqual([r["record_id"] for r in plan["to_delete"]], ["a1"])
        remaining = {r["record_id"] for r in recs} - {r["record_id"] for r in plan["to_delete"]}
        self.assertEqual(remaining, {"a2", "b1"})

    def test_status_conflict_within_same_policy_is_skipped(self):
        """同一份保单却一条失效一条正常 → 状态矛盾，跳过等人工"""
        recs = [
            self._rec("r1", "X1", "P1", start=1000, end=2000, status="失效"),
            self._rec("r2", "X1", "P1", start=1000, end=2000, status="正常"),
        ]
        plan = dw.build_plan(recs)
        self.assertEqual(plan["to_delete"], [])
        self.assertEqual(len(plan["conflicts"]), 1)

    def test_keeps_normal_row_over_expired(self):
        """重复行里优先留「状态=正常」的那条"""
        recs = [
            self._rec("exp", "X1", "P1", start=1000, end=2000, status="失效"),
            self._rec("nor", "X1", "P1", start=1000, end=2000, status="正常"),
        ]
        keep = dw.pick_keep_same_policy(recs)
        self.assertEqual(keep["record_id"], "nor")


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
