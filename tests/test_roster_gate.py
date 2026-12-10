# -*- coding: utf-8 -*-
"""人员入库前置条件测试（2026-12-08 用户需求）

需求：保单起始时间未到时，**不要**把人员写入「工人保险清单」；
      但也不能丢 → 暂存到 `policy_roster_pending.json`，到期自动补写。

覆盖：
  1. 日期解析：多种格式 / 时间戳 / 非法值
  2. 起期判定：未来→拦截，今天→放行，过去→放行，空/非法→放行（不拦截）
  3. 暂存文件读写（tempfile 隔离，绝不碰真实队列）
  4. _process_record 门控：未来保单不写人员 + 入暂存；已起期直接写
  5. _flush_due_rosters：到期补写、未到期不动、写失败留在队列重试
  6. _needs_work：已暂存的记录不再重跑 LLM
"""
import os
import shutil
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.stdout.reconfigure(encoding="utf-8")

from policy_analysis import roster_gate as G          # noqa: E402
from policy_analysis import watcher as W              # noqa: E402
from policy_analysis.config import ATTACHMENT_FIELD, POLICY_NO_FIELD  # noqa: E402


def _d(offset_days: int) -> str:
    return (date.today() + timedelta(days=offset_days)).strftime("%Y-%m-%d")


class FakeWriter:
    """模拟 PolicyWriter.write_persons 的闸门语义（记录真正入库的人）

    ⚠️ 2026-12-11：闸门已下沉到 writer.write_persons，watcher 只读返回值。
       这里的假 writer 复刻同一套判期/拆分/暂存动作，用于验证 watcher 的接线
       （状态标记、不写未起期人员）。真正的判期逻辑另有 TestWriterGate 用例
       用真实 PolicyWriter + 假客户端验证。
    """

    def __init__(self, stat=None, boom=False):
        self.calls = []
        self.policy_calls = []
        self._stat = {"created": 1, "updated": 0} if stat is None else stat
        self._boom = boom

    def write_persons(self, persons, policy_info, index=None, *, gate=True,
                      record_id="", fingerprint="", resolver=None):
        deferred, deferred_start = 0, ""
        if gate:
            decision = G.resolve_start(policy_info, resolver=resolver)
            no = (policy_info or {}).get("main_policy_number") or "unknown"
            if decision.unresolved:
                G.defer_persons(fingerprint or "policy:%s:unresolved" % no,
                                record_id, policy_info, persons, unresolved=True)
                return {"created": 0, "updated": 0,
                        "deferred": len(persons), "deferred_start": ""}
            due, future = G.split_due(persons, decision.start)
            if future:
                start = G.earliest_start(future, decision.start)
                G.defer_persons(fingerprint or "policy:%s:%s" % (no, start),
                                record_id, policy_info, future, start_raw=start)
                deferred, deferred_start = len(future), start
                if not due:
                    return {"created": 0, "updated": 0,
                            "deferred": deferred, "deferred_start": deferred_start}
            persons = due
        self.calls.append((list(persons), dict(policy_info)))
        if self._boom:
            raise RuntimeError("模拟写表失败")
        stat = dict(self._stat)
        if deferred:
            stat["deferred"] = deferred
            stat["deferred_start"] = deferred_start
        return stat

    def write_policy_numbers(self, *a, **kw):
        self.policy_calls.append((a, kw))


class FakeAnalyzer:
    def __init__(self, result):
        self._result = result

    def analyze(self, path, file_name=""):
        return dict(self._result)


def _result(start: str, persons=None):
    return {
        "method": "fake",
        "main_policy_number": "P1234567890",
        "batch_policy_number": "",
        "policy_type": "主保单",
        "persons": persons if persons is not None else [
            {"name": "张三", "id_number": "440101199001011234"},
        ],
        "warnings": [],
        "overall_start_date": start,
        "overall_end_date": _d(365),
    }


def _record(record_id="recA", file_token="tok1"):
    return {
        "record_id": record_id,
        "fields": {
            ATTACHMENT_FIELD: [
                {"file_token": file_token, "name": "a.pdf", "url": "https://x/a.pdf"},
            ],
        },
    }


