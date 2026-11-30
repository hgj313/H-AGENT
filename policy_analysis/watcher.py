# -*- coding: utf-8 -*-
"""保单分析监听主程序（轮询）

每 POLL_INTERVAL 秒拉取「保险单」表，发现「保险单号为空」且有 PDF 附件的记录时：
    下载附件 → AI 分析（MiniMax 纯 AI + 保单号正则交叉校验）
             → 回写「保险单」表（保险单号/批单号）+「工人保险清单」表（人员，去重）

关键设计：
1. 「保险单号是否为空」是天然的「是否已处理」标记 —— 已填则跳过，不重复分析。
2. 状态文件记录失败重试次数，连续失败 MAX_ATTEMPTS 次后放弃并告警，防无限重试。
3. 不补历史：已填保险单号的历史记录一律跳过。
"""

import json
import logging
import os
import sys
import time
from logging.handlers import RotatingFileHandler

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from .config import (
    PROJECT_ROOT,
    INSURANCE_POLICY_TABLE,
    ATTACHMENT_FIELD,
    POLICY_NO_FIELD,
    POLL_INTERVAL,
    PROCESSED_STATE_PATH,
    LOG_PATH,
    load_feishu_config,
    create_llm_client,
)
from .ai_analyzer import AIAnalyzer
from .writer import PolicyWriter

logger = logging.getLogger("policy_analysis")

MAX_ATTEMPTS = 3

# 额度/限流类临时错误的全局熔断时长（秒）
# ⚠️ 2026-11-30 实测踩坑：MiniMax Token Plan 额度耗尽返回
#    429 rate_limit_error（错误码 2056「已达到 Token Plan 用量上限」）。
#    旧实现把它当确定性失败 → 每条记录 3 次后**永久放弃**，
#    额度恢复后也不会自动重试（实测 9 条记录空号挂了 4 天）。
#    → 现在临时错误不消耗 attempts，并用熔断避免无谓的 LLM 调用。
QUOTA_COOLDOWN = 1800        # 30 分钟
TRANSIENT_MAX = 200          # 临时错误累计上限（兜底防死循环）


def _is_transient_error(exc: Exception) -> bool:
    """判断是否「临时性」错误（额度/限流/网络/服务端）

    临时错误不应导致记录被永久放弃 —— 额度恢复后必须能自动重试。
    """
    code = getattr(exc, "code", None)
    if code in (1254290, 1254291, 99991400):
        return True
    status = getattr(exc, "status_code", None) or getattr(exc, "http_status", None)
    if isinstance(status, int) and status >= 500:
        return True
    s = repr(exc).lower()
    markers = (
        "429", "rate_limit", "ratelimit", "token plan", "用量上限",
        "timeout", "timed out", "connection", "temporarily",
        "apitimeouterror", "service unavailable", "bad gateway",
        # 飞书瞬时错误码（限流/频率/数据未就绪）
        "99991400", "1254290", "1254291", "1254607",
    )
    return any(m in s for m in markers)


def _is_quota_error(exc: Exception) -> bool:
    """是否「额度/限流」错误（需要全局熔断）"""
    s = repr(exc).lower()
    return ("429" in s or "rate_limit" in s or "token plan" in s
            or "用量上限" in s)


