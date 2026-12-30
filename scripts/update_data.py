#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""freebie-site 每日数据更新脚本（供 GitHub Actions 调用，仅依赖 Python 标准库）。

流程：
1. 读取仓库根目录的 data.json 与 vendors.json（目标厂商覆盖清单）；
2. 用 Tavily 搜索 API（免费层每月 1,000 credits）按当日轮换计划搜索相关动态：
   新闻发现、即将截止、待复核、新/试用、缺口厂商发现（vendors.json 里尚未覆盖的厂商轮换）、陈旧条目复核；
3. 把搜索结果附进 prompt，调用 Gemini（不带 Google 搜索接地）核查并产出补丁；
4. 把模型返回的补丁（ops: add/update/remove，changes: 时间线）逐条校验后应用到内存中的数据；
5. 只有在确有可核实变动时才写回 data.json，并通过 GITHUB_OUTPUT 输出 commit_message；
   无变动时不动文件，工作流中的提交步骤会跳过。

环境变量：
  GEMINI_API_KEY  必填，仓库 Secrets 中配置
  TAVILY_API_KEY  必填，仓库 Secrets 中配置（https://app.tavily.com 免费注册）
  GEMINI_MODEL    可选，默认 gemini-3.5-flash-lite（可在仓库 Variables 里配置覆盖）
                  注：不使用 Gemini 原生 Google 搜索接地——免费层只有旧 2.x 系列有搜索接地额度，
                  3.x 及以上为 0/0；搜索改由 Tavily 提供，模型只负责阅读资料并输出补丁。
"""

from __future__ import annotations

import copy
import difflib
import datetime as dt
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_FILE = ROOT / "data.json"
EN_DATA_FILE = ROOT / "data.en.json"

BJ_TZ = dt.timezone(dt.timedelta(hours=8))
TODAY = dt.datetime.now(BJ_TZ).date()
TODAY_S = TODAY.isoformat()
SINCE_S = (TODAY - dt.timedelta(days=6)).isoformat()
END_SOON_S = (TODAY + dt.timedelta(days=60)).isoformat()

DEFAULT_MODEL = "gemini-3.5-flash-lite"  # 不依赖原生搜索接地，3.x 免费层（15 RPM / 500 RPD）即可
API_BASE = "https://generativelanguage.googleapis.com/v1beta/models"
HTTP_TIMEOUT = 300
TAVILY_URL = "https://api.tavily.com/search"
TAVILY_TIMEOUT = 40
MAX_SEARCH_QUERIES = 16   # 每天最多搜索条数（basic 1 credit/条，月耗 ≤ 480，仍低于免费层 1,000）
RESULTS_PER_QUERY = 4
SNIPPET_LEN = 500

# 每日 16 条搜索的分配：新闻发现 2 + 即将截止 1 + 待复核 3 + 新/试用 2 + 缺口厂商发现 4 + 陈旧条目复核 4
NEWS_QUERIES = 2
ENDING_QUERIES = 1
CHECK_QUERIES = 3
NEW_TRIAL_QUERIES = 2
DISCOVERY_QUERIES = 4
STALE_QUERIES = 4
VENDOR_RECHECK_DAYS = 60  # 缺口厂商查过一次（未收录到）后，60 天内不再占用发现查询
VENDORS_FILE = ROOT / "vendors.json"

CATS = ("api", "tool", "vps", "host", "domain", "program")
TYPES = ("forever", "new", "trial", "apply")
STATUS = ("ok", "check", "ending")
KINDS = ("down", "ending", "up", "move")
ITEM_KEYS = ("id", "c", "n", "o", "d", "t", "card", "cn", "v", "u", "s", "end")
REQUIRED_KEYS = ("id", "c", "n", "o", "d", "t", "card", "cn", "v", "u", "s")

ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,39}$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
# v 字段历史上存在 "2026-11"、"2026" 这类不完整写法，校验时兼容，但新增条目必须写完整日期
V_RE = re.compile(r"^(\d{4})(?:-(0[1-9]|1[0-2])(?:-(0[1-9]|[12]\d|3[01]))?)?$")

MAX_OPS = 12          # 单日最多采纳的操作数（模型给出更多则整批拒绝）
MAX_REMOVES = 3      # 单日最多删除条目数
MAX_CHANGE_ENTRIES = 4
MAX_LEN = {"n": 40, "o": 50, "d": 200, "x": 80}

PROMPT_TEMPLATE = """你是一个「免费福利清单」网站的每日数据维护员。今天是 {{today}}（北京时间），需要核查最近 7 天（{{since}} 起）与清单条目相关的免费福利变化。

data.json 记录了 AI 与云服务领域的免费福利：免费 API 额度、免费 AI 编程工具、免费云服务器、免费托管、免费域名、扶持计划。部分条目可能已经过时。

本次附带了通过 Tavily 搜索得到的【搜索资料】（近一周的网页摘要，含来源链接）。请**只依据搜索资料**核查，不要凭记忆回答；搜索资料没覆盖到或无法判断的内容不要改动（保持 s:"check"），更不要编造。

【优先核查】
1. s 为 "check" 的条目（待复核）；
2. 带 end 字段、且 end 在 {{today}} 之后 60 天内（即 {{end_soon}} 前）或已经过去的活动；
3. t 为 "new" 或 "trial" 的条目（新用户赠送 / 限时活动最容易过期）；
4. changes 里最近事件的后续进展（活动延期、额度再次调整、服务改名或迁移）；
5. 标注为「缺口厂商」的搜索结果：清单里还没有这些厂商的条目，若资料显示其有官方免费额度 / 免费层 / 免费工具，请用 add 收录（同一厂商同一产品已存在则改用 update）。
6. 近期新出现、值得收录的免费福利（用 add 新增）。

【判定原则】
- 只采纳官方来源（官网、官方定价页、官方文档/公告/博客）能核实的信息；第三方报道只能当线索，须以官方页面为准。
- 事实不确定时不要改；数字、日期必须有依据。
- 只记录实质变化：额度增减、免费层下线或新增、截止日期变更、计费规则调整、产品改名或迁移。措辞润色、无依据的传闻一律不改。
- 如果最近 7 天没有可核实的实质变化：ops 和 changes 都返回空数组，并在 summary 里说明核查了哪些条目。
- 回答会被程序直接解析并写入公开网站，禁止编造；每条操作都要给出 reason 和官方 source，source 必须来自【搜索资料】里的链接或对应条目的官网 u 链接；搜索资料无法支撑的操作不要输出。
- 新增条目（add）：只依据本次【搜索资料】；资料没写明免费额度/价格/次数，或无法确认是否仍有效的，不要为凑数新增。add 的 id 不得与【已收录条目】里任何 id 重复；同一厂商同一产品已有条目时只能 update，不得重复 add。

