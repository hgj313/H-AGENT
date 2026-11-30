# -*- coding: utf-8 -*-
"""补全「保险单」表中「保险单号」为空的记录

流程（离线一次性，可安全重跑）：
  1. 扫表找「保险单号」为空且有附件的记录
  2. 用飞书附件字段自带的 url（含 bitablePerm）下载 PDF 到临时目录
  3. MiniMax-M3 全量 AI 分析 → 保险单号 / 批单号 / 人员
  4. 回写「保险单」表（号码）+ 「工人保险清单」（人员）

⚠️ 与常驻 watcher 的关系：watcher 对这 9 条已 attempts=3 处于「放弃」状态，
   不会重复处理；本脚本手动补完后，watcher 因「保险单号」已非空也不会再捞它们。
"""
import json
import os
import sys
import tempfile
import time

sys.stdout.reconfigure(encoding="utf-8")
PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, PROJECT_ROOT)

from policy_analysis.config import (  # noqa: E402
    INSURANCE_POLICY_TABLE,
    create_llm_client,
    load_feishu_config,
)
from policy_analysis.writer import PolicyWriter  # noqa: E402
from insurance_agent.infrastructure.feishu_bitable_client import (  # noqa: E402
    load_client_from_config,
)

REPORT_PATH = os.path.join(PROJECT_ROOT, "_fill_empty_policy_no.json")


def _sc(v):
    if isinstance(v, list):
        v = v[0] if v else ""
    if isinstance(v, dict):
        return v.get("text") or v.get("name") or ""
    return v or ""


def _client():
    return load_client_from_config(load_feishu_config())


def fetch_pending(client):
    """找出「保险单号」为空且有附件的记录"""
    out = []
    recs = client.list_records(INSURANCE_POLICY_TABLE, page_size=500)
    for r in recs:
        f = r.get("fields") or {}
        if str(_sc(f.get("保险单号"))).strip():
            continue
        atts = f.get("保单") or []
        if not atts:
            continue
        out.append({"record_id": r["record_id"], "att": atts[0]})
    return out


def download(client, att, dest_dir):
    """下载附件

    ⚠️ 必须用飞书附件字段自带的 url（内含 ?extra={"bitablePerm":{...}}），
       手工拼 medias/{token}/download 会因缺权限校验返回 400。
    """
    import requests
    url = att.get("url") or ""
    if not url:
        return None, "附件缺少 url"
    headers = {"Authorization": "Bearer %s" % client.get_token()}
    for attempt in range(3):
        try:
            resp = requests.get(url, headers=headers, timeout=180)
            if resp.status_code == 200 and resp.content[:4] == b"%PDF":
                path = os.path.join(dest_dir, att.get("name") or "x.pdf")
                if not path.lower().endswith(".pdf"):
                    path += ".pdf"
                with open(path, "wb") as f:
                    f.write(resp.content)
                return path, ""
            last = "HTTP %s body=%s" % (resp.status_code, resp.text[:120])
        except Exception as e:
            last = repr(e)[:200]
        time.sleep(2 + attempt * 3)
    return None, last


def main():
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0, help="只处理前 N 条（0=全部）")
    args = ap.parse_args()

    from insurance_agent.infrastructure.parsers.pymupdf_parser import PyMuPDFParser
    from policy_analysis.ai_analyzer import AIAnalyzer

    client = _client()
    llm = create_llm_client()
    analyzer = AIAnalyzer(llm_client=llm, pdf_parser=PyMuPDFParser())
    writer = PolicyWriter(client)

    pending = fetch_pending(client)
    if args.limit:
        pending = pending[:args.limit]
    print("待补全记录: %d 条" % len(pending))
    report = []

    for i, item in enumerate(pending, 1):
        rid = item["record_id"]
        att = item["att"]
        name = att.get("name")
        print("\n[%d/%d] %s" % (i, len(pending), name))
        tmp_dir = tempfile.mkdtemp(prefix="fill_pol_")
        try:
            path, err = download(client, att, tmp_dir)
            if not path:
                print("   ✗ 下载失败: %s" % err)
                report.append({"record_id": rid, "name": name, "error": "download: " + err})
                continue
            print("   下载成功: %d bytes" % os.path.getsize(path))

            result = analyzer.analyze(path, file_name=name)
            print("   AI: method=%s 主=%s 批=%s 类型=%s 人员=%d"
                  % (result.get("method"), result.get("main_policy_number"),
                     result.get("batch_policy_number"), result.get("policy_type"),
                     len(result.get("persons") or [])))
            if result.get("warnings"):
                print("   告警: %s" % result["warnings"])
            if result.get("error"):
                print("   ✗ 分析错误: %s" % result["error"])
                report.append({"record_id": rid, "name": name,
                               "error": result["error"], "result": result})
                continue

            # 回写保险单号 / 批单号
            writer.write_policy_numbers(rid, result["main_policy_number"],
                                        result["batch_policy_number"])
            print("   ✓ 已回写保险单号/批单号")

            # 回写人员
            stat = {"created": 0, "updated": 0}
            if result.get("persons"):
                stat = writer.write_persons(result["persons"], result)
                print("   ✓ 人员回写: %s" % stat)

            report.append({
                "record_id": rid, "name": name,
                "main_policy_number": result["main_policy_number"],
                "batch_policy_number": result["batch_policy_number"],
                "policy_type": result.get("policy_type"),
                "persons": len(result.get("persons") or []),
                "person_stat": stat,
                "warnings": result.get("warnings"),
                "at": time.strftime("%Y-%m-%d %H:%M:%S"),
            })
        except Exception as e:
            import traceback
            traceback.print_exc()
            report.append({"record_id": rid, "name": name, "error": repr(e)[:400]})
        finally:
            try:
                for fn in os.listdir(tmp_dir):
                    os.remove(os.path.join(tmp_dir, fn))
                os.rmdir(tmp_dir)
            except Exception:
                pass

    with open(REPORT_PATH, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
    ok = sum(1 for r in report if not r.get("error"))
    print("\n=== 完成: 成功 %d / 失败 %d ===" % (ok, len(report) - ok))
    print("报告: %s" % REPORT_PATH)


if __name__ == "__main__":
    main()
