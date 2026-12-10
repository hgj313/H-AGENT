# -*- coding: utf-8 -*-
"""保单分析监听主程序（轮询）

每 POLL_INTERVAL 秒拉取「保险单」表，发现「保险单号为空」且有 PDF 附件的记录时：
    下载附件 → AI 分析（MiniMax 纯 AI + 保单号正则交叉校验）
             → 补齐保险期间（批单 → 用保单号查主保单的起止时间）
             → 回写「保险单」表（保险单号/批单号/保单类型/起始时间/起止时间）
             → 回写「工人保险清单」表（人员，按「姓名+证件号」替换）

关键设计：
1. **是否已处理**不再只看「保险单号是否为空」（2026-12-08 修复）：
   旧逻辑「保险单号非空 → 跳过」会让「有单号但缺 保单类型/起始时间/起止时间」
   的记录**永远**得不到补齐（实测 7 条卡了 4 天）。
   现在改为：无保险单号 → 处理；状态文件标记 `incomplete` → 重试（上限 3 轮）。
2. 状态文件记录失败重试次数，连续失败 MAX_ATTEMPTS 次后放弃并告警，防无限重试。
3. 不补历史：没有 `incomplete` 标记的已填单号记录一律跳过（不触发 LLM 调用）。
4. **批单补期间**（2026-12-04）：批单 PDF 里没有保险期间 → 用主保单号查主保单
   （`policy_analysis/policy_period.py`），主保单期间取自「保险单」表或本地保单库索引。
5. **无效附件不刷屏**（2026-12-04）：AI 提取 0 号 0 人 → 判为确定性失败并计入
   attempts，连续 3 次后放弃（此前会每 30s 无限重试、白烧 LLM 额度）。
6. **内容审核降级**（2026-12-08）：MiniMax 对整篇保单全文做输入审核，
   命中条款正文即返回 `input new_sensitive (1026)` → `ai_analyzer` 自动降级到
   「逐页细粒度提取」（单页通常不触发拦截）。
"""

import json
import logging
import os
import sys
import time
from datetime import datetime, timedelta
from logging.handlers import RotatingFileHandler

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from .config import (
    PROJECT_ROOT,
    INSURANCE_POLICY_TABLE,
    ATTACHMENT_FIELD,
    POLICY_NO_FIELD,
    BATCH_NO_FIELD,
    POLICY_TYPE_FIELD,
    POLICY_START_FIELD,
    POLICY_END_FIELD,
    POLL_INTERVAL,
    PROCESSED_STATE_PATH,
    LOG_PATH,
    load_feishu_config,
    create_llm_client,
)
from .ai_analyzer import AIAnalyzer
from .writer import PolicyWriter
from .policy_period import PolicyPeriodResolver
from . import roster_gate

logger = logging.getLogger("policy_analysis")

MAX_ATTEMPTS = 3

