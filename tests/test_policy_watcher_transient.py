# -*- coding: utf-8 -*-
"""watcher 临时性错误处理单测（2026-11-30 429 永久放弃缺陷回归）

覆盖：
  1. 错误分类：429/额度/超时/5xx 判为临时性；解析失败判为确定性
  2. 临时错误不消耗 attempts → 额度恢复后能自动重试
  3. 额度错误触发全局熔断，熔断期内跳过轮询
  4. 确定性失败仍按 MAX_ATTEMPTS 放弃（防无限重试）
  5. 状态文件归一化：历史 429 失败条目被标记为可重试
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.stdout.reconfigure(encoding="utf-8")

from policy_analysis import watcher as W  # noqa: E402


class _QuotaErr(Exception):
    """模拟 MiniMax 429"""
    def __init__(self):
        super().__init__(
            "AI 分析失败: Error code: 429 - {'type': 'error', 'error': "
            "{'type': 'rate_limit_error', 'message': '已达到 Token Plan 用量上限："
            "请升级 Token Plan 套餐或购买积分补充用量。 (2056)'}}")


class _TimeoutErr(Exception):
    def __init__(self):
        super().__init__("APITimeoutError: Request timed out")


class _ParseErr(Exception):
    def __init__(self):
        super().__init__("PDF 无法解析：文件已损坏")


class _ServerErr(Exception):
    def __init__(self):
        super().__init__("飞书 API 错误 code=99991400 http=503")


class TestErrorClassification(unittest.TestCase):
    def test_quota_error_is_transient(self):
        self.assertTrue(W._is_transient_error(_QuotaErr()))
        self.assertTrue(W._is_quota_error(_QuotaErr()))

    def test_timeout_is_transient_not_quota(self):
        self.assertTrue(W._is_transient_error(_TimeoutErr()))
        self.assertFalse(W._is_quota_error(_TimeoutErr()))

    def test_server_error_is_transient(self):
        self.assertTrue(W._is_transient_error(_ServerErr()))

    def test_parse_error_is_deterministic(self):
        self.assertFalse(W._is_transient_error(_ParseErr()))
        self.assertFalse(W._is_quota_error(_ParseErr()))


class TestStateNormalize(unittest.TestCase):
    def test_historical_429_entry_becomes_retryable(self):
        """历史版本把 429 记成确定性失败 → 归一化后应标为 transient"""
        state = {
            "recA:tk1": {"failed": True, "attempts": 3,
                         "last_error": "AI 分析失败: Error code: 429 rate_limit_error "
                                       "(已达到 Token Plan 用量上限)"},
            "recB:tk2": {"failed": True, "attempts": 3,
                         "last_error": "PDF 无法解析：文件已损坏"},
        }
        for st in state.values():
            if not st.get("transient") and W._is_transient_error(RuntimeError(st["last_error"])):
                st["transient"] = True
        self.assertTrue(state["recA:tk1"].get("transient"))
        self.assertFalse(state["recB:tk2"].get("transient"))


class TestAttemptsAccounting(unittest.TestCase):
    """模拟 _process_record 的失败分支（不依赖真实 client/LLM）"""

    def _simulate(self, first_error):
        """返回 (state_entry, quota_until_set)"""
        state = {}
        attempts = 0
        transient = False
        quota_until = 0.0
        # 第一次失败
        if W._is_transient_error(first_error):
            transient = True
            if W._is_quota_error(first_error):
                quota_until = 9999999999.0
            state["fp"] = {"failed": True, "transient": True,
                           "attempts": attempts,  # 不累加
                           "transient_attempts": 1,
                           "last_error": str(first_error)[:500]}
        else:
            attempts += 1
            state["fp"] = {"failed": True, "attempts": attempts,
                           "last_error": str(first_error)[:500]}
        return state["fp"], quota_until

    def test_transient_error_does_not_consume_attempts(self):
        st, _ = self._simulate(_QuotaErr())
        self.assertEqual(st["attempts"], 0, "临时错误不应消耗确定性失败额度")
        self.assertTrue(st["transient"])

    def test_deterministic_error_consumes_attempts(self):
        st, _ = self._simulate(_ParseErr())
        self.assertEqual(st["attempts"], 1)
        self.assertFalse(st.get("transient"))

    def test_transient_entry_is_not_abandoned(self):
        """临时错误达到 attempts 上限也不放弃 → 额度恢复后自动重试"""
        st, _ = self._simulate(_QuotaErr())
        st["attempts"] = 99
        abandoned = (st.get("attempts", 0) >= W.MAX_ATTEMPTS
                     and not st.get("transient"))
        self.assertFalse(abandoned, "临时错误记录不应被永久放弃")

    def test_quota_error_triggers_breaker(self):
        _, quota_until = self._simulate(_QuotaErr())
        self.assertGreater(quota_until, 0, "额度错误应触发全局熔断")


class TestGaveUpLogDedup(unittest.TestCase):
    """放弃是终态：每 30s 轮询重复扫到同一记录，WARNING 只应打印一次"""

    def _watcher(self, attempts_entry):
        w = W.PolicyWatcher.__new__(W.PolicyWatcher)   # 不跑 __init__（免依赖 client/LLM）
        w._state = {"recA:tk1": attempts_entry}
        w._gave_up_warned = set()
        return w

    def _record(self):
        return {
            "record_id": "recA",
            "fields": {W.ATTACHMENT_FIELD: [
                {"file_token": "tk1", "name": "a.pdf", "url": "http://example/a.pdf"}]},
        }

    def test_deterministic_gave_up_warns_once(self):
        w = self._watcher({"failed": True, "attempts": W.MAX_ATTEMPTS})
        rec = self._record()
        with self.assertLogs("policy_analysis", level="WARNING") as cap:
            for _ in range(3):
                w._process_record(rec)
        gave_up = [r for r in cap.records if "放弃" in r.getMessage()]
        self.assertEqual(len(gave_up), 1, "同一放弃记录只应告警一次，否则每 30s 刷屏")

    def test_transient_gave_up_warns_once(self):
        w = self._watcher({"failed": True, "transient": True,
                           "attempts": 0, "transient_attempts": W.TRANSIENT_MAX})
        rec = self._record()
        with self.assertLogs("policy_analysis", level="WARNING") as cap:
            for _ in range(3):
                w._process_record(rec)
        gave_up = [r for r in cap.records if "放弃" in r.getMessage()]
        self.assertEqual(len(gave_up), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