def _setup_logging():
    logger.setLevel(logging.INFO)
    fh = RotatingFileHandler(LOG_PATH, maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8")
    fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logger.addHandler(fh)
    # stdout 也打一份（pythonw 下无效但不报错）
    sh = logging.StreamHandler()
    sh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logger.addHandler(sh)


def _load_state() -> dict:
    if os.path.exists(PROCESSED_STATE_PATH):
        try:
            with open(PROCESSED_STATE_PATH, "r", encoding="utf-8") as f:
                state = json.load(f)
        except Exception:
            return {}
        # 归一化：历史版本把 429（额度耗尽）也当确定性失败记了 attempts，
        # 导致记录被永久放弃。启动时把「最后错误是临时性」的失败条目
        # 标记为 transient，使其在额度恢复后能自动重试。
        fixed = 0
        for fp, st in state.items():
            if not isinstance(st, dict) or not st.get("failed"):
                continue
            err = st.get("last_error") or ""
            if not st.get("transient") and _is_transient_error(RuntimeError(err)):
                st["transient"] = True
                fixed += 1
        if fixed:
            logger.info("状态文件归一化：%d 条临时性失败标记为可重试", fixed)
            _save_state(state)   # 归一化结果立即落盘（否则进程退出即丢）
        return state
    return {}


def _save_state(state: dict) -> None:
    try:
        tmp = PROCESSED_STATE_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
        os.replace(tmp, PROCESSED_STATE_PATH)
    except Exception as e:
        logger.warning("状态文件写入失败: %s", e)


def _download_attachment(client, url: str, timeout: int = 60) -> bytes:
    """下载附件二进制（url 已带 extra=bitablePerm 参数）"""
    import requests
    headers = {"Authorization": f"Bearer {client.get_token()}"}
    resp = requests.get(url, headers=headers, timeout=timeout)
    if resp.status_code != 200:
        raise RuntimeError(f"附件下载失败 HTTP {resp.status_code}: {resp.text[:200]}")
    return resp.content


class PolicyWatcher:
    def __init__(self):
        feishu_cfg = load_feishu_config()
        from insurance_agent.infrastructure.feishu_bitable_client import load_client_from_config
        self._client = load_client_from_config(feishu_cfg)

        llm = create_llm_client()
        from insurance_agent.infrastructure.parsers.pymupdf_parser import PyMuPDFParser
        self._analyzer = AIAnalyzer(llm_client=llm, pdf_parser=PyMuPDFParser())
        self._writer = PolicyWriter(self._client)
        self._state = _load_state()
        # 额度熔断截止时间戳（0 = 未熔断）
        self._quota_until = 0.0

    def _process_record(self, record: dict) -> None:
        record_id = record["record_id"]
        fields = record.get("fields") or {}
        attachments = fields.get(ATTACHMENT_FIELD) or []
        if not attachments:
            return

        # 只处理第一个附件（当前一条记录对应一个保单文件）
        att = attachments[0]
        file_token = att.get("file_token", "")
        att_name = att.get("name", "unknown.pdf")
        att_url = att.get("url", "")
        fingerprint = f"{record_id}:{file_token}"

        st = self._state.get(fingerprint, {})
        attempts = st.get("attempts", 0)
        transient = bool(st.get("transient"))
        # ⚠️ 只有**确定性失败**才消耗 attempts；临时错误（额度/网络）不消耗，
        #    否则额度恢复后记录仍会被永久放弃（2026-11-30 实测踩坑）
        if attempts >= MAX_ATTEMPTS and not transient:
            logger.warning("记录 %s 已连续失败 %d 次，放弃（需人工处理）", fingerprint, MAX_ATTEMPTS)
            return
        if transient and st.get("transient_attempts", 0) >= TRANSIENT_MAX:
            logger.warning("记录 %s 临时性失败已达 %d 次，放弃（需人工处理）",
                           fingerprint, st.get("transient_attempts"))
            return

        if not att_url:
            logger.warning("附件缺少下载 url: %s", fingerprint)
            return

        logger.info("=== 处理记录 %s 附件 %s ===", fingerprint, att_name)
        try:
            # 1. 下载附件
            pdf_bytes = _download_attachment(self._client, att_url)
            if not pdf_bytes:
                raise RuntimeError("附件内容为空")

            # 2. 落临时文件
            import tempfile
            tmp_dir = tempfile.mkdtemp(prefix="policy_analysis_")
            pdf_path = os.path.join(tmp_dir, att_name if att_name.lower().endswith(".pdf") else att_name + ".pdf")
            with open(pdf_path, "wb") as f:
                f.write(pdf_bytes)

            try:
                # 3. AI 分析
                result = self._analyzer.analyze(pdf_path, file_name=att_name)
                logger.info(
                    "AI 分析完成(%s)：主保单号=%s 批单号=%s 类型=%s 人员=%d 告警=%s",
                    result["method"],
                    result["main_policy_number"],
                    result["batch_policy_number"],
                    result["policy_type"],
                    len(result["persons"]),
                    result["warnings"],
                )

                if result.get("error"):
                    raise RuntimeError(result["error"])

                # 4. 回写保险单表
                self._writer.write_policy_numbers(
                    record_id,
                    result["main_policy_number"],
                    result["batch_policy_number"],
                )

                # 5. 回写工人保险清单表
                if result["persons"]:
                    self._writer.write_persons(result["persons"], result)

                self._state[fingerprint] = {
                    "done": True,
                    "at": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "policy_number": result["main_policy_number"],
                    "batch_policy_number": result["batch_policy_number"],
                    "persons": len(result["persons"]),
                }
            finally:
                # 清理临时文件
                try:
                    os.remove(pdf_path)
                    os.rmdir(tmp_dir)
                except Exception:
                    pass

        except Exception as e:
            logger.exception("处理失败 %s: %s", fingerprint, e)
            if _is_transient_error(e):
                # 临时错误（MiniMax 额度/限流、网络、5xx）：
                #   不累加确定性失败次数 → 额度恢复后自动重试
                if _is_quota_error(e):
                    self._quota_until = time.time() + QUOTA_COOLDOWN
                    logger.warning("检测到额度/限流错误 → 全局熔断 %d 分钟（期间不做 LLM 调用）",
                                   QUOTA_COOLDOWN // 60)
                self._state[fingerprint] = {
                    "failed": True,
                    "transient": True,
                    "attempts": attempts,          # 保持不变，不消耗
                    "transient_attempts": st.get("transient_attempts", 0) + 1,
                    "last_error": str(e)[:500],
                    "at": time.strftime("%Y-%m-%d %H:%M:%S"),
                }
            else:
                # 确定性失败（PDF 损坏、格式无法识别等）：计入 attempts，
                # 连续 MAX_ATTEMPTS 次后放弃，避免无限重试
                self._state[fingerprint] = {
                    "failed": True,
                    "attempts": attempts + 1,
                    "last_error": str(e)[:500],
                    "at": time.strftime("%Y-%m-%d %H:%M:%S"),
                }

    def run_once(self) -> None:
        """单次轮询"""
        # 额度熔断中：跳过本轮，避免无谓的 LLM 调用与日志噪音
        if self._quota_until > time.time():
            remain = int(self._quota_until - time.time())
            logger.info("额度熔断中，剩余 %d 秒，跳过本轮", remain)
            return
        try:
            records = self._client.list_records(INSURANCE_POLICY_TABLE, page_size=500)
        except Exception as e:
            logger.exception("拉取保险单表失败: %s", e)
            return

        pending = 0
        for record in records:
            fields = record.get("fields") or {}
            policy_no = fields.get(POLICY_NO_FIELD)
            if policy_no:
                continue  # 已提取过，跳过
            if not fields.get(ATTACHMENT_FIELD):
                continue  # 无附件
            pending += 1
            self._process_record(record)

        if pending:
            _save_state(self._state)
        logger.info("本轮轮询：总记录 %d，待处理 %d", len(records), pending)

    def run_forever(self) -> None:
        logger.info("保单分析监听启动，轮询间隔 %ds，目标表 %s", POLL_INTERVAL, INSURANCE_POLICY_TABLE)
        while True:
            try:
                self.run_once()
            except Exception as e:
                logger.exception("轮询异常: %s", e)
            time.sleep(POLL_INTERVAL)


def main():
    import argparse
    ap = argparse.ArgumentParser(description="保单分析监听")
    ap.add_argument("--reset-failed", action="store_true",
                    help="清除所有失败记录的处理状态（让它们重新进入待处理队列）")
    ap.add_argument("--once", action="store_true", help="只跑一轮就退出（调试用）")
    args = ap.parse_args()

    _setup_logging()

    if args.reset_failed:
        state = _load_state()
        reset = 0
        for fp in list(state.keys()):
            st = state.get(fp) or {}
            if isinstance(st, dict) and st.get("failed"):
                state.pop(fp, None)
                reset += 1
        _save_state(state)
        logger.info("已清除 %d 条失败记录的处理状态（将重新处理）", reset)

    watcher = PolicyWatcher()
    if args.once:
        watcher.run_once()
        return
    watcher.run_forever()


if __name__ == "__main__":
    main()