【字段规范（沿用现有格式）】
- id：唯一标识，小写字母/数字/连字符，如 gemini-api
- c：分类，取值 api / tool / vps / host / domain / program
  （api=免费 Token / 大模型 API，tool=AI 编程工具，vps=云服务器，host=网站托管，domain=免费域名，program=扶持计划）
- n：名称，建议 ≤ 30 字（品牌 + 产品名）
- o：一句话核心额度/价格，建议 ≤ 40 字
- d：补充说明：限制、坑、注意事项，1–3 句，建议 ≤ 120 字
- t：forever=永久免费，new=新用户赠送，trial=限时活动，apply=申请制
- card：true=需绑卡，false=无需信用卡，null=不确定
- cn：true=国内可直连，false=不可
- v：最近核实日期，YYYY-MM-DD
- u：官方入口，https:// 开头
- s：ok=已核实，check=待复核，ending=活动即将截止
- end（可选）：截止日期 YYYY-MM-DD，仅限时活动/试用使用；活动结束但免费层仍存在时不要 remove，更新说明与日期即可；确认免费福利本身已取消/下线时才 remove

【输出格式】只输出一个 JSON 对象，不要 markdown 代码块，不要任何额外文字：
{{"ops":[...],"changes":[...],"summary":"..."}}
- ops 元素：
  新增：{{"op":"add","id":"...","item":{{完整字段 id,c,n,o,d,t,card,cn,v,u,s，可选 end}},"reason":"中文依据","source":"https://..."}}
  修改：{{"op":"update","id":"...","item":{{只写要改的字段，不含 id}},"reason":"中文依据","source":"https://..."}}
  删除：{{"op":"remove","id":"...","reason":"中文依据","source":"https://..."}}
- changes 元素：{{"d":"YYYY-MM-DD","x":"中文一句话说明（≤ 50 字）","k":"down|ending|up|move"}}
  down=缩水/下线/加价，ending=即将截止，up=新增/加量/免费，move=迁移/改名/调整
- ops 最多 12 条；changes 最多 4 条，只记录重大变化，没有就给 []
- 【当前 data.json】的 changes 时间线里已经记录过的事件，不要换个说法重复添加；同一事件只有出现新的实质进展时才可再记一条，且必须写明新进展。
- update 时如果已核实到最新信息，把 v 设为 "{{today}}"；add 新增条目的 v 必须写成 "{{today}}"

【当前 data.json】
{{data}}

【已收录条目（id｜分类｜名称｜核心额度）】
{{covered}}

