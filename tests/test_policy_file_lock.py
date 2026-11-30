# -*- coding: utf-8 -*-
"""跨进程写锁 + 去重工具 单测（隔离：不接触真实飞书表）

覆盖：
1. `file_lock.cross_process_lock` —— 可重入、跨进程互斥、超时返回 False
2. `writer.PolicyWriter.write_persons` —— 锁外旧索引会被锁内重建（并发去重根因）
3. `dedup_workers` —— 分组、主行挑选、字段合并、姓名修正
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


# ==================== 2. write_persons 的锁内重建 ====================

class _FakeClient:
    """按 table_id 分表；list_records 返回 worker 记录"""

    def __init__(self, worker_records: List[dict]):
        self.worker_records = list(worker_records)
        self.created: List[dict] = []
        self.updated: List[dict] = []
        self.search_calls = 0

    def get_token(self) -> str:
        return "fake"

    def list_records(self, table_id: str = "", page_size: int = 500, **kw):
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


class TestWritePersonsLocking(unittest.TestCase):
    def _person(self, name="张三", id_no="110101199001011234"):
        return {"name": name, "id_number": id_no, "status": "正常"}

    def test_stale_external_index_is_rebuilt_inside_lock(self):
        """锁外旧索引不含该人 → 必须在锁内重建后改为 update，而不是重复 create"""
        # 表里已经有人（模拟另一个进程先写入）
        client = _FakeClient([
            {"record_id": "recExisting", "fields": {
                "姓名": "张三", "证件号码": "110101199001011234"}},
        ])
        writer = PolicyWriter(client)
        stale_index = {}          # 锁外快照：空的 → 会误判「不存在」
        stat = writer.write_persons([self._person()], {}, index=stale_index)
        self.assertEqual(stat["created"], 0, "锁外索引必须被锁内重建，不应重复创建")
        self.assertEqual(stat["updated"], 1)
        self.assertEqual(len(client.created), 0)
        self.assertEqual(client.updated[0]["record_id"], "recExisting")
        # 重建后的索引应被回填（保持与调用方同一对象）
        self.assertIn("张三|110101199001011234", stale_index)

    def test_fresh_index_used_when_caller_holds_lock(self):
        """调用方已持锁且索引在锁内构建 → 直接复用，不再全表扫描"""
        client = _FakeClient([
            {"record_id": "recExisting", "fields": {
                "姓名": "张三", "证件号码": "110101199001011234"}},
        ])
        writer = PolicyWriter(client)
        idx = writer._build_existing_index()
        scans_before = client.search_calls
        with cross_process_lock("worker_insurance", timeout=5):
            stat = writer.write_persons([self._person()], {}, index=idx)
        self.assertEqual(stat["updated"], 1)
        self.assertEqual(client.search_calls, scans_before, "持锁时不应重复全表扫描")

    def test_index_none_builds_inside_lock(self):
        """不传 index 时应在锁内构建并直接命中已有行"""
        client = _FakeClient([
            {"record_id": "recExisting", "fields": {
                "姓名": "张三", "证件号码": "110101199001011234"}},
        ])
        writer = PolicyWriter(client)
        stat = writer.write_persons([self._person()], {})
        self.assertEqual(stat["updated"], 1)
        self.assertEqual(len(client.created), 0)

    def test_new_person_created_when_absent(self):
        client = _FakeClient([])
        writer = PolicyWriter(client)
        stat = writer.write_persons([self._person()], {})
        self.assertEqual(stat["created"], 1)
        self.assertEqual(len(client.created), 1)


# ==================== 3. 去重逻辑 ====================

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


if __name__ == "__main__":
    unittest.main(verbosity=2)