def _watcher(result, writer):
    """绕过 __init__（不想连飞书），手工装配依赖"""
    w = object.__new__(W.PolicyWatcher)
    w._writer = writer
    w._analyzer = FakeAnalyzer(result)
    w._client = object()
    w._state = {}
    w._quota_until = 0.0
    w._gave_up_warned = set()
    w._pending = {}
    w._period = None
    w._fill_period = lambda r: None      # 期间补齐与本测试无关
    return w


class TestParseDate(unittest.TestCase):
    def test_common_formats(self):
        for raw in ("2026-01-15", "2026/1/15", "2026.01.15", "2026年1月15日",
                    "2026-01-15 00:00:00", "2026-01-15T08:00:00"):
            self.assertEqual(G.parse_date(raw), date(2026, 1, 15), raw)

    def test_timestamp(self):
        # 用 datetime 现场算，避免手写时间戳时的时区误差（+08 会把零点算到前一天）
        ms = int(datetime(2026, 1, 15).timestamp() * 1000)
        self.assertEqual(G.parse_date(str(ms)), date(2026, 1, 15))     # 13 位毫秒
        self.assertEqual(G.parse_date(ms // 1000), date(2026, 1, 15))  # 10 位秒

    def test_invalid(self):
        for raw in (None, "", "  ", "不是日期", "2026-13-45", 0, True):
            self.assertIsNone(G.parse_date(raw), raw)


class TestIsStarted(unittest.TestCase):
    def test_future_blocked(self):
        self.assertFalse(G.is_started(_d(1)))
        self.assertFalse(G.is_started(_d(365)))

    def test_today_and_past_pass(self):
        self.assertTrue(G.is_started(_d(0)))    # 到达起始时间当天 → 放行
        self.assertTrue(G.is_started(_d(-1)))
        self.assertTrue(G.is_started("2026-01-15"))

    def test_missing_or_bad_pass(self):
        """空/非法期间不能拦截 —— 历史数据宁写不丢"""
        for raw in (None, "", "未知", "0000-00-00"):
            self.assertTrue(G.is_started(raw), raw)


class TestPendingFile(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="roster_gate_")
        self._orig = G.PENDING_PATH
        G.PENDING_PATH = os.path.join(self.tmp, "policy_roster_pending.json")

    def tearDown(self):
        G.PENDING_PATH = self._orig
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_defer_and_due(self):
        G.defer("recA:tok1", "recA", _result(_d(10)))
        pending = G.load_pending()
        self.assertIn("recA:tok1", pending)
        self.assertEqual(pending["recA:tok1"]["persons"][0]["name"], "张三")
        self.assertEqual(G.due_keys(pending), [])          # 未到期

        G.defer("recB:tok2", "recB", _result(_d(-3)))
        self.assertEqual(G.due_keys(G.load_pending()), ["recB:tok2"])

    def test_entry_keeps_only_needed_keys(self):
        res = _result(_d(5))
        res["extra_noise"] = {"big": "x" * 10000}
        entry = G.make_entry("recA", res)
        self.assertNotIn("extra_noise", entry["policy_info"])
        self.assertEqual(entry["policy_info"]["main_policy_number"], "P1234567890")
        self.assertEqual(entry["start_date"], res["overall_start_date"])

    def test_corrupt_file_is_empty_queue(self):
        with open(G.PENDING_PATH, "w", encoding="utf-8") as f:
            f.write("{不是 json")
        self.assertEqual(G.load_pending(), {})


class TestProcessRecordGate(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="roster_gate_")
        self._orig = G.PENDING_PATH
        G.PENDING_PATH = os.path.join(self.tmp, "policy_roster_pending.json")
        self._patch = mock.patch.object(W, "_download_attachment",
                                        lambda *a, **kw: b"%PDF-1.4 fake")
        self._patch.start()

    def tearDown(self):
        self._patch.stop()
        G.PENDING_PATH = self._orig
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_future_policy_defers_persons(self):
        writer = FakeWriter()
        w = _watcher(_result(_d(20)), writer)
        w._process_record(_record())

        self.assertEqual(writer.calls, [], "未起期不得写人员")
        pending = G.load_pending()
        self.assertIn("recA:tok1", pending)
        self.assertEqual(len(pending["recA:tok1"]["persons"]), 1)
        st = w._state["recA:tok1"]
        self.assertTrue(st.get("persons_deferred"))
        self.assertEqual(st["deferred_start"], _d(20))
        # 保单字段仍要立即回写（只推迟人员入库）
        self.assertEqual(len(writer.policy_calls), 1)

    def test_started_policy_writes_persons_immediately(self):
        for start in (_d(0), _d(-30)):
            writer = FakeWriter()
            w = _watcher(_result(start), writer)
            w._process_record(_record())
            self.assertEqual(len(writer.calls), 1, "起始=%r 应立即入库" % start)
            self.assertEqual(G.load_pending(), {})

    def test_unknown_period_defers_instead_of_writing(self):
        """⚠️ 2026-12-11 口径变更：三级来源全空 → 暂存，不再「空值即放行」

        旧口径下 start="" 会直接入库，这正是 12-15 起期的人 12-09 进表的原因
        （「保险单」表那批记录类型/期间全空，判期读到空值 → 放行）。
        """
        writer = FakeWriter()
        w = _watcher(_result(""), writer)
        w._process_record(_record())
        self.assertEqual(writer.calls, [], "期间无法确定不得入库")
        pending = G.load_pending()
        self.assertIn("recA:tok1", pending)
        self.assertTrue(pending["recA:tok1"].get("unresolved"))
        self.assertIn("retry_after", pending["recA:tok1"])
        # 未到期（retry_after 在未来）→ 本轮不会被补写
        self.assertEqual(G.due_keys(pending), [])


class TestFlushDue(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="roster_gate_")
        self._orig = G.PENDING_PATH
        G.PENDING_PATH = os.path.join(self.tmp, "policy_roster_pending.json")

    def tearDown(self):
        G.PENDING_PATH = self._orig
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_not_due_untouched(self):
        G.defer("recA:tok1", "recA", _result(_d(30)))
        writer = FakeWriter()
        w = _watcher(_result(_d(30)), writer)
        w._flush_due_rosters()
        self.assertEqual(writer.calls, [])
        self.assertIn("recA:tok1", G.load_pending())

    def test_due_written_and_cleared(self):
        G.defer("recA:tok1", "recA", _result(_d(-1)))
        writer = FakeWriter()
        w = _watcher(_result(_d(-1)), writer)
        w._flush_due_rosters()
        self.assertEqual(len(writer.calls), 1)
        self.assertEqual(writer.calls[0][1]["main_policy_number"], "P1234567890")
        self.assertEqual(G.load_pending(), {})

    def test_failure_kept_for_retry(self):
        G.defer("recA:tok1", "recA", _result(_d(-1)))
        w = _watcher(_result(_d(-1)), FakeWriter(boom=True))
        w._flush_due_rosters()
        pending = G.load_pending()
        self.assertIn("recA:tok1", pending)
        self.assertEqual(pending["recA:tok1"]["attempts"], 1)
        self.assertIn("模拟写表失败", pending["recA:tok1"]["last_error"])

    def test_lock_busy_kept_for_retry(self):
        """write_persons 拿不到写锁时返回 error，不能当成功删队列"""
        G.defer("recA:tok1", "recA", _result(_d(-1)))
        writer = FakeWriter(stat={"created": 0, "updated": 0,
                                  "error": "未获取到写锁"})
        w = _watcher(_result(_d(-1)), writer)
        w._flush_due_rosters()
        pending = G.load_pending()
        self.assertIn("recA:tok1", pending)
        self.assertEqual(pending["recA:tok1"]["attempts"], 1)


class TestNeedsWorkSkipsPending(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="roster_gate_")
        self._orig = G.PENDING_PATH
        G.PENDING_PATH = os.path.join(self.tmp, "policy_roster_pending.json")
        self._patch = mock.patch.object(W, "_download_attachment",
                                        lambda *a, **kw: b"%PDF-1.4 fake")
        self._patch.start()

    def tearDown(self):
        self._patch.stop()
        G.PENDING_PATH = self._orig
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_pending_record_not_reprocessed(self):
        """人员已暂存 → 不重跑 LLM（否则额度白烧、还会再被 1026 拦）"""
        rec = _record()
        rec["fields"][POLICY_NO_FIELD] = "P1234567890"     # 单号已回写
        writer = FakeWriter()
        w = _watcher(_result(_d(10)), writer)
        w._process_record(rec)                              # 首次：进暂存
        self.assertIn("recA:tok1", G.load_pending())

        w._pending = G.load_pending()
        self.assertFalse(w._needs_work(rec))

        # 队列清空（已补写）后，若字段仍缺才允许再处理
        w._pending = {}
        self.assertFalse(w._needs_work(rec))                # 无 incomplete 标记 → 跳过


class TestResolveStart(unittest.TestCase):
    """判期三级来源：AI 期间 → 主保单期间（批单走主保单）→ 人员级最早起始"""

    class _Resolver:
        def __init__(self, start="", end="", source="feishu", seen=None):
            self._p = Period(start, end, source)
            self.seen = seen if seen is not None else []

        def resolve(self, main="", batch=""):
            self.seen.append((main, batch))
            return self._p

    def test_ai_period_wins(self):
        g = G.resolve_start({"overall_start_date": _d(5),
                             "persons": [{"start_date": _d(-100)}]})
        self.assertFalse(g.started)
        self.assertEqual(g.source, "ai")

    def test_batch_looks_up_main_policy(self):
        """批单自身没有期间 → 用主保单号解析（2026-12-11 用户强调的规则）"""
        seen = []
        g = G.resolve_start({"policy_type": "批单", "overall_start_date": "",
                             "main_policy_number": "M1", "batch_policy_number": "B1"},
                            resolver=self._Resolver(_d(3), _d(400), "feishu", seen))
        self.assertFalse(g.started)
        self.assertTrue(g.source.startswith("resolver"))
        self.assertEqual(seen, [("M1", "B1")])

    def test_person_dates_fallback(self):
        g = G.resolve_start({"overall_start_date": "",
                             "persons": [{"start_date": _d(-2)}, {"start_date": _d(9)}]},
                            resolver=self._Resolver())
        self.assertTrue(g.started, "人员级最早起始已过 → 允许先入库已起期的人")
        self.assertEqual(g.source, "person")

    def test_all_sources_empty_is_unresolved(self):
        g = G.resolve_start({"overall_start_date": "", "persons": []},
                            resolver=self._Resolver())
        self.assertTrue(g.unresolved)
        self.assertFalse(g.started)

    def test_mixed_persons_split(self):
        due, future = G.split_due(
            [{"name": "已起期", "start_date": _d(-1)},
             {"name": "未起期", "start_date": _d(10)},
             {"name": "无日期"}], None)
        self.assertEqual([p["name"] for p in due], ["已起期", "无日期"])
        self.assertEqual([p["name"] for p in future], ["未起期"])

    def test_unresolved_entry_not_due_before_retry(self):
        entry = G.make_entry_from_info("recA", {"main_policy_number": "P1"},
                                       [{"name": "张三"}], unresolved=True)
        self.assertEqual(G.due_keys({"k": entry}), [])
        future_ts = (datetime.now() + timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")
        entry["retry_after"] = future_ts
        self.assertEqual(G.due_keys({"k": entry}), [])


class _StubClient:
    """只记录写入动作，不联网"""

    def __init__(self, worker_records=None):
        self.records = list(worker_records or [])
        self.created = []
        self.updated = []

    def search_records(self, table_id="", field_names=None, page_size=500, **kw):
        return list(self.records)

    def list_records(self, table_id="", page_size=500, **kw):
        return list(self.records)

    def batch_create(self, records, table_id="", **kw):
        out = []
        for i, r in enumerate(records):
            rid = "recNEW%02d" % i
            self.created.append((rid, r.get("fields") or {}))
            out.append({"record_id": rid, "fields": r.get("fields") or {}})
        return out

    def batch_update(self, records, table_id="", **kw):
        self.updated.extend(records)
        return list(records)


class Period:
    def __init__(self, start="", end="", source=""):
        self.start_date = start
        self.end_date = end
        self.source = source
        self.main_policy_number = ""

    @property
    def found(self):
        return bool(self.start_date or self.end_date)


class TestWriterGate(unittest.TestCase):
    """闸门下沉到 writer.write_persons：任何入口（批量导入/回填/监听）都绕不过"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="roster_gate_")
        self._orig = G.PENDING_PATH
        G.PENDING_PATH = os.path.join(self.tmp, "policy_roster_pending.json")

    def tearDown(self):
        G.PENDING_PATH = self._orig
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _writer(self, client=None):
        from policy_analysis.writer import PolicyWriter
        return PolicyWriter(client or _StubClient())

    def test_future_policy_not_written(self):
        from unittest import mock
        client = _StubClient()
        info = {"main_policy_number": "P1", "batch_policy_number": "",
                "policy_type": "主保单", "overall_start_date": _d(7),
                "overall_end_date": _d(370)}
        w = self._writer(client)
        with mock.patch.object(w, "_build_existing_index", lambda: {}):
            stat = w.write_persons([{"name": "廖世炳", "id_number": "X1",
                                     "start_date": _d(7)}], info,
                                   record_id="recA", fingerprint="recA:tok")
        self.assertEqual(len(client.created), 0, "未起期不得建行")
        self.assertEqual(stat.get("deferred"), 1)
        self.assertIn("recA:tok", G.load_pending())

    def test_batch_period_from_main_policy(self):
        """批单没有自己的期间 → 用主保单期间判期"""
        client = _StubClient()
        info = {"main_policy_number": "M1", "batch_policy_number": "B1",
                "policy_type": "", "overall_start_date": ""}
        w = self._writer(client)
        with mock.patch.object(w, "_build_existing_index", lambda: {}):
            stat = w.write_persons([{"name": "新加人员", "id_number": "X2"}], info,
                                   resolver=TestResolveStart._Resolver(_d(4), _d(300)))
        self.assertEqual(len(client.created), 0)
        self.assertEqual(stat.get("deferred"), 1)

    def test_started_written(self):
        client = _StubClient()
        info = {"main_policy_number": "P2", "overall_start_date": _d(-10),
                "overall_end_date": _d(300)}
        w = self._writer(client)
        with mock.patch.object(w, "_build_existing_index", lambda: {}):
            stat = w.write_persons([{"name": "张三", "id_number": "X3"}], info)
        self.assertEqual(len(client.created), 1)
        self.assertFalse(stat.get("deferred"))
        self.assertEqual(G.load_pending(), {})

    def test_unknown_period_defers(self):
        client = _StubClient()
        info = {"main_policy_number": "P3", "overall_start_date": ""}
        w = self._writer(client)
        with mock.patch.object(w, "_build_existing_index", lambda: {}):
            stat = w.write_persons([{"name": "无期间", "id_number": "X4"}], info,
                                   resolver=TestResolveStart._Resolver())
        self.assertEqual(len(client.created), 0, "期间无法确定不得入库")
        self.assertEqual(stat.get("deferred"), 1)
        self.assertTrue(list(G.load_pending().values())[0].get("unresolved"))

    def test_split_by_person(self):
        """批单里续保（已起期）+ 新增（未起期）→ 只写已起期的人"""
        client = _StubClient()
        info = {"main_policy_number": "P4", "batch_policy_number": "B4",
                "overall_start_date": _d(-5), "overall_end_date": _d(300)}
        w = self._writer(client)
        with mock.patch.object(w, "_build_existing_index", lambda: {}):
            stat = w.write_persons(
                [{"name": "续保", "id_number": "X5", "start_date": _d(-5)},
                 {"name": "新增", "id_number": "X6", "start_date": _d(6)}], info)
        self.assertEqual([r[1].get("姓名") for r in client.created], ["续保"])
        self.assertEqual(stat.get("deferred"), 1)

    def test_gate_disabled_writes_all(self):
        """补写暂存队列时 gate=False —— 不能再判期回丢队列"""
        client = _StubClient()
        w = self._writer(client)
        with mock.patch.object(w, "_build_existing_index", lambda: {}):
            w.write_persons([{"name": "张三", "id_number": "X7"}],
                            {"main_policy_number": "P5", "overall_start_date": ""},
                            gate=False)
        self.assertEqual(len(client.created), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