【搜索资料】
{{search}}
"""


def log(msg):
    print(msg, flush=True)


def parse_date(s):
    try:
        return dt.date.fromisoformat(s)
    except Exception:
        return None


def valid_v(s):
    """v / 核实日期：允许 YYYY-MM-DD、YYYY-MM、YYYY，但不能晚于今天。"""
    if not isinstance(s, str):
        return False
    m = V_RE.match(s)
    if not m:
        return False
    year = int(m.group(1))
    if year < 2020 or year > TODAY.year:
        return False
    if m.group(2) and m.group(3) and not parse_date(s):
        return False
    return s <= TODAY_S


# ---------------------------------------------------------------- 校验

def validate_item(item):
    """校验一条 item，返回 (errors, normalized)。"""
    if not isinstance(item, dict):
        return ["item 不是 JSON 对象"], None
    errs = []
    extra = sorted(set(item) - set(ITEM_KEYS))
    if extra:
        errs.append(f"含未知字段 {extra}")
    missing = [k for k in REQUIRED_KEYS if k not in item]
    if missing:
        errs.append(f"缺少字段 {missing}")
    if errs:
        return errs, None

    out = {}

    iid = item["id"]
    if not isinstance(iid, str) or not ID_RE.match(iid):
        errs.append(f"id 非法: {iid!r}")
    out["id"] = iid

    if item["c"] not in CATS:
        errs.append(f"c 非法: {item['c']!r}")
    out["c"] = item["c"]

    for k in ("n", "o", "d"):
        v = item[k]
        if not isinstance(v, str) or not v.strip():
            errs.append(f"{k} 需为非空字符串")
            continue
        v = v.strip()
        if "\n" in v or "\r" in v:
            errs.append(f"{k} 不能包含换行")
        if len(v) > MAX_LEN[k]:
            errs.append(f"{k} 超过 {MAX_LEN[k]} 字（当前 {len(v)} 字）")
        out[k] = v

    if item["t"] not in TYPES:
        errs.append(f"t 非法: {item['t']!r}")
    out["t"] = item["t"]

    card = item["card"]
    if not (card is None or isinstance(card, bool)):
        errs.append("card 只能是 true / false / null")
    out["card"] = card

    if not isinstance(item["cn"], bool):
        errs.append("cn 需为布尔值")
    out["cn"] = bool(item["cn"])

    v = item["v"]
    if not valid_v(v):
        errs.append(f"v 需为 YYYY-MM-DD（兼容 YYYY-MM / YYYY）且不晚于今天的日期: {v!r}")
    out["v"] = v

    u = item["u"]
    if not (isinstance(u, str) and u.startswith("https://") and not re.search(r"\s", u) and len(u) <= 200):
        errs.append(f"u 需为 https:// 开头的单行链接: {u!r}")
    out["u"] = u

    if item["s"] not in STATUS:
        errs.append(f"s 非法: {item['s']!r}")
    out["s"] = item["s"]

    if item.get("end") is not None:
        e = item["end"]
        if not (isinstance(e, str) and DATE_RE.match(e) and parse_date(e)):
            errs.append(f"end 需为 YYYY-MM-DD 有效日期: {e!r}")
        else:
            out["end"] = e

    return errs, out


def validate_change(ch):
    if not isinstance(ch, dict):
        return ["change 不是 JSON 对象"], None
    errs = []
    extra = sorted(set(ch) - {"d", "x", "k"})
    if extra:
        errs.append(f"含未知字段 {extra}")
    d, x, k = ch.get("d"), ch.get("x"), ch.get("k")
    if not (isinstance(d, str) and DATE_RE.match(d) and parse_date(d)):
        errs.append(f"d 需为 YYYY-MM-DD 有效日期: {d!r}")
    if k not in KINDS:
        errs.append(f"k 非法: {k!r}")
    if not isinstance(x, str) or not x.strip():
        errs.append("x 需为非空字符串")
    else:
        x = x.strip()
        if "\n" in x or "\r" in x:
            errs.append("x 不能包含换行")
        if len(x) > MAX_LEN["x"]:
            errs.append(f"x 超过 {MAX_LEN['x']} 字（当前 {len(x)} 字）")
    if errs:
        return errs, None
    return [], {"d": d, "x": x, "k": k}


# ---------------------------------------------------------------- 序列化（保持原文件排版）

def _item_line(it):
    ordered = {k: it[k] for k in ITEM_KEYS if k in it}
    return json.dumps(ordered, ensure_ascii=False, separators=(",", ":"))


def _change_line(ch):
    ordered = {k: ch[k] for k in ("d", "x", "k")}
    return json.dumps(ordered, ensure_ascii=False, separators=(",", ":"))


def dump_data(data):
    """按 data.json 既有排版输出：顶层不缩进，每个 item / change 占一行，
    item 按分类分组、组间空一行，末尾带换行，LF 换行符。"""
    order = list(CATS)
    for it in data["items"]:
        if it.get("c") not in order:
            order.append(it.get("c"))

    blocks = []
    for c in order:
        block = [it for it in data["items"] if it.get("c") == c]
        if block:
            blocks.append(block)

    lines = ["{", f'"updated":{json.dumps(data["updated"])},', '"items":[']
    for bi, block in enumerate(blocks):
        if bi > 0:
            lines.append("")
        for li, it in enumerate(block):
            last = bi == len(blocks) - 1 and li == len(block) - 1
            lines.append(_item_line(it) + ("" if last else ","))
    lines.append("],")
    lines.append('"changes":[')
    for i, ch in enumerate(data["changes"]):
        last = i == len(data["changes"]) - 1
        lines.append(_change_line(ch) + ("" if last else ","))
    lines.append("]")
    lines.append("}")
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------- 应用补丁

def apply_patch(data, patch):
    """把模型返回的补丁应用到 data 的副本。返回 (new_data, changed, report)。"""
    if not isinstance(patch, dict):
        raise ValueError("模型输出不是 JSON 对象")
    ops = patch.get("ops")
    chs = patch.get("changes")
    if ops is None:
        ops = []
    if chs is None:
        chs = []
    if not isinstance(ops, list) or not isinstance(chs, list):
        raise ValueError("ops / changes 需为 JSON 数组")
    if len(ops) > MAX_OPS:
        raise ValueError(f"模型一次给出 {len(ops)} 条 ops，超过上限 {MAX_OPS}，为安全起见本次不应用")

    report = {
        "summary": str(patch.get("summary") or "").strip(),
        "applied": [],
        "dropped": [],
        "added_changes": [],
        "skipped_changes": [],
    }
    new = copy.deepcopy(data)
    by_id = {it["id"]: i for i, it in enumerate(new["items"])}
    removes = 0

    for idx, op in enumerate(ops):
        tag = f"ops[{idx}]"
        if not isinstance(op, dict):
            report["dropped"].append(f"{tag}: 不是 JSON 对象")
            continue
        kind, oid = op.get("op"), op.get("id")
        item = op.get("item")
        reason = str(op.get("reason") or "").strip()
        source = str(op.get("source") or "").strip()
        if kind not in ("add", "update", "remove"):
            report["dropped"].append(f"{tag}: op 非法 {kind!r}")
            continue
        if not isinstance(oid, str) or not ID_RE.match(oid):
            report["dropped"].append(f"{tag}: id 非法 {oid!r}")
            continue
        if not reason:
            report["dropped"].append(f"{tag} {oid}: 缺少 reason")
            continue
        if source and not source.startswith("https://"):
            report["dropped"].append(f"{tag} {oid}: source 不是 https 链接")
            continue

        if kind == "add":
            if oid in by_id:
                report["dropped"].append(f"{tag} add {oid}: id 已存在，应改用 update")
                continue
            if not isinstance(item, dict):
                report["dropped"].append(f"{tag} add {oid}: 缺少 item")
                continue
            item = dict(item)
            item["id"] = oid
            errs, clean = validate_item(item)
            if errs:
                report["dropped"].append(f"{tag} add {oid}: " + "; ".join(errs))
                continue
            if not DATE_RE.match(clean["v"]):
                report["dropped"].append(f"{tag} add {oid}: 新增条目的 v 需为完整日期 YYYY-MM-DD")
                continue
            pos = len(new["items"])
            for i in range(len(new["items"]) - 1, -1, -1):
                if new["items"][i].get("c") == clean["c"]:
                    pos = i + 1
                    break
            new["items"].insert(pos, clean)
            by_id = {it["id"]: i for i, it in enumerate(new["items"])}
            report["applied"].append({"op": "add", "id": oid, "reason": reason, "source": source})

        elif kind == "update":
            if oid not in by_id:
                report["dropped"].append(f"{tag} update {oid}: 条目不存在")
                continue
            if not isinstance(item, dict) or not item:
                report["dropped"].append(f"{tag} update {oid}: 缺少 item")
                continue
            fields = {k: v for k, v in item.items() if k != "id"}
            unknown = sorted(set(fields) - set(ITEM_KEYS))
            if unknown:
                report["dropped"].append(f"{tag} update {oid}: 含未知字段 {unknown}")
                continue
            cur = new["items"][by_id[oid]]
            merged = dict(cur)
            merged.update(fields)
            errs, clean = validate_item(merged)
            if errs:
                report["dropped"].append(f"{tag} update {oid}: " + "; ".join(errs))
                continue
            if clean == cur:
                report["dropped"].append(f"{tag} update {oid}: 内容无变化，忽略")
                continue
            new["items"][by_id[oid]] = clean
            report["applied"].append({"op": "update", "id": oid, "reason": reason, "source": source})

        else:  # remove
            if oid not in by_id:
                report["dropped"].append(f"{tag} remove {oid}: 条目不存在")
                continue
            removes += 1
            if removes > MAX_REMOVES:
                report["dropped"].append(f"{tag} remove {oid}: 单日删除超过 {MAX_REMOVES} 条，忽略")
                continue
            del new["items"][by_id[oid]]
            by_id = {it["id"]: i for i, it in enumerate(new["items"])}
            report["applied"].append({"op": "remove", "id": oid, "reason": reason, "source": source})

    def _norm_change_x(x):
        return re.sub(r"[\s，。、；：,.!?！？\-_/()（）]+", "", x.lower())

    def _is_duplicate_change(clean, existing):
        for c in existing:
            if c["d"] == clean["d"] and c["k"] == clean["k"]:
                ratio = difflib.SequenceMatcher(
                    None, _norm_change_x(clean["x"]), _norm_change_x(c["x"])
                ).ratio()
                if ratio >= 0.75:
                    return True
        return False
    added = []
    for idx, ch in enumerate(chs):
        errs, clean = validate_change(ch)
        if errs:
            report["dropped"].append(f"changes[{idx}]: " + "; ".join(errs))
            continue
        if _is_duplicate_change(clean, new["changes"] + added):
            report["skipped_changes"].append(clean)
            continue
        if len(added) >= MAX_CHANGE_ENTRIES:
            report["dropped"].append(f"changes[{idx}]: 超过每日最多 {MAX_CHANGE_ENTRIES} 条，忽略")
            continue
        added.append(clean)
    if added:
        new["changes"] = added + new["changes"]
        new["changes"].sort(key=lambda c: c["d"], reverse=True)
        report["added_changes"] = added

    changed = bool(report["applied"] or report["added_changes"])
    if changed:
        new["updated"] = TODAY_S
    return new, changed, report



# ---------------------------------------------------------------- 英文数据同步
TEXT_KEYS = ("n", "o", "d")
EN_MAX_LEN = {"n": 70, "o": 110, "d": 360, "x": 220}

def sync_en_data(zh_before, zh_after, en_data, translate):
    """把中文数据的当日变动同步到英文数据。

    非文本字段（分类/类型/绑卡/直连/核实日期/链接/状态/截止日）直接复制；
    新增或文本变化的条目、新增时间线只翻译变化部分（translate 接收
    {key: 中文} 返回 {key: 英文}）。翻译缺失或超长时抛错，调用方应中止
    写入，避免中英文悄悄脱节。
    """
    en = copy.deepcopy(en_data)
    before = {it["id"]: it for it in zh_before["items"]}
    after = {it["id"]: it for it in zh_after["items"]}
    en_by_id = {it["id"]: it for it in en["items"]}

    # 删除：中文已删的，英文同步删
    en["items"] = [it for it in en["items"] if it["id"] in after]
    en_by_id = {it["id"]: it for it in en["items"]}

    to_translate = {}
    for iid, zh in after.items():
        old_zh = before.get(iid)
        cur_en = en_by_id.get(iid)
        if cur_en is None or old_zh is None:
            to_translate[iid] = {k: zh[k] for k in TEXT_KEYS}
            base = {k: zh[k] for k in ITEM_KEYS if k in zh and k not in TEXT_KEYS}
            if cur_en is None:
                en["items"].append(base)
                en_by_id[iid] = base
            else:
                cur_en.clear(); cur_en.update(base)
            continue
        for k in ITEM_KEYS:
            if k in TEXT_KEYS or k == "id":
                continue
            if k in zh:
                cur_en[k] = zh[k]
            else:
                cur_en.pop(k, None)
        changed_text = {k: zh[k] for k in TEXT_KEYS if zh[k] != old_zh.get(k)}
        if changed_text:
            to_translate[iid] = changed_text

    # 保持与中文相同的条目顺序
    order = {it["id"]: i for i, it in enumerate(zh_after["items"])}
    en["items"].sort(key=lambda it: order[it["id"]])

    # 新增时间线（中文里新出现、且英文尚无对应日期+类型的新条目）
    before_x = {(c["d"], c["k"], c["x"]) for c in zh_before["changes"]}
    new_changes = [c for c in zh_after["changes"] if (c["d"], c["k"], c["x"]) not in before_x]
    if new_changes:
        to_translate["__changes__"] = {str(i): c["x"] for i, c in enumerate(new_changes)}

    if to_translate:
        # 翻译校验失败时只重译不合格字段（最多再试 2 轮），
        # 避免一条译文超长就让整次每日更新失败（2026-12-28 事故）。
        pending = {iid: dict(fields) for iid, fields in to_translate.items()}
        for _attempt in range(3):
            if not pending:
                break
            translated = translate(pending)
            if not isinstance(translated, dict):
                raise ValueError("英文翻译结果不是 JSON 对象")
            still_bad = {}
            for iid, fields in pending.items():
                got = translated.get(iid)
                if not isinstance(got, dict):
                    still_bad[iid] = fields
                    continue
                for k in fields:
                    v = " ".join(str(got.get(k) or "").split())
                    limit = EN_MAX_LEN["x" if iid == "__changes__" else k]
                    if not v or len(v) > limit:
                        still_bad.setdefault(iid, {})[k] = fields[k]
                        continue
                    if iid == "__changes__":
                        new_changes[int(k)] = {**new_changes[int(k)], "x": v}
                    else:
                        en_by_id[iid][k] = v
            pending = still_bad
        if pending:
            bad = ", ".join(f"{iid}.{k}" for iid, f in pending.items() for k in f)
            raise ValueError(f"英文翻译重试后仍不合格：{bad}")
        if new_changes:
            en["changes"] = new_changes + en["changes"]
            en["changes"].sort(key=lambda c: c["d"], reverse=True)

    en["updated"] = zh_after["updated"]
    # 最终校验：id 集合与中文一致、文本字段齐全
    if {it["id"] for it in en["items"]} != set(after):
        raise ValueError("英文条目 id 集合与中文不一致")
    for it in en["items"]:
        for k in TEXT_KEYS:
            if not str(it.get(k) or "").strip():
                raise ValueError(f"英文条目 {it['id']} 缺少 {k}")
    return en


def translate_to_english(payload):
    """用同一个 Gemini 模型只翻译变化字段，返回与 payload 同结构的 dict。"""
    prompt = (
        "Translate the Chinese values in this JSON to concise natural English for a "
        "website listing free AI/cloud benefits. Keep brand/product names, numbers, "
        "dates, URLs and units unchanged. Keep the exact same JSON structure and keys. "
        "Limits: n<=70 chars, o<=110, d<=360, timeline x<=200. "
        "Keep every value on a single line, no line breaks. "
        "Output only the JSON object, no markdown, no explanation.\n\n"
        + json.dumps(payload, ensure_ascii=False)
    )
    resp, _model = call_gemini(prompt)
    text, _finish = extract_result(resp)
    return parse_json_object(text)


# ---------------------------------------------------------------- 搜索（Tavily）

def _rotate(lst, k):
    if not lst:
        return []
    k %= len(lst)
    return lst[k:] + lst[:k]


def _pick_rotated(lst, k, day):
    """从有序列表中按天取不重叠的一组：同一天结果稳定，逐日滑动 k 个，约 len/k 天覆盖全部。"""
    if not lst or k <= 0:
        return []
    if k >= len(lst):
        return list(lst)
    start = (day * k) % len(lst)
    out = lst[start:start + k]
    if len(out) < k:
        out += lst[: k - len(out)]
    return out


def load_vendors():
    """读取 vendors.json（目标厂商清单）。文件缺失或损坏时不阻塞主流程，仅返回空清单。"""
    if not VENDORS_FILE.exists():
        return {"targets": []}
    try:
        v = json.loads(VENDORS_FILE.read_text(encoding="utf-8"))
        if not isinstance(v, dict) or not isinstance(v.get("targets"), list):
            raise ValueError("缺少 targets 数组")
        return v
    except Exception as e:
        log(f"警告：vendors.json 读取失败（{e}），本次跳过缺口厂商发现")
        return {"targets": []}


def target_covered(target, items):
    """目标厂商是否已被同分类的某个条目覆盖（显式 id 或名称关键字）。"""
    c = target.get("c")
    ids = set(target.get("ids") or [])
    names = [str(x).lower() for x in (target.get("names") or []) if str(x).strip()]
    for it in items:
        if it.get("c") != c:
            continue
        if it.get("id") in ids:
            return True
        n = str(it.get("n") or "").lower()
        if any(nm in n for nm in names):
            return True
    return False


def vendor_coverage(data, vendors):
    """统计目标厂商覆盖情况：总数、已覆盖数、缺口列表、按分类明细。"""
    targets = vendors.get("targets") or []
    missing, by_cat = [], {}
    for t in targets:
        c = str(t.get("c") or "?")
        stat = by_cat.setdefault(c, {"total": 0, "covered": 0})
        stat["total"] += 1
        if target_covered(t, data["items"]):
            stat["covered"] += 1
        else:
            missing.append(t)
    return {"total": len(targets), "covered": len(targets) - len(missing),
            "missing": missing, "by_cat": by_cat}


def vendor_due(target, today):
    """缺口厂商是否已过冷却期（从未查过，或上次普查已超过 VENDOR_RECHECK_DAYS 天）。"""
    checked = str(target.get("checked") or "")
    if not checked:
        return True
    try:
        return (today - dt.date.fromisoformat(checked)).days >= VENDOR_RECHECK_DAYS
    except ValueError:
        return True


def build_search_plan(data, vendors=None):
    """根据 data.json 与 vendors.json 生成当天的搜索计划（同一天结果稳定，逐日轮换）。"""
    items = data["items"]
    day = TODAY.toordinal()
    vendors = vendors if vendors is not None else load_vendors()
    plan = [
        {"label": "news", "q": "AI API free tier limits change new free credits developer news",
         "opts": {"topic": "news", "time_range": "week", "max_results": 6}},
        {"label": "news-cn", "q": "大模型 API 免费额度 免费层 调整 公告",
         "opts": {"time_range": "week", "max_results": 6}},
    ]
    used = set()

    def add(label, it, suffix):
        if len(plan) >= MAX_SEARCH_QUERIES or it["id"] in used:
            return
        used.add(it["id"])
        plan.append({"label": f"{label}:{it['id']}", "q": f"{it['n']} {suffix}".strip(),
                     "opts": {"max_results": RESULTS_PER_QUERY}, "item": it["id"]})

    ending = [it for it in items if it.get("s") == "ending" or (it.get("end") and it["end"] <= END_SOON_S)]
    ending.sort(key=lambda x: (x.get("end") or "9999-99-99", x["id"]))
    for it in _pick_rotated(ending, ENDING_QUERIES, day):
        add("ending", it, "活动 截止 2026" if it.get("cn") else "promo deadline 2026")

    checks = sorted([it for it in items if it.get("s") == "check"], key=lambda x: (x.get("v", ""), x["id"]))
    for it in _pick_rotated(checks, CHECK_QUERIES, day):
        add("check", it, "免费额度 2026" if it.get("cn") else "free tier limits 2026")

    nt = sorted([it for it in items if it.get("t") in ("new", "trial") and it["id"] not in used],
                key=lambda x: (x.get("v", ""), x["id"]))
    for it in _pick_rotated(nt, NEW_TRIAL_QUERIES, day):
        add("new", it, "免费额度 2026" if it.get("cn") else "free tier 2026")

    # 缺口厂商发现：vendors.json 中尚未覆盖、且不在冷却期的目标，按 (上次普查, 分类, 名称) 轮换
    cov = vendor_coverage(data, vendors)
    cands = [t for t in cov["missing"] if t.get("queries") and vendor_due(t, TODAY)]
    cands.sort(key=lambda t: (str(t.get("checked") or ""), str(t.get("c") or ""), str(t.get("vendor") or "")))
    for t in _pick_rotated(cands, DISCOVERY_QUERIES, day):
        qs = t["queries"]
        plan.append({"label": f"discover:{t['vendor']}", "q": str(qs[day % len(qs)]),
                     "vendor": str(t["vendor"]), "opts": {"max_results": RESULTS_PER_QUERY}})

    # 陈旧条目复核：按 v 从旧到新轮换，优先复核最久没核实过的条目
    rest = sorted([it for it in items if it["id"] not in used], key=lambda x: (x.get("v", ""), x["id"]))
    for it in _pick_rotated(rest, STALE_QUERIES, day):
        add("stale", it, "免费额度 2026" if it.get("cn") else "free tier limits 2026")

    # 某个类别候选不足时（例如 check 为空、缺口厂商都查过了），用剩余条目补足预算
    rest2 = sorted([it for it in items if it["id"] not in used], key=lambda x: (x.get("v", ""), x["id"]))
    for it in _pick_rotated(rest2, max(0, MAX_SEARCH_QUERIES - len(plan)), day):
        add("stale", it, "免费额度 2026" if it.get("cn") else "free tier limits 2026")
    return plan[:MAX_SEARCH_QUERIES]


def call_tavily(query, opts=None):
    key = (os.environ.get("TAVILY_API_KEY") or "").strip()
    if not key:
        raise RuntimeError(
            "未配置 TAVILY_API_KEY：请在仓库 Settings → Secrets and variables → Actions 中添加 secret TAVILY_API_KEY"
            "（到 https://app.tavily.com 免费注册即可获得，每月 1,000 credits）"
        )
    payload = {"query": query, "search_depth": "basic", "max_results": RESULTS_PER_QUERY,
               "include_answer": False, "include_raw_content": False, "include_images": False}
    if opts:
        payload.update({k: v for k, v in opts.items() if k != "item"})
    last_err = None
    for attempt in range(1, 3):
        req = urllib.request.Request(
            TAVILY_URL,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {key}",
                "User-Agent": "freebie-site-updater/1.0",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=TAVILY_TIMEOUT) as resp:
                obj = json.loads(resp.read().decode("utf-8"))
                return obj.get("results") or []
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", "replace")[:500]
            last_err = f"HTTP {e.code}: {raw}"
            if e.code == 401:
                raise RuntimeError(f"Tavily 认证失败（401），请检查 TAVILY_API_KEY 是否正确：{raw[:200]}")
            if e.code in (429, 432, 433):
                raise RuntimeError(f"Tavily 额度或频率受限（HTTP {e.code}）：{raw[:300]}")
            if e.code >= 500 and attempt < 2:
                time.sleep(5)
                continue
            raise RuntimeError(f"调用 Tavily 失败：{last_err}")
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            last_err = f"网络错误: {e}"
            if attempt < 2:
                time.sleep(5)
                continue
            raise RuntimeError(f"调用 Tavily 失败：{last_err}")
    raise RuntimeError(f"调用 Tavily 失败：{last_err}")


def run_searches(plan):
    """执行当日搜索计划。返回 (materials_text, sources, stats)；全部失败时抛错。"""
    if not (os.environ.get("TAVILY_API_KEY") or "").strip():
        raise RuntimeError(
            "未配置 TAVILY_API_KEY：请在仓库 Settings → Secrets and variables → Actions 中添加 secret TAVILY_API_KEY"
            "（到 https://app.tavily.com 免费注册即可获得，每月 1,000 credits）"
        )
    blocks, sources, errors = [], [], []
    seen_urls = set()
    ok = 0
    for i, q in enumerate(plan, 1):
        try:
            results = call_tavily(q["q"], q.get("opts"))
        except Exception as e:
            errors.append(f"{q['label']}: {e}")
            log(f"  [搜索失败] {q['q']} — {e}")
            continue
        ok += 1
        if q.get("vendor"):
            note = f"（缺口厂商：{q['vendor']}，如资料显示其有官方免费额度/免费工具，请新增条目）"
        elif q.get("item"):
            note = f"（针对条目 {q['item']}）"
        else:
            note = ""
        lines = [f"### 搜索 {i}：{q['q']}{note}"]
        if not results:
            lines.append("（无结果）")
        for r in results[:RESULTS_PER_QUERY]:
            url = str(r.get("url") or "").strip()
            title = str(r.get("title") or "").strip()
            content = re.sub(r"\s+", " ", str(r.get("content") or "")).strip()[:SNIPPET_LEN]
            date = str(r.get("published_date") or "").strip()
            if not url:
                continue
            lines.append(f"- {title or url}" + (f"（{date[:10]}）" if date else "") + f" | {url}")
            if content:
                lines.append(f"  {content}")
            if url not in seen_urls:
                seen_urls.add(url)
                sources.append({"title": title or url, "uri": url})
        blocks.append("\n".join(lines))
        log(f"  [搜索 {i}/{len(plan)}] {q['q']} → {len(results)} 条")
    if ok == 0:
        raise RuntimeError("Tavily 搜索全部失败：" + "；".join(errors[:3]))
    if errors:
        log(f"有 {len(errors)} 条搜索失败，继续使用其余搜索结果")
    return "\n\n".join(blocks), sources, {"queries": len(plan), "ok": ok, "failed": len(errors)}


# ---------------------------------------------------------------- Gemini 调用

def summarize_api_error(raw):
    """从 Gemini 的错误 JSON 里提取配额、重试信息，返回 dict（解析失败返回 None）。"""
    try:
        err = (json.loads(raw) or {}).get("error") or {}
    except Exception:
        return None
    info = {"message": (err.get("message") or "").strip(), "status": err.get("status") or "",
            "quota_ids": [], "retry_delay": None, "notes": []}
    if err.get("description"):
        info["notes"].append(str(err["description"]))
    for d in err.get("details") or []:
        if not isinstance(d, dict):
            continue
        t = str(d.get("@type") or "")
        if t.endswith("QuotaFailure"):
            for v in d.get("violations") or []:
                if not isinstance(v, dict):
                    continue
                qid = str(v.get("quotaId") or "")
                metric = str(v.get("quotaMetric") or "")
                if qid:
                    info["quota_ids"].append(qid)
                line = " / ".join(x for x in (metric, qid) if x)
                if v.get("description"):
                    line += f"（{v['description']}）"
                if line:
                    info["notes"].append(line)
        elif t.endswith("RetryInfo"):
            mm = re.match(r"(\d+(?:\.\d+)?)s", str(d.get("retryDelay") or ""))
            if mm:
                info["retry_delay"] = float(mm.group(1))
        elif t.endswith("ErrorInfo"):
            for k, v in (d.get("metadata") or {}).items():
                if k in ("quota_limit", "quota_limit_value", "quota_metric", "service", "reason", "description"):
                    info["notes"].append(f"{k}={v}")
    return info


def call_gemini(prompt):
    key = (os.environ.get("GEMINI_API_KEY") or "").strip()
    if not key:
        raise RuntimeError("未配置 GEMINI_API_KEY：请在仓库 Settings → Secrets and variables → Actions 中添加 secret GEMINI_API_KEY")
    model = (os.environ.get("GEMINI_MODEL") or "").strip() or DEFAULT_MODEL
    url = f"{API_BASE}/{model}:generateContent"
    payload = {
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        # 要求模型直接输出 JSON，避免夹带说明文字 / markdown 代码块导致解析失败
        "generationConfig": {"temperature": 0.2, "maxOutputTokens": 16384, "responseMimeType": "application/json"},
    }

    last_err = None
    for attempt in range(1, 6):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(url, data=body, method="POST", headers={
            "Content-Type": "application/json",
            "x-goog-api-key": key,
            "User-Agent": "freebie-site-updater/1.0",
        })
        try:
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
                return json.loads(resp.read().decode("utf-8")), model
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", "replace")
            detail = raw[:800]
            info = summarize_api_error(raw)
            last_err = f"HTTP {e.code}: {raw[:2000]}"
            if info:
                msg = "；".join(x for x in [info["status"], *info["notes"]] if x)
                log(f"Gemini 错误详情（{e.code}）：{msg or info['message']}")
            # 模型已下线时，Google 会在报错里给出替代模型名（use models/xxx），按提示自动换一次
            if e.code == 404:
                m = re.search(r"use\s+(?:the\s+)?models/([A-Za-z0-9._-]+)", detail)
                if m and m.group(1) != model and attempt < 5:
                    new_model = m.group(1)
                    log(f"模型 {model} 不可用，按 Google 提示改用 {new_model} 重试（建议把默认模型改为它）")
                    model = new_model
                    url = f"{API_BASE}/{model}:generateContent"
                    continue
                raise RuntimeError(
                    f"调用 Gemini 失败：模型 {model} 在当前项目不可用（HTTP 404）。"
                    "可在仓库 Settings → Variables 里把 GEMINI_MODEL 设为其他免费层可用模型。"
                    f" 原始响应：{detail[:500]}"
                )
            if e.code == 402:
                raise RuntimeError(
                    "调用 Gemini 失败：项目预付费余额为 0（HTTP 402）。说明该项目已绑定结算账号、不在免费层级；"
                    "请在 AI Studio 结算页购买点数，或在 Google Cloud 控制台对该项目停用结算回到免费层级。"
                    f" 原始响应：{detail[:500]}"
                )
            if e.code == 429:
                qids = (info or {}).get("quota_ids") or []
                if any("perday" in q.lower() or "per_day" in q.lower() for q in qids):
                    raise RuntimeError(
                        "调用 Gemini 失败：今日配额已用尽（每日配额在太平洋时间午夜重置，即北京时间约 16:00）。"
                        + (" 涉及配额：" + ", ".join(qids) if qids else "")
                        + f" 原始响应：{detail[:500]}"
                    )
            if e.code in (429, 500, 502, 503, 504) and attempt < 5:
                wait = min(15 * attempt, 60)
                rd = (info or {}).get("retry_delay")
                if e.code == 429 and rd:
                    wait = int(min(max(rd, 5), 90))
                log(f"Gemini 返回 {e.code}，{wait}s 后重试（第 {attempt} 次，最多尝试 5 次）")
                time.sleep(wait)
                continue
            break
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            last_err = f"网络错误: {e}"
            if attempt < 5:
                time.sleep(min(15 * attempt, 60))
                continue
            break
    hint = ""
    if last_err and last_err.startswith("HTTP 429"):
        hint = ("\n提示：常见原因是该模型今日调用配额已用尽（太平洋时间午夜重置，即北京时间约 16:00），"
                "或每分钟请求过快；可在仓库 Variables 用 GEMINI_MODEL 换一个免费层可用模型。")
    raise RuntimeError(f"调用 Gemini 失败：{last_err}{hint}")


def extract_result(resp):
    cands = resp.get("candidates") or []
    if not cands:
        fb = (resp.get("promptFeedback") or {}).get("blockReason")
        raise RuntimeError(f"Gemini 未返回候选结果（blockReason={fb}）")
    cand = cands[0]
    finish = cand.get("finishReason")
    parts = (cand.get("content") or {}).get("parts") or []
    text = "".join(p.get("text", "") for p in parts if isinstance(p, dict) and not p.get("thought"))
    if finish == "MAX_TOKENS":
        raise RuntimeError("Gemini 输出被 MAX_TOKENS 截断，未得到完整 JSON")
    if not text.strip():
        raise RuntimeError(f"Gemini 返回空文本（finishReason={finish}）")
    return text, finish


def parse_json_object(text):
    t = text.strip()
    candidates = []
    fence = re.search(r"```(?:json)?\s*(.*?)```", t, re.S)
    if fence:
        candidates.append(fence.group(1).strip())
    candidates.append(t)
    for cand in candidates:
        try:
            obj = json.loads(cand)
            if isinstance(obj, dict):
                return obj
        except Exception:
            pass
    start = t.find("{")
    end = t.rfind("}")
    while start != -1 and end > start:
        try:
            obj = json.loads(t[start:end + 1])
            if isinstance(obj, dict):
                return obj
        except Exception:
            pass
        end = t.rfind("}", 0, end)
    raise ValueError("无法从模型输出中解析出 JSON 对象")


# ---------------------------------------------------------------- 输出

def _md_cell(s):
    return str(s).replace("|", "\\|").replace("\n", " ").strip()


def write_step_summary(text):
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    with open(path, "a", encoding="utf-8") as f:
        f.write(text if text.endswith("\n") else text + "\n")


def build_markdown(model, data_before, new_data, changed, report, sources, coverage=None):
    lines = [f"## freebie-site 每日更新 {TODAY_S}（模型 `{model}`）", ""]
    if not changed:
        lines.append("**今日无可核实的变动，未修改 data.json。**")
    else:
        lines.append(f"**已更新 data.json**：条目 {len(data_before['items'])} → {len(new_data['items'])} 条，"
                     f"时间线新增 {len(report['added_changes'])} 条。")
    summary = report.get("summary") or "（模型未给出总结）"
    lines += ["", f"模型总结：{summary}", ""]

    if report["applied"]:
        lines += ["### 已应用的操作", "", "| 操作 | id | 依据 | 来源 |", "| --- | --- | --- | --- |"]
        for a in report["applied"]:
            lines.append(f"| {a['op']} | `{a['id']}` | {_md_cell(a['reason'])} | {_md_cell(a['source'] or '-')} |")
        lines.append("")

    if report["added_changes"]:
        lines += ["### 时间线新增", ""]
        for c in report["added_changes"]:
            lines.append(f"- `{c['d']}` [{c['k']}] {c['x']}")
        lines.append("")

    if report["dropped"]:
        lines += ["### 被跳过的内容（未写入）", ""]
        for d in report["dropped"]:
            lines.append(f"- {d}")
        lines.append("")

    if coverage:
        before, after = coverage
        cat_names = {"api": "API", "tool": "工具", "vps": "云服务器", "host": "托管",
                     "domain": "域名", "program": "扶持计划"}
        lines += ["### 覆盖统计", ""]
        parts = []
        for c in CATS:
            cnt = sum(1 for it in new_data["items"] if it.get("c") == c)
            st = after["by_cat"].get(c) or {"total": 0, "covered": 0}
            parts.append(f"{cat_names.get(c, c)} {cnt} 条（目标 {st['covered']}/{st['total']}）")
        lines.append("- 条目分类：" + "；".join(parts))
        gained = max(after["covered"] - before["covered"], 0)
        lines.append(f"- 目标厂商覆盖：{after['covered']}/{after['total']}"
                     f"（本次新覆盖 {gained} 个），缺口 {len(after['missing'])} 个")
        n_check = sum(1 for it in new_data["items"] if it.get("s") == "check")
        n_ending = sum(1 for it in new_data["items"] if it.get("s") == "ending")
        lines.append(f"- 待复核（check）{n_check} 条，即将截止（ending）{n_ending} 条")
        if after["missing"]:
            names = "、".join(str(t.get("vendor")) for t in after["missing"][:12])
            lines.append(f"- 缺口示例：{names}" + (" 等" if len(after["missing"]) > 12 else ""))
        lines.append("")

    if sources:
        lines += ["### 搜索引用", ""]
        for s in sources[:15]:
            title = _md_cell(s["title"]) or s["uri"]
            lines.append(f"- [{title}]({s['uri']})")
        if len(sources) > 15:
            lines.append(f"- …另有 {len(sources) - 15} 条")
        lines.append("")
    return "\n".join(lines)


def _gh_output(**kv):
    path = os.environ.get("GITHUB_OUTPUT")
    if not path:
        return
    with open(path, "a", encoding="utf-8") as f:
        for k, v in kv.items():
            v = str(v).replace("\n", " ").strip()
            if v:
                f.write(f"{k}={v}\n")


# ---------------------------------------------------------------- main

def main():
    if not DATA_FILE.exists():
        log(f"找不到 {DATA_FILE}")
        return 1

    raw_text = DATA_FILE.read_text(encoding="utf-8")
    try:
        data = json.loads(raw_text)
    except Exception as e:
        log(f"data.json 不是合法 JSON：{e}")
        return 1
    for k in ("updated", "items", "changes"):
        if k not in data:
            log(f"data.json 缺少字段 {k}")
            return 1
    if len(data["items"]) < 20:
        log(f"data.json 条目数异常（{len(data['items'])} < 20），中止")
        return 1

    log(f"开始更新：{TODAY_S}，当前 {len(data['items'])} 条")
    vendors = load_vendors()
    cov_before = vendor_coverage(data, vendors)
    log(f"目标厂商覆盖：{cov_before['covered']}/{cov_before['total']}，缺口 {len(cov_before['missing'])} 个")
    try:
        plan = build_search_plan(data, vendors)
        search_text, sources, st = run_searches(plan)
        log(f"搜索完成：{st['ok']}/{st['queries']} 条查询成功，引用 {len(sources)} 个来源")

        prompt = PROMPT_TEMPLATE
        prompt = prompt.replace("{{today}}", TODAY_S).replace("{{since}}", SINCE_S).replace("{{end_soon}}", END_SOON_S)
        covered_text = "\n".join(f"- {it['id']}｜{it['c']}｜{it['n']}｜{it['o']}" for it in data["items"])
        prompt = (prompt.replace("{{data}}", dump_data(data))
                  .replace("{{covered}}", covered_text).replace("{{search}}", search_text))
        log(f"prompt {len(prompt)} 字符，开始调用 Gemini")
        resp, model = call_gemini(prompt)
        text, finish = extract_result(resp)
        log(f"模型 {model} 返回 {len(text)} 字符，finishReason={finish}")
        try:
            patch = parse_json_object(text)
        except ValueError as e:
            log(f"模型输出无法解析为 JSON（{e}）；原始输出前 400 字符：{text[:400]!r}")
            log("附带纠错提示重新调用模型一次...")
            repair_prompt = prompt + (
                "\n\n【重要】你上一次的输出无法被程序解析为 JSON 对象。"
                "请重新输出，且只输出一个严格的 JSON 对象：不要代码块标记（```）、不要任何解释文字、"
                "字符串内的双引号必须转义，不能有尾逗号。"
            )
            resp, model = call_gemini(repair_prompt)
            text, finish = extract_result(resp)
            log(f"重试后模型 {model} 返回 {len(text)} 字符，finishReason={finish}")
            try:
                patch = parse_json_object(text)
            except ValueError as e2:
                log(f"重试后仍无法解析为 JSON（{e2}）；原始输出前 400 字符：{text[:400]!r}")
                raise
        new_data, changed, report = apply_patch(data, patch)
        cov_after = vendor_coverage(new_data, vendors)
        new_en_data = None
        if changed and EN_DATA_FILE.exists():
            en_data = json.loads(EN_DATA_FILE.read_text(encoding="utf-8"))
            new_en_data = sync_en_data(data, new_data, en_data, translate_to_english)
            log("英文 data.en.json 已同步当日变动")
    except Exception as e:
        log(f"更新失败：{e}")
        write_step_summary(f"## freebie-site 每日更新 {TODAY_S} 失败\n\n```\n{e}\n```\n")
        return 1

    write_step_summary(build_markdown(model, data, new_data, changed, report, sources,
                                      coverage=(cov_before, cov_after)))

    if not changed:
        log(f"今日无变化：{report.get('summary') or '（无总结）'}")
        for d in report["dropped"]:
            log(f"  [跳过] {d}")
        _gh_output(changed="false")
        return 0

    # 写回前的最终校验
    ids = [it["id"] for it in new_data["items"]]
    if len(ids) != len(set(ids)):
        log("校验失败：出现重复 id，中止写入")
        return 1
    if len(ids) < 20:
        log(f"校验失败：更新后条目数异常（{len(ids)}），中止写入")
        return 1
    out_text = dump_data(new_data)
    json.loads(out_text)  # 必须能被解析
    DATA_FILE.write_bytes(out_text.encode("utf-8"))
    if new_en_data is not None:
        en_text = dump_data(new_en_data)
        json.loads(en_text)
        EN_DATA_FILE.write_bytes(en_text.encode("utf-8"))

    _gh_output(changed="true", commit_message=f"data: 每日更新 {TODAY_S}")
    log(f"已写入 data.json：条目 {len(data['items'])} → {len(new_data['items'])}，"
        f"应用 {len(report['applied'])} 条操作，时间线新增 {len(report['added_changes'])} 条")
    for a in report["applied"]:
        log(f"  [{a['op']}] {a['id']} — {a['reason']}")
    for c in report["added_changes"]:
        log(f"  [timeline] {c['d']} {c['k']} {c['x']}")
    for d in report["dropped"]:
        log(f"  [跳过] {d}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
