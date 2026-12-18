#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""freebie-site 全量普查脚本：按 vendors.json 补齐尚未收录的目标厂商（手动触发或定期运行）。

流程：
1. 读取 data.json 与 vendors.json，找出「尚未覆盖、且不在冷却期」的目标厂商；
2. 每批最多 BATCH_TARGETS 个目标：用 Tavily 搜索（每个目标 1~2 条查询），把摘要汇总；
3. 调用 Gemini（JSON 模式）让模型只依据搜索资料输出候选新增条目（adds + reason + source）；
4. 脚本逐条严格校验：字段规范、id 不重复、source/u 域名必须来自本次搜索结果、名称/链接不重复；
5. 通过的条目按分类插入 data.json；同时把每个目标的 checked / outcome 写回 vendors.json；
6. 无新增时不改 data.json；有改动时由工作流提交并推送。

环境变量：
  GEMINI_API_KEY  必填（仓库 Secrets）
  TAVILY_API_KEY  必填（仓库 Secrets）
  GEMINI_MODEL    可选，默认同 update_data.py 的 gemini-3.5-flash-lite

用法：
  python scripts/survey_data.py                       # 普查全部缺口厂商（冷却期内的跳过）
  python scripts/survey_data.py --categories api,tool # 只普查指定分类
  python scripts/survey_data.py --max-targets 20      # 本次最多检查多少个目标
  python scripts/survey_data.py --force               # 忽略冷却期，重查所有未覆盖目标
"""

from __future__ import annotations

import argparse
import json
import re
import time
import urllib.parse

import update_data as ud

BATCH_TARGETS = 5          # 每次调用 Gemini 处理的目标厂商数
MAX_QUERIES_PER_TARGET = 2
RESULTS_PER_QUERY = 4
SNIPPET_LEN = 450
MAX_ADDS_PER_TARGET = 3
MAX_ADDS_PER_BATCH = 8
GEMINI_MIN_INTERVAL = 5.0  # 两次 Gemini 调用之间的最小间隔（秒），避免触发免费层 15 RPM

SECOND_LEVEL = {"com", "net", "org", "gov", "edu", "ac", "co", "or", "ne", "go", "mil", "nic", "gob", "gouv"}
CC_TLDS = {"cn", "hk", "tw", "mo", "jp", "kr", "sg", "in", "au", "nz", "uk", "ie", "fr", "de", "nl", "be", "ch",
           "at", "it", "es", "pt", "se", "no", "fi", "dk", "pl", "cz", "ru", "ua", "tr", "il", "ae", "sa", "eg",
           "za", "ng", "ke", "br", "mx", "ar", "cl", "pe", "ca", "us", "my", "ph", "id", "th", "vn", "pk", "bd",
           "lk", "gr", "ro", "hu", "bg", "hr", "sk", "si", "lt", "lv", "ee", "is", "lu", "mt", "cy"}

# 第三方汇总/比价/优惠/博客站点：可以出现在 source 证据里，但绝不能作为条目的 u（官网链接）
THIRD_PARTY_HOSTS = {
    "yangmao.ai", "grabaicredits.com", "free-llm.com", "freetier.co", "freecredits.ai", "devshot.co",
    "watasu.io", "faun.dev", "owrbit.com", "cnblogs.com", "csdn.net", "juejin.cn", "zhihu.com",
    "medium.com", "dev.to", "reddit.com", "youtube.com", "bilibili.com", "producthunt.com", "g2.com",
    "trustpilot.com", "sourceforge.net", "alternativeto.net", "toolify.ai", "aipricing.dev",
}

SURVEY_PROMPT = """你是一个「免费福利清单」网站的补全调查员。今天是 {{today}}（北京时间）。
任务：根据【搜索资料】，为下面尚未收录的目标厂商查找是否有值得新增到 data.json 的「免费福利」，只输出确实有官方依据的候选条目。

【目标厂商】（必须逐个在 results 里回应，vendor 名称原样返回）
{{targets}}

【已收录条目（id｜分类｜名称｜核心额度）】—— 不得重复新增已有条目，也不得复用这些 id
{{covered}}

