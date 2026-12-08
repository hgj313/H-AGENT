# -*- coding: utf-8 -*-
"""扫描件「人员名单页」逐页视觉识别

背景（2026-12-08）
------------------
黄河财险「10月1-5类80万含猝死·原始保单.pdf」是 **97 页文档的 36 页节选**，
其中 p21~p36 共 16 页是「雇员清单」（每页 37 人，合计约 592 人），
每页都是**整页扫描图**（零文字层）→ 常规文本提取完全无效。

`ai_analyzer._call_vision` 只能识别**首页**（`_MAX_PAGES` 限制 + 单次调用），
不足以覆盖 16 页名单。故本工具逐页渲染 → 逐页视觉识别 → 合并人员。

特点
----
* **逐页独立调用**：每页一次视觉请求，互不影响（某页失败只丢该页）
* **续跑**：结果落盘 `_vision_roster/<pdf名>.json`，中途失败可续
* **单页可校验**：每页单独存 raw 响应，便于复核错行
* 识别结果统一走 `persons` 结构，与 `ai_analyzer` 对齐

用法
----
    python -m policy_analysis.vision_roster <pdf路径> [--pages 21-36] [--apply]
"""

import argparse
import base64
import io
import json
import logging
import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from .config import PROJECT_ROOT  # noqa: E402

logger = logging.getLogger("vision_roster")

OUT_DIR = os.path.join(PROJECT_ROOT, "_vision_roster")

# 名单页专用的视觉提示词（强调「逐行抄录、一个不漏」）
_ROSTER_PROMPT = """你是一位严谨的保险单证录入员。请阅读这张保险保单的「雇员清单 / 被保险人清单」页面图片，
逐行抄录表格中的**全部**人员。

表格列（从左到右）：序号、姓名、身份证号、职务/工作类型、共同被保险人、风险等级

要求：
1. **一个不漏**：把本页每一行都抄录进来，不要省略、不要写"等"、不要截断。
2. **身份证号必须逐位准确**（18位，末位可能是X）。看不清的位用 ? 标记但不要漏掉这一行。
3. 姓名照抄，不要改写或补全。
4. 只输出 JSON，不要任何解释文字。

输出格式（严格遵守）：
{"persons":[{"name":"张三","id_number":"370303198001011234","job_title":"陶瓷原料准备工","company":"某某公司","risk_level":"3"}]}
"""


def _setup_logging() -> None:
    logger.setLevel(logging.INFO)
    logger.handlers.clear()
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    fh = logging.FileHandler(os.path.join(PROJECT_ROOT, "vision_roster.log"),
                             encoding="utf-8")
    fh.setFormatter(fmt)
    logger.addHandler(fh)
    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    logger.addHandler(sh)


def _render_page(pdf_path: str, page_idx: int, zoom: float = 2.4) -> str:
    """渲染指定页为 PNG → base64"""
    import pymupdf as fitz

    doc = fitz.open(pdf_path)
    page = doc[page_idx]
    pix = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom))
    # ⚠️ pix.save() 只接受文件名；用 tobytes("png") 直接拿字节流
    data = pix.tobytes("png")
    doc.close()
    return base64.b64encode(data).decode("ascii")


def _parse_persons(raw: str) -> list:
    """从模型响应里解析人员数组"""
    from insurance_agent.tools.json_stabilizer import parse_json_strict

    text = (raw or "").strip()
    if not text:
        return []
    try:
        data = parse_json_strict(text)
    except Exception:
        m = re.search(r"\{.*\}", text, re.S)
        if not m:
            return []
        try:
            data = parse_json_strict(m.group(0))
        except Exception:
            return []
    if isinstance(data, list):
        return [p for p in data if isinstance(p, dict)]
    if isinstance(data, dict):
        ps = data.get("persons")
        if isinstance(ps, list):
            return [p for p in ps if isinstance(p, dict)]
    return []


def _norm_person(p: dict) -> dict:
    """归一化人员字段"""
    name = str(p.get("name", "") or "").strip()
    id_no = str(p.get("id_number", "") or p.get("id", "") or "").strip()
    id_no = re.sub(r"\s+", "", id_no).upper()
    # 身份证号必须是 18 位（允许 ? 占位）
    if len(id_no) not in (15, 18):
        id_no = ""
    job = str(p.get("job_title", "") or p.get("job", "") or "").strip()
    company = str(p.get("company", "") or "").strip()
    risk = str(p.get("risk_level", "") or "").strip()
    return {"name": name, "id_number": id_no, "job_title": job,
            "company": company, "risk_level": risk}


# 姓名被表格字间距拆开的情形（实测：序号 47 真实姓名是「高陈家豪」，
# 但印成上下两行「高」/「陈家豪」，视觉模型会输出「高 陈家豪」带空格）
# → 去掉所有空白即可还原
def _clean_name(name: str) -> str:
    return re.sub(r"\s+", "", name or "").strip()