# 「字段仍缺失」的记录最多重试几轮
# ⚠️ 2026-12-08 新增：批单的止期来自「主保单期间」，若主保单 PDF 还没被上传，
#    止期就永远补不上 → 若无限重试，每 30s 白烧一次 LLM 额度。
#    故设上限，达上限后停止并告警，等人工/主保单到位后再处理。
INCOMPLETE_MAX_ATTEMPTS = 3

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
        # 主保单期间解析器（批单补齐起止时间用）
        self._period = PolicyPeriodResolver(client=self._client)
        self._state = _load_state()
        # 额度熔断截止时间戳（0 = 未熔断）
        self._quota_until = 0.0
        # 已放弃记录的告警去重集合：放弃是**终态**，每 30s 轮询都会重新扫到，
        # 若不去重会无限刷同样的 WARNING 把日志淹掉（2026-12-08 实测每轮 11 条）
        self._gave_up_warned = set()
        # 「人员已暂存、等保单起期」的记录指纹（每轮刷新，避免逐条读文件）
        self._pending: dict = {}

    # ==================== 待处理判定 ====================

    @staticmethod
    def _fingerprint(record: dict) -> str:
        """记录指纹：record_id + 首个附件的 file_token"""
        fields = record.get("fields") or {}
        atts = fields.get(ATTACHMENT_FIELD) or []
        file_token = atts[0].get("file_token", "") if atts else ""
        return "%s:%s" % (record.get("record_id", ""), file_token)

    @staticmethod
    def _missing_policy_fields(result: dict) -> list:
        """本次提取后「保险单」表仍缺的字段名列表"""
        missing = []
        if not result.get("main_policy_number"):
            missing.append(POLICY_NO_FIELD)
        if not result.get("policy_type"):
            missing.append(POLICY_TYPE_FIELD)
        if not result.get("overall_start_date"):
            missing.append(POLICY_START_FIELD)
        if not result.get("overall_end_date"):
            missing.append(POLICY_END_FIELD)
        if result.get("policy_type") == "批单" and not result.get("batch_policy_number"):
            missing.append(BATCH_NO_FIELD)
        return missing

    def _needs_work(self, record: dict) -> bool:
        """该记录是否还需要处理

        规则（2026-12-08 修复）
        ----------------------
        - 无附件 → 不处理
        - **无保险单号** → 从未提取过 → 必须处理
        - 有保险单号，但状态文件标记 `incomplete`（上次提取后字段仍缺）→ 重试
          （旧逻辑只看「保险单号非空」→ 这类记录永远被跳过，字段永远补不齐）
        - 否则 → 已完整处理过 → 跳过
        """
        fields = record.get("fields") or {}
        if not fields.get(ATTACHMENT_FIELD):
            return False
        if not fields.get(POLICY_NO_FIELD):
            return True
        fingerprint = self._fingerprint(record)
        # 人员已提取但保单未起期、已暂存 → 由 _flush_due_rosters 到期补写，
        # 不要重跑 LLM（省额度，且重跑会再被内容审核 1026 拦）
        # ⚠️ 用 getattr 兜底：老测试用 object.__new__ 装配实例，没有 _pending
        if fingerprint in (getattr(self, "_pending", None) or {}):
            return False
        st = self._state.get(fingerprint) or {}
        if not st.get("incomplete"):
            return False
        inc = st.get("incomplete_attempts", 0)
        if inc >= INCOMPLETE_MAX_ATTEMPTS:
            if fingerprint not in self._gave_up_warned:
                self._gave_up_warned.add(fingerprint)
                logger.warning("记录 %s 字段仍缺失 %s，重试 %d 次后停止（需人工处理）",
                               fingerprint, st.get("missing"), inc)
            return False
        return True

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
            if fingerprint not in self._gave_up_warned:
                self._gave_up_warned.add(fingerprint)
                logger.warning("记录 %s 已连续失败 %d 次，放弃（需人工处理）", fingerprint, MAX_ATTEMPTS)
            return
        if transient and st.get("transient_attempts", 0) >= TRANSIENT_MAX:
            if fingerprint not in self._gave_up_warned:
                self._gave_up_warned.add(fingerprint)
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

                # 兜底：AI 完全没识别出任何内容（无保单号、无批单号、无人员）
                #   典型场景：上传的是扫描件/手机照片件（文件名 IMG_xxxx.pdf），
                #   文字层是乱码 → AI 提取 0 人、0 号。
                #   ⚠️ 旧逻辑把它当**成功**处理 → 状态文件不记 failed →
                #      每 30s 重试一次、无限刷屏 + 白烧 LLM 额度。
                #   → 现在判定为**确定性失败**，计入 attempts，
                #      连续 MAX_ATTEMPTS 次后自动放弃，并留下告警日志。
                if (not result.get("main_policy_number")
                        and not result.get("batch_policy_number")
                        and not result.get("persons")):
                    raise RuntimeError(
                        "AI 未识别出任何保单信息（疑似非保单文件或扫描件无法识别）：%s" % att_name)

                # 4. 补齐保险期间
                #    批单 PDF 里通常**没有**保险期间，只有「批单生效日期」→
                #    用保单号去查主保单，从主保单取起始/起止时间。
                self._fill_period(result)

                # 5. 回写保险单表（保险单号/批单号/保单类型/起始时间/起止时间）
                self._writer.write_policy_numbers(
                    record_id,
                    result["main_policy_number"],
                    result["batch_policy_number"],
                    policy_type=result.get("policy_type", ""),
                    start_date=result.get("overall_start_date", ""),
                    end_date=result.get("overall_end_date", ""),
                )

                # 6. 回写工人保险清单表 —— **前置条件**（2026-12-08 用户需求）：
                #    只有「今天 >= 保单起始时间」才入库；起始时间在未来 → 暂存，
                #    到期由 _flush_due_rosters 自动补写。
                #    ⚠️ 2026-12-11：闸门已**下沉到 writer.write_persons**（唯一写入口），
                #       这里只读返回值里的 deferred 人数，不再自己判期 ——
                #       否则批量导入等旁路入口继续绕过（12-09 那批 12-15 起期的人
                #       就是这样进表的）。
                roster_stat = {}
                deferred_roster = False
                if result["persons"]:
                    roster_stat = self._writer.write_persons(
                        result["persons"], result,
                        record_id=record_id, fingerprint=fingerprint) or {}
                    deferred_roster = bool(int(roster_stat.get("deferred") or 0))
                    if deferred_roster:
                        logger.info(
                            "人员入库延后：保单 %s 起始时间 %s 未到（今天 %s），"
                            "%d 人已暂存，到期自动补写",
                            result["main_policy_number"] or result["batch_policy_number"],
                            roster_stat.get("deferred_start") or result.get("overall_start_date", ""),
                            time.strftime("%Y-%m-%d"), roster_stat.get("deferred"))

                # 记录哪些字段仍缺失 → 下一轮轮询继续重试
                # ⚠️ 2026-12-08 修复：旧逻辑只要「保险单号」非空就永远跳过，
                #    导致「有单号但缺 保单类型/起止时间」的记录永远补不齐。
                missing = self._missing_policy_fields(result)
                entry = {
                    "done": True,
                    "at": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "policy_number": result["main_policy_number"],
                    "batch_policy_number": result["batch_policy_number"],
                    "persons": len(result["persons"]),
                }
                if deferred_roster:
                    entry["persons_deferred"] = True
                    entry["deferred_start"] = (roster_stat.get("deferred_start")
                                               or result.get("overall_start_date", ""))
                if missing:
                    entry["incomplete"] = True
                    entry["missing"] = missing
                    entry["incomplete_attempts"] = st.get("incomplete_attempts", 0) + 1
                    logger.warning("记录 %s 字段仍缺失 %s（已重试 %d 次）",
                                   fingerprint, missing, entry["incomplete_attempts"])
                self._state[fingerprint] = entry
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

    # ==================== 保险期间补齐 ====================

    def _fill_period(self, result: dict) -> None:
        """补齐保险期间（批单 → 查主保单）

        背景（2026-12-04 用户反馈）
        --------------------------
        「批单」PDF 里**通常没有保险期间**，只有「批单生效日期」。
        实测例：批单-重庆优欣耀-7116013100260154699001.pdf
            保险单号 8116013100260154699000 / 批单号 7116013100260154699001
            批单生效日期 自2026年12月02日零时起生效
            → 期间缺失 → 人员行「起止时间」为空
        → 用**主保单号**去查主保单的期间补上。

        口径
        ----
        - **批单**：保险期间**一律**取主保单的（批单本身没有期间，
          AI 提取到的多半是误读），仅当主保单期间查不到时才保留 AI 值。
        - **主保单**：只在缺失时补（AI 提取的期间本身就是主保单的）。
        """
        ptype = result.get("policy_type", "")
        main_no = result.get("main_policy_number", "")
        batch_no = result.get("batch_policy_number", "")

        # ⚠️ 2026-12-11：类型为空时按「有没有批单号」推定。
        #    旧逻辑只在 ptype == "批单" 时才去主保单取期间；类型识别失败的批单
        #    会走到「主保单：只补空缺」分支，期间永远补不上 → 闸门判期无依据，
        #    而「保险单」表里那批空行正是这样产生的。
        if not ptype and (batch_no or main_no):
            ptype = "批单" if batch_no else "主保单"
            result["policy_type"] = ptype
            logger.info("保单类型缺失，按号推定：%s（主=%s 批=%s）", ptype, main_no, batch_no)

        if ptype == "主保单" and result.get("overall_start_date") and result.get("overall_end_date"):
            return  # 主保单期间齐全，无需查

        if not main_no and not batch_no:
            return

        try:
            period = self._period.resolve(main_no, batch_no)
        except Exception as e:
            logger.warning("解析主保单期间失败: %s", e)
            return

        if not period.found:
            logger.info("未找到主保单 %s 的保险期间，保留 AI 提取值（起始=%s 止期=%s）",
                        main_no or batch_no, result.get("overall_start_date"),
                        result.get("overall_end_date"))
            return

        if ptype == "批单":
            # 批单：主保单期间为准（覆盖 AI 值）
            result["overall_start_date"] = period.start_date or result.get("overall_start_date", "")
            result["overall_end_date"] = period.end_date or result.get("overall_end_date", "")
            logger.info("批单 %s：保险期间取自主保单 %s → %s ~ %s（来源=%s）",
                        batch_no, period.main_policy_number,
                        result["overall_start_date"], result["overall_end_date"],
                        period.source)
        else:
            # 主保单：只补空缺
            if not result.get("overall_start_date"):
                result["overall_start_date"] = period.start_date
            if not result.get("overall_end_date"):
                result["overall_end_date"] = period.end_date
            if period.start_date or period.end_date:
                logger.info("主保单 %s：补齐保险期间 → %s ~ %s（来源=%s）",
                            period.main_policy_number,
                            result["overall_start_date"], result["overall_end_date"],
                            period.source)

    # ==================== 人员入库前置条件（未起期暂存 → 到期补写） ====================

    def _flush_due_rosters(self) -> None:
        """把「已到保单起始时间」的暂存人员补写进「工人保险清单」

        背景：未起期的保单人员不立即入库（用户 2026-12-08 需求），但监听对每条
        记录只处理一次 → 必须由这里按时补写，否则人员永久缺失。
        """
        pending = roster_gate.load_pending()
        self._pending = pending
        if not pending:
            self._pending_key = None
            return

        due = roster_gate.due_keys(pending)
        if not due:
            earliest = min((str((e or {}).get("start_date") or "")
                            for e in pending.values()), default="-")
            # 同一状态只打一次：未来保单可能挂起几个月，若每 30s 打一行会把日志刷爆
            key = (len(pending), earliest)
            if key != getattr(self, "_pending_key", None):
                logger.info("人员入库暂存中：%d 条未到起始时间（最早 %s）",
                            len(pending), earliest)
                self._pending_key = key
            return

        changed = False
        for fp in due:
            entry = pending.get(fp) or {}
            persons = entry.get("persons") or []
            info = entry.get("policy_info") or {}
            if not persons:
                pending.pop(fp, None)
                changed = True
                continue

            # 期间原本解析不出的条目（2026-12-11）：每轮到达 retry_after 后重试解析
            #   —— 「保险单」表/本地库可能已经回填，届时无需人工干预即可自动入库
            if entry.get("unresolved"):
                decision = roster_gate.resolve_start(
                    info, resolver=getattr(self, "_period", None))
                if decision.unresolved:
                    entry["attempts"] = int(entry.get("attempts", 0)) + 1
                    if entry["attempts"] < roster_gate.UNRESOLVED_MAX_ATTEMPTS:
                        entry["retry_after"] = (
                            datetime.now() + timedelta(
                                seconds=roster_gate.UNRESOLVED_RETRY_SEC)
                        ).strftime("%Y-%m-%d %H:%M:%S")
                        entry["last_error"] = "保险期间仍无法确定（AI/主保单/人员行均为空）"
                        pending[fp] = entry
                        changed = True
                        logger.warning(
                            "暂存人员 %s 期间仍无法确定（第 %d 次），%d 小时后重试",
                            fp, entry["attempts"], roster_gate.UNRESOLVED_RETRY_SEC // 3600)
                        continue
                    logger.warning(
                        "暂存人员 %s 期间重试 %d 次仍无法确定，按旧口径入库（宁写不丢）",
                        fp, entry["attempts"])
                    entry.pop("unresolved", None)
                else:
                    entry.pop("unresolved", None)
                    entry.pop("retry_after", None)
                    entry["start_date"] = decision.raw
                    if not decision.started:
                        pending[fp] = entry
                        changed = True
                        logger.info("暂存人员 %s 期间已解析（%s），但尚未起期，继续等待",
                                    fp, decision.describe())
                        continue
                    logger.info("暂存人员 %s 期间已解析（%s），到期补写", fp, decision.describe())

            try:
                # gate=False：队列本身已经判过期，重复判期会把条目再次丢回队列
                stat = self._writer.write_persons(persons, info, gate=False)
            except Exception as e:
                entry["attempts"] = int(entry.get("attempts", 0)) + 1
                entry["last_error"] = str(e)[:300]
                pending[fp] = entry
                changed = True
                logger.exception("暂存人员补写失败 %s（第 %d 次）: %s",
                                 fp, entry["attempts"], e)
                continue
            # 写锁没拿到 / 批量失败（created=-1）都算未成功 → 留在队列下轮重试
            if (stat.get("error") or stat.get("created") == -1
                    or stat.get("updated") == -1):
                entry["attempts"] = int(entry.get("attempts", 0)) + 1
                entry["last_error"] = str(stat.get("error") or "写入未成功")[:300]
                pending[fp] = entry
                changed = True
                logger.warning("暂存人员补写未成功 %s（第 %d 次）：%s",
                               fp, entry["attempts"], stat)
                continue
            logger.info(
                "人员入库到期补写 %s：保单 %s（起始 %s）→ 新增 %d 更新 %d",
                fp, entry.get("policy_number") or entry.get("batch_policy_number"),
                entry.get("start_date"), stat.get("created"), stat.get("updated"))
            pending.pop(fp, None)
            changed = True

        self._pending = pending
        if changed:
            self._pending_key = None
            roster_gate.save_pending(pending)

    def run_once(self) -> None:
        """单次轮询"""
        # 0. 先补写「已到起始时间」的暂存人员（前置条件的配套：未起期人员不能永久滞留）
        try:
            self._flush_due_rosters()
        except Exception as e:
            logger.exception("暂存人员补写异常: %s", e)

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
            # ⚠️ 2026-12-08 修复：旧逻辑「保险单号非空就跳过」→
            #    「有单号但缺 保单类型/起始时间/起止时间」的记录永远不会被处理。
            #    现在改为按「字段完整性 + 状态文件 incomplete 标记」判定。
            if not self._needs_work(record):
                continue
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