【收录范围与分类】
- api=AI 大模型 / 语音 / 图像 / 视频 API 的免费 Token、免费层额度
- tool=AI 编程工具 / 代码助手 / AI 构建工具的免费版或免费额度
- vps=免费云服务器 / 长期免费实例 / 免费试用云主机
- host=免费网站托管 / 静态托管 / 服务端托管
- domain=免费域名 / 免费子域名
- program=学生 / 初创企业扶持计划（申请制免费资源）

【收录标准】
- 只依据【搜索资料】里的信息，不要凭记忆补充。
- 必须有明确的实质性免费福利：免费额度（数字/次数/Token）、免费层（free tier）、免费计划、免费试用、申请制免费资源。
- 资料没有写明具体免费内容、只有“免费注册/免费开始”之类广告语、或信息明显过时的，不要新增，宁缺毋滥。
- 同一厂商同一产品已在【已收录条目】里出现时，不要新增（add 只用于全新条目），在 note 里说明已存在即可。
- 每个新增条目必须给出 reason（中文依据，≤120 字）和 source（必须原样复制【搜索资料】里出现过的 URL）。
- item 的 u 必须是该厂商官网 / 官方定价页 / 官方文档页的链接，其域名必须来自【搜索资料】里出现过的网站，不允许编造链接。
- 目标厂商后标注了「官网域名」的，u 必须使用该官方域名（或其子域，如 docs.xxx.com）下的链接；严禁使用其他站点。
- u 严禁使用第三方汇总/比价/优惠/博客站点（如 yangmao.ai、grabaicredits.com、free-llm.com、freetier.co、freecredits.ai、devshot.co、watasu.io、faun.dev、owrbit.com、cnblogs.com、CSDN、知乎等）；如果【搜索资料】里没有出现厂商官方（含官方文档/定价子域）的链接，宁可不新增该条目，在 note 里说明“仅找到第三方信息，缺少官方链接”。
- s：只有 u 与 source 都是厂商官方页面时才可标 "ok"；只要有一方是第三方信息、或细节待确认就标 "check"；限时活动即将截止用 "ending" 并写 end（YYYY-MM-DD）。
- card：需绑信用卡 true，不需要 false，不确定 null。cn：国内可直连 true（国产品牌/有国内站），否则 false。

【字段规范】item 必须包含：c,n,o,d,t,card,cn,v,u,s（可选 end）
- id 写在 add 层（item 里不要写 id），小写字母/数字/连字符，2~40 字符，如 huawei-modelarts、minimax-api、cohere
- n：名称（品牌 + 产品名，≤30 字）；o：一句话核心额度（≤40 字）；d：限制/坑/注意事项（1~3 句，≤120 字）
- t：forever=永久免费 / new=新用户赠送 / trial=限时活动 / apply=申请制
- v：固定为 "{{today}}"

【输出格式】只输出一个 JSON 对象，不要 markdown 代码块，不要任何额外文字：
{"results":[{"vendor":"目标厂商名（与上面清单完全一致）","adds":[{"id":"...","item":{"c":"api","n":"...","o":"...","d":"...","t":"forever","card":false,"cn":false,"v":"{{today}}","u":"https://...","s":"ok"},"reason":"...","source":"https://..."}],"note":"没找到时说明查到了什么/为什么没收录"}],"summary":"本批总结"}
- results 必须覆盖【目标厂商】里的每一个厂商，顺序一致；没有可新增的就 "adds":[] 并写 note。
- 每个厂商最多 {{per_target}} 个 adds，本批最多 {{per_batch}} 个 adds。