def recognize_roster_pages(pdf_path: str, pages: list, out_name: str = "",
                            zoom: float = 2.4) -> dict:
    """逐页视觉识别人员名单

    Returns:
        {"persons": [...], "pages": {...}, "raw": {...}}
    """
    from dotenv import load_dotenv
    load_dotenv(os.path.join(PROJECT_ROOT, "H-AGENT", ".env"))
    from .config import create_llm_client
    from langchain_core.messages import HumanMessage, SystemMessage

    llm = create_llm_client()

    os.makedirs(OUT_DIR, exist_ok=True)
    out_name = out_name or os.path.splitext(os.path.basename(pdf_path))[0]
    cache_path = os.path.join(OUT_DIR, "%s.json" % out_name)

    state = {"persons": [], "pages": {}, "raw": {}}
    if os.path.exists(cache_path):
        with open(cache_path, "r", encoding="utf-8") as f:
            state = json.load(f)
        logger.info("已载入缓存 %s（已有 %d 人）", cache_path, len(state.get("persons", [])))

    for pno in pages:
        prev = state.get("pages", {}).get(str(pno))
        if prev and prev.get("count") is not None:
            logger.info("第 %s 页已识别过（%d 人），跳过", pno, prev["count"])
            continue
        if prev and prev.get("error"):
            logger.info("第 %s 页上次失败，重试", pno)
        try:
            img_b64 = _render_page(pdf_path, pno - 1, zoom)
            content = [
                {"type": "text", "text": _ROSTER_PROMPT},
                {"type": "image_url",
                 "image_url": {"url": "data:image/png;base64,%s" % img_b64,
                               "detail": "high"}},
            ]
            resp = llm.invoke([SystemMessage(content="你是保险单证录入助手，只输出 JSON。"),
                                HumanMessage(content=content)])
            raw = resp.content if hasattr(resp, "content") else str(resp)
            state.setdefault("raw", {})[str(pno)] = raw[:4000]
            ps = [_norm_person(x) for x in _parse_persons(raw)]
            ps = [x for x in ps if x["name"] and x["id_number"]]
            state.setdefault("pages", {})[str(pno)] = {
                "count": len(ps), "at": time.strftime("%Y-%m-%d %H:%M:%S")}
            state.setdefault("persons", []).extend(ps)
            logger.info("第 %s 页识别 %d 人（累计 %d）", pno, len(ps),
                        len(state["persons"]))
            with open(cache_path, "w", encoding="utf-8") as f:
                json.dump(state, f, ensure_ascii=False, indent=2)
        except Exception as e:
            logger.exception("第 %s 页识别失败: %s", pno, str(e)[:200])
            state.setdefault("pages", {})[str(pno)] = {"error": str(e)[:200]}
            with open(cache_path, "w", encoding="utf-8") as f:
                json.dump(state, f, ensure_ascii=False, indent=2)

    # 去重（同名 + 同证件号）
    seen = set()
    uniq = []
    for p in state.get("persons", []):
        p["name"] = _clean_name(p["name"])
        k = (p["name"], p["id_number"])
        if k in seen:
            continue
        seen.add(k)
        uniq.append(p)
    state["persons"] = uniq
    with open(cache_path, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
    logger.info("识别完成：%d 人（去重后），缓存 %s", len(uniq), cache_path)
    return state


def main():
    ap = argparse.ArgumentParser(description="扫描件人员名单逐页视觉识别")
    ap.add_argument("pdf", help="PDF 路径")
    ap.add_argument("--pages", default="", help="页码范围，如 21-36（默认全篇）")
    ap.add_argument("--zoom", type=float, default=2.4)
    ap.add_argument("--dump", action="store_true", help="只打印识别结果，不写表")
    args = ap.parse_args()

    _setup_logging()

    if args.pages:
        m = re.match(r"^(\d+)-(\d+)$", args.pages.strip())
        if m:
            pages = list(range(int(m.group(1)), int(m.group(2)) + 1))
        else:
            pages = [int(x) for x in args.pages.split(",") if x.strip()]
    else:
        import pymupdf as fitz
        doc = fitz.open(args.pdf)
        pages = list(range(1, doc.page_count + 1))
        doc.close()

    state = recognize_roster_pages(args.pdf, pages, zoom=args.zoom)
    ps = state.get("persons", [])
    print("\n识别到 %d 人" % len(ps))
    for x in ps[:20]:
        print("  %-10s %-20s %-16s %s" % (x["name"], x["id_number"],
                                         x["job_title"][:16], x["company"][:24]))
    if len(ps) > 20:
        print("  ... 其余 %d 人见缓存" % (len(ps) - 20))
    print("\n每页统计: %s" % {k: v.get("count") for k, v in state.get("pages", {}).items()})


if __name__ == "__main__":
    main()