【搜索资料】
{{search}}
"""


# ---------------------------------------------------------------- 域名工具

def _host(url):
    try:
        return (urllib.parse.urlsplit(str(url)).hostname or "").lower().lstrip(".").rstrip(".")
    except Exception:
        return ""


def host_root(url):
    """粗略取域名的可注册根域：a.b.example.com.cn -> example.com.cn；sub.example.com -> example.com。"""
    h = _host(url)
    if h.startswith("www."):
        h = h[4:]
    parts = [p for p in h.split(".") if p]
    if len(parts) >= 3 and parts[-2] in SECOND_LEVEL and parts[-1] in CC_TLDS:
        return ".".join(parts[-3:])
    if len(parts) >= 2:
        return ".".join(parts[-2:])
    return h


def _in_domains(url, domains):
    """链接的主机名是否属于给定官方域名列表（含其子域）。"""
    h = _host(url)
    if not h:
        return False
    for d in domains or []:
        d = str(d).strip().lower().lstrip(".")
        if d and (h == d or h.endswith("." + d)):
            return True
    return False


def normalize_url(url):
    """去重用的规范化 URL：忽略协议、www.、查询串、锚点和末尾斜杠。"""
    try:
        p = urllib.parse.urlsplit(str(url).strip())
        h = (p.hostname or "").lower()
        if h.startswith("www."):
            h = h[4:]
        path = (p.path or "/").rstrip("/") or "/"
        return f"{h}{path}".lower()
    except Exception:
        return str(url).strip().lower()


def normalize_name(name):
    return re.sub(r"[\s·()（）\-_/|,，.。:：]+", "", str(name or "").lower())


# ---------------------------------------------------------------- 搜索

def search_target(target):
    """搜索一个目标厂商，返回 (blocks, urls, ok, errors)。配置了 domains 时额外做一次限定官方域名的搜索。"""
    blocks, urls, ok, errors = [], [], 0, []
    queries = [str(q).strip() for q in (target.get("queries") or []) if str(q).strip()]
    doms = [str(d).strip().lower() for d in (target.get("domains") or []) if str(d).strip()]
    jobs = [(q, None) for q in queries[:MAX_QUERIES_PER_TARGET]]
    if doms:
        jobs.append((queries[0] if queries else str(target.get("vendor") or ""), {"include_domains": doms[:5]}))
    for q, extra in jobs:
        opts = {"max_results": RESULTS_PER_QUERY}
        if extra:
            opts.update(extra)
        try:
            results = ud.call_tavily(q, opts)
        except Exception as e:
            errors.append(f"{q}: {e}")
            continue
        ok += 1
        lines = [f"查询：{q}" + (f"（限定官方域名：{', '.join(doms[:3])}）" if extra else "")]
        if not results:
            lines.append("（无结果）")
        for r in results[:RESULTS_PER_QUERY]:
            url = str(r.get("url") or "").strip()
            if not url:
                continue
            title = str(r.get("title") or "").strip()
            date = str(r.get("published_date") or "").strip()
            content = re.sub(r"\s+", " ", str(r.get("content") or "")).strip()[:SNIPPET_LEN]
            lines.append(f"- {title or url}" + (f"（{date[:10]}）" if date else "") + f" | {url}")
            if content:
                lines.append(f"  {content}")
            urls.append(url)
        blocks.append("\n".join(lines))
    return blocks, urls, ok, errors


# ---------------------------------------------------------------- 模型输出校验与写入

def _text_mentions_host(text, url):
    """搜索资料正文里是否提到过该链接的域名（含子域简写，如 platform.claude.com / claude.com）。"""
    h = _host(url)
    if not h or not text:
        return False
    root = host_root(url)
    t = text.lower()
    return h in t or (root and root in t)


def accept_add(add, data, allowed_roots, allowed_urls, batch_text="", official_domains=None):
    """校验一条模型给出的 add；通过返回 {"ok": True, "item": clean}，否则 {"error": ...}。"""
    if not isinstance(add, dict):
        return {"error": "add 不是 JSON 对象"}
    oid = str(add.get("id") or "").strip()
    item = add.get("item")
    reason = str(add.get("reason") or "").strip()
    source = str(add.get("source") or "").strip()
    if not reason:
        return {"error": "缺少 reason"}
    if not source.startswith("https://"):
        return {"error": f"source 不是 https 链接: {source[:60]!r}"}
    if source not in allowed_urls and host_root(source) not in allowed_roots:
        return {"error": f"source 不在本次搜索结果内: {source[:80]}"}
    if not isinstance(item, dict):
        return {"error": "缺少 item 对象"}
    if not ud.ID_RE.match(oid):
        return {"error": f"id 非法: {oid!r}"}
    items = data["items"]
    if any(it.get("id") == oid for it in items):
        return {"error": f"id 已存在: {oid}"}

    it = dict(item)
    it.pop("id", None)
    it["id"] = oid
    it["v"] = ud.TODAY_S  # 本次搜索核实，统一记为今天
    if not it.get("s"):
        it["s"] = "check"
    errs, clean = ud.validate_item(it)
    if errs:
        return {"error": "字段校验失败：" + "；".join(errs[:3])}
    if host_root(clean["u"]) in THIRD_PARTY_HOSTS:
        return {"error": f"u 使用了第三方汇总/博客站点，需改为厂商官网链接: {clean['u'][:80]}"}
    doms = [str(d).strip().lower().lstrip(".") for d in (official_domains or []) if str(d).strip()]
    if doms:
        if not _in_domains(clean["u"], doms):
            return {"error": f"u 不是目标厂商官网域名（允许 {'/'.join(doms[:3])}）: {clean['u'][:80]}"}
    elif host_root(clean["u"]) not in allowed_roots and not _text_mentions_host(batch_text, clean["u"]):
        return {"error": f"u 的域名不在本次搜索结果内: {clean['u'][:80]}"}
    # 只有 u 与 source 都来自官方时才允许标 ok，否则降级为 check
    if clean.get("s") == "ok":
        if doms:
            official_ok = _in_domains(clean["u"], doms) and _in_domains(source, doms)
        else:
            official_ok = host_root(clean["u"]) in allowed_roots
        if not official_ok:
            clean["s"] = "check"

    norm_u = normalize_url(clean["u"])
    new_name = normalize_name(clean["n"])
    for old in items:
        if normalize_url(old.get("u", "")) == norm_u:
            return {"error": f"与已有条目 {old['id']} 的链接相同"}
        old_name = normalize_name(old.get("n", ""))
        if old_name and new_name and (
            old_name == new_name
            or (len(new_name) >= 4 and new_name in old_name)
            or (len(old_name) >= 4 and old_name in new_name)
        ):
            return {"error": f"与已有条目 {old['id']} 名称重复"}
    return {"ok": True, "item": clean}


def insert_item(data, clean):
    items = data["items"]
    pos = len(items)
    for i in range(len(items) - 1, -1, -1):
        if items[i].get("c") == clean.get("c"):
            pos = i + 1
            break
    items.insert(pos, clean)


def format_reason(text):
    return str(text or "").replace("|", "\\|").replace("\n", " ").strip()


# ---------------------------------------------------------------- 模型调用

def call_model(prompt):
    """调用 Gemini 并解析 JSON；解析失败时带纠错提示重试一次。"""
    resp, model = ud.call_gemini(prompt)
    text, finish = ud.extract_result(resp)
    try:
        return ud.parse_json_object(text), model
    except ValueError as e:
        ud.log(f"  模型输出无法解析为 JSON（{e}）；原文前 300 字符：{text[:300]!r}")
        repair = prompt + (
            "\n\n【重要】你上一次的输出无法被程序解析为 JSON 对象。"
            "请只输出一个严格的 JSON 对象：不要代码块标记（```）、不要任何解释文字、"
            "字符串内双引号必须转义、不能有尾逗号，字段与格式同上。"
        )
        resp, model = ud.call_gemini(repair)
        text, finish = ud.extract_result(resp)
        try:
            return ud.parse_json_object(text), model
        except ValueError as e2:
            raise RuntimeError(f"重试后仍无法解析 JSON（{e2}）；原文前 300 字符：{text[:300]!r}")


def fill_prompt(today, targets_text, covered_text, search_text):
    return (SURVEY_PROMPT.replace("{{today}}", today)
            .replace("{{targets}}", targets_text)
            .replace("{{covered}}", covered_text)
            .replace("{{per_target}}", str(MAX_ADDS_PER_TARGET))
            .replace("{{per_batch}}", str(MAX_ADDS_PER_BATCH))
            .replace("{{search}}", search_text))


def save_vendors(vendors):
    ud.VENDORS_FILE.write_text(json.dumps(vendors, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def write_summary(todo_count, batches_ok, batches_err, added_detail, report_rows, data_before, data, vendors, model):
    cov = ud.vendor_coverage(data, vendors)
    lines = [f"## freebie-site 全量普查 {ud.TODAY_S}（模型 `{model or '未知'}`）", ""]
    lines.append(f"- 本次检查目标厂商 {todo_count} 个；成功批次 {batches_ok}，失败批次 {batches_err}")
    lines.append(f"- 新增条目 {len(added_detail)} 条：条目 {len(data_before['items'])} → {len(data['items'])} 条")
    lines.append(f"- 目标厂商覆盖：{cov['covered']}/{cov['total']}，剩余缺口 {len(cov['missing'])}")
    lines.append("")
    if added_detail:
        lines += ["### 新增条目", "", "| id | 分类 | 名称 | 核心额度 | 来源 |", "| --- | --- | --- | --- | --- |"]
        for a in added_detail:
            lines.append(f"| `{a['id']}` | {a['c']} | {format_reason(a['n'])} | {format_reason(a['o'])} | {format_reason(a['source'])} |")
        lines.append("")
    if report_rows:
        lines += ["### 目标厂商处理结果", "", "| 厂商 | 分类 | 结果 | 说明 |", "| --- | --- | --- | --- |"]
        for row in report_rows:
            lines.append(f"| {format_reason(row[0])} | {row[1]} | {row[2]} | {format_reason(row[3])[:200]} |")
        lines.append("")
    ud.write_step_summary("\n".join(lines) + "\n")


# ---------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser(description="freebie-site 目标厂商全量普查")
    ap.add_argument("--categories", default="all", help="逗号分隔的分类（api,tool,vps,host,domain,program）或 all")
    ap.add_argument("--max-targets", type=int, default=0, help="本次最多检查多少个目标厂商（0 = 不限制）")
    ap.add_argument("--force", action="store_true", help="忽略冷却期，重查所有未覆盖目标")
    args = ap.parse_args()

    if not ud.DATA_FILE.exists():
        ud.log(f"找不到 {ud.DATA_FILE}")
        return 1
    try:
        data = json.loads(ud.DATA_FILE.read_text(encoding="utf-8"))
    except Exception as e:
        ud.log(f"data.json 不是合法 JSON：{e}")
        return 1
    for k in ("updated", "items", "changes"):
        if k not in data:
            ud.log(f"data.json 缺少字段 {k}")
            return 1
    if len(data["items"]) < 20:
        ud.log(f"data.json 条目数异常（{len(data['items'])} < 20），中止")
        return 1

    vendors = ud.load_vendors()
    if not vendors.get("targets"):
        ud.log("vendors.json 不存在或 targets 为空，中止")
        return 1

    if str(args.categories).strip().lower() in ("", "all"):
        cats = set(ud.CATS)
    else:
        cats = {x.strip() for x in str(args.categories).split(",") if x.strip()}
        unknown = cats - set(ud.CATS)
        if unknown:
            ud.log(f"未知分类 {sorted(unknown)}，可选：{list(ud.CATS)}")
            return 1

    cov = ud.vendor_coverage(data, vendors)
    todo = [t for t in cov["missing"] if t.get("c") in cats and (args.force or ud.vendor_due(t, ud.TODAY))]
    todo.sort(key=lambda t: (str(t.get("checked") or ""), str(t.get("c") or ""), str(t.get("vendor") or "")))
    if args.max_targets and args.max_targets > 0:
        todo = todo[:args.max_targets]

    ud.log(f"普查开始：{ud.TODAY_S}；目标厂商 {cov['total']}，已覆盖 {cov['covered']}，"
           f"缺口 {len(cov['missing'])}，本次待查 {len(todo)}（分类 {sorted(cats)}）")
    if not todo:
        ud.log("没有需要普查的目标厂商（全部已覆盖或仍在冷却期内；可加 --force 强制重查）")
        return 0

    data_before = json.loads(json.dumps(data, ensure_ascii=False))
    report_rows, added_detail = [], []
    batches_ok = batches_err = 0
    model = ""

    for bi in range(0, len(todo), BATCH_TARGETS):
        batch = todo[bi:bi + BATCH_TARGETS]
        bno = bi // BATCH_TARGETS + 1
        blocks, batch_urls, ok, errs = [], [], 0, []
        for t in batch:
            b, urls, n_ok, e = search_target(t)
            ok += n_ok
            batch_urls += urls
            errs += e
            body = "\n\n".join(b) if b else "（无搜索结果）"
            blocks.append(f"### [目标 {t['vendor']}]（分类参考：{t['c']}）\n{body}")
        allowed_roots = {host_root(u) for u in batch_urls if host_root(u)}
        allowed_urls = {u.strip() for u in batch_urls}
        batch_text = "\n".join(blocks).lower()
        ud.log(f"[批 {bno}] 目标：{'、'.join(str(t['vendor']) for t in batch)}；"
               f"搜索 {ok} 条成功，{len(batch_urls)} 个结果")
        if errs:
            ud.log("  部分搜索失败：" + "；".join(errs[:3]))
        if ok == 0:
            ud.log("  本批搜索全部失败，跳过（目标保持未普查状态，下次重试）")
            batches_err += 1
            for t in batch:
                report_rows.append((t["vendor"], t["c"], "error", "搜索全部失败"))
            continue

        targets_text = "\n".join(
            f"- {t['vendor']}（分类参考：{t['c']}；相关名称：{'、'.join(str(x) for x in (t.get('names') or []))}"
            + (f"；官网域名：{'、'.join(str(x) for x in (t.get('domains') or []))}" if t.get('domains') else "")
            + "）"
            for t in batch
        )
        covered_text = "\n".join(
            f"- {it['id']}｜{it['c']}｜{it['n']}｜{it['o']}" for it in data["items"]
        )
        prompt = fill_prompt(ud.TODAY_S, targets_text, covered_text, "\n\n".join(blocks))
        try:
            patch, model = call_model(prompt)
        except Exception as e:
            ud.log(f"  模型调用/解析失败：{e}")
            batches_err += 1
            for t in batch:
                report_rows.append((t["vendor"], t["c"], "error", str(e)[:120]))
            time.sleep(GEMINI_MIN_INTERVAL)
            continue

        results = patch.get("results") if isinstance(patch, dict) else None
        if not isinstance(results, list):
            results = []
        by_vendor = {}
        for r in results:
            if isinstance(r, dict):
                key = str(r.get("vendor") or "").strip()
                if key:
                    by_vendor[key] = r
        batch_added = 0
        for t in batch:
            vendor = str(t["vendor"]).strip()
            r = by_vendor.get(vendor)
            if not isinstance(r, dict):
                report_rows.append((vendor, t["c"], "skipped", "模型未返回该厂商结果，保持未普查"))
                ud.log(f"  {vendor} → skipped（模型未返回该厂商结果）")
                continue
            adds = r.get("adds")
            if not isinstance(adds, list):
                adds = []
            accepted, notes = [], []
            for add in adds[:MAX_ADDS_PER_TARGET]:
                if batch_added >= MAX_ADDS_PER_BATCH:
                    notes.append("超过单批上限，忽略")
                    break
                res = accept_add(add, data, allowed_roots, allowed_urls, batch_text, t.get("domains"))
                if res.get("ok"):
                    insert_item(data, res["item"])
                    item = res["item"]
                    accepted.append(item["id"])
                    added_detail.append({
                        "id": item["id"], "c": item["c"], "n": item["n"], "o": item["o"],
                        "vendor": vendor, "source": str(add.get("source") or "").strip(),
                        "reason": str(add.get("reason") or "").strip(),
                    })
                    batch_added += 1
                else:
                    notes.append(str(res.get("error")))
            note = str(r.get("note") or "").strip()
            t["checked"] = ud.TODAY_S
            if accepted:
                t["outcome"] = "added"
                detail = "新增 " + ", ".join(accepted)
                if notes:
                    detail += "；跳过：" + "；".join(notes[:2])
            else:
                t["outcome"] = "none"
                parts = []
                if note:
                    parts.append(note)
                if notes:
                    parts.append("跳过：" + "；".join(notes[:2]))
                detail = "；".join(parts) or "无可新增条目"
            report_rows.append((vendor, t["c"], t["outcome"], detail[:200]))
            ud.log(f"  {vendor} → {t['outcome']}：{detail[:140]}")
        batches_ok += 1
        time.sleep(GEMINI_MIN_INTERVAL)

    if batches_ok > 0:
        vendors["updated"] = ud.TODAY_S
        save_vendors(vendors)
    if added_detail:
        data["updated"] = ud.TODAY_S
        out_text = ud.dump_data(data)
        json.loads(out_text)
        ud.DATA_FILE.write_bytes(out_text.encode("utf-8"))

    write_summary(len(todo), batches_ok, batches_err, added_detail, report_rows,
                  data_before, data, vendors, model)
    ud.log(f"普查完成：新增 {len(added_detail)} 条，条数 {len(data_before['items'])} → {len(data['items'])}；"
           f"成功批次 {batches_ok}，失败批次 {batches_err}")
    if batches_ok == 0 and batches_err > 0:
        ud.log("所有批次都失败了")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
