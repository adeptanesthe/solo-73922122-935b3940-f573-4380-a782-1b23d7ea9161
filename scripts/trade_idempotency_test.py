#!/usr/bin/env python3
"""网页报成交“同一张表单只成交一次”的端到端验收脚本。

对运行中的网站走 HTTP 验证本次修复的全部口径：

  1. 总览页每张报成交表单带唯一 report_no 隐藏域，两次 GET 令牌不同；
  2. 同一张表单（同 report_no）顺序重送 / 并发同时送达：只入账一笔，
     重送回显原成交号与“该笔入账后卖单余量”快照；
  3. 原 JSON API 不带 report_no 时保持老语义：连报两笔相同有效成交各记一笔；
  4. 已入账后同令牌改内容（改份数/买家）一律 409 拒收，原回执不变；
  5. 首次提交失败（超余量）账面照旧、令牌不留回执，同一表单更正后可报；
  6. 分别打开的两张表单（两个令牌）内容完全相同且条件满足，各记一笔；
  7. 卖单全成、市场定局后，凭令牌仍可取回原成交号与入账后余量快照；
     定局后新成交（带不带令牌）仍拒收。

用法：
  PM_BASE_URL=http://127.0.0.1:8000 python3 -I scripts/trade_idempotency_test.py
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

BASE = os.environ.get("PM_BASE_URL", "http://127.0.0.1:8000")
PREFIX = f"rf{int(time.time())}"
PASS = 0
FAIL = 0

TOKEN_RE = re.compile(r'name="report_no"\s+value="(tr_[0-9a-f]+)"')
TRADE_ID_RE = re.compile(r"成交号\s*<strong>\s*#(\d+)\s*</strong>")
REMAIN_RE = re.compile(r"卖单余量\s*<strong>\s*(\d+)\s*</strong>")


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ✓ {name}")
    else:
        FAIL += 1
        print(f"  ✗ {name} {detail}")


def call(method: str, path: str, payload: dict | None = None,
         form: dict | None = None, raw: bool = False):
    """返回 (status, json_or_text)。form 走网页表单编码，其余走 JSON。"""
    if form is not None:
        data = urllib.parse.urlencode(form).encode()
        headers = {"Content-Type": "application/x-www-form-urlencoded"}
    else:
        data = json.dumps(payload).encode() if payload is not None else None
        headers = {"Content-Type": "application/json"}
    req = urllib.request.Request(BASE + path, data=data, method=method,
                                 headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            body = resp.read().decode()
            ctype = resp.headers.get("Content-Type", "")
            if raw or "html" in ctype:
                return resp.status, body
            return resp.status, json.loads(body)
    except urllib.error.HTTPError as exc:
        body = exc.read().decode()
        ctype = exc.headers.get("Content-Type", "")
        if raw or "html" in ctype:
            return exc.code, body
        try:
            return exc.code, json.loads(body)
        except json.JSONDecodeError:
            return exc.code, body


def dashboard_token() -> str:
    status, html = call("GET", "/", raw=True)
    assert status == 200, f"GET / 失败: {status}"
    m = TOKEN_RE.search(html)
    assert m, "总览页报成交表单缺少 report_no 隐藏域"
    return m.group(1)


def api_trade(payload: dict):
    return call("POST", "/api/trades", payload=payload)


def order_state(order_id: int) -> dict:
    _, body = call("GET", f"/api/orders/{order_id}")
    return body["data"]


def account_yes_free(account_id: str) -> int:
    _, body = call("GET", f"/api/accounts/{account_id}")
    return body["data"]["tickets"]["yes"]["free"]


def setup_order(tag: str, qty: int = 10, lock: int = 100):
    seller = f"{PREFIX}_{tag}_s"
    buyer = f"{PREFIX}_{tag}_b"
    call("POST", "/api/accounts", {"account_id": seller})
    call("POST", "/api/accounts", {"account_id": buyer})
    call("POST", "/api/lock", {"account_id": seller, "amount": lock})
    _, body = call("POST", "/api/orders",
                   {"seller_id": seller, "side": "yes", "qty": qty})
    return seller, buyer, int(body["data"]["order_id"])


def main() -> int:
    print(f"报成交幂等验收目标：{BASE}（前缀 {PREFIX}）")

    print("[1] 总览页表单令牌：每次 GET 一张新表单、令牌不同")
    t_a, t_b = dashboard_token(), dashboard_token()
    check("两次打开总览得到不同 report_no", t_a != t_b, f"{t_a} vs {t_b}")
    status, html = call("GET", "/", raw=True)
    check("表单提交到 /web/trades 且带防连点标记",
          'action="/web/trades"' in html and "lock-submit" in html)

    print("[2] 同一张网页表单连发两次（同令牌、同内容）：只成交一次")
    seller, buyer, oid = setup_order("dup", qty=10)
    token = dashboard_token()
    form = {"report_no": token, "order_id": oid, "buyer_id": buyer, "qty": 2}
    s1, h1 = call("POST", "/web/trades", form=form, raw=True)
    id1 = TRADE_ID_RE.search(h1)
    rem1 = REMAIN_RE.search(h1)
    check("首次提交 200 且页面显示成交号与入账后余量 8",
          s1 == 200 and id1 is not None and rem1 is not None
          and rem1.group(1) == "8",
          f"status={s1} snippet={h1[:200]}")
    trade_id_1 = int(id1.group(1)) if id1 else -1
    s2, h2 = call("POST", "/web/trades", form=form, raw=True)
    id2 = TRADE_ID_RE.search(h2)
    rem2 = REMAIN_RE.search(h2)
    check("同表重送 200，回显同一成交号 #%d 与同一余量快照 8，且标明未重复入账"
          % trade_id_1,
          s2 == 200 and id2 is not None and int(id2.group(1)) == trade_id_1
          and rem2 is not None and rem2.group(1) == "8"
          and "重复提交已忽略" in h2,
          f"status={s2}")
    o = order_state(oid)
    check("卖单只入账一笔：qty_filled=2、trades 仅 1 笔、余量 8",
          o["qty_filled"] == 2 and len(o["trades"]) == 1
          and o["remaining"] == 8 and o["trades"][0]["trade_id"] == trade_id_1,
          json.dumps(o, ensure_ascii=False))
    check("买家只多拿 2 份票", account_yes_free(buyer) == 2,
          f"free={account_yes_free(buyer)}")
    s, rep = call("GET", f"/api/trade-reports/{token}")
    check("GET /api/trade-reports/<token> 可取原回执（trade_id/remaining=8）",
          s == 200 and rep["data"]["trade_id"] == trade_id_1
          and rep["data"]["remaining_qty"] == 8,
          json.dumps(rep, ensure_ascii=False))
    s, body = api_trade({"report_no": token, "order_id": oid,
                         "buyer_id": buyer, "qty": 2})
    check("JSON API 带同一令牌重送同样幂等返回原回执",
          s == 200 and body["data"]["idempotent"] is True
          and body["data"]["trade_id"] == trade_id_1
          and body["data"]["remaining_qty"] == 8,
          json.dumps(body, ensure_ascii=False))
    o = order_state(oid)
    check("API 重送后仍只有 1 笔成交、累计成交 2",
          len(o["trades"]) == 1 and o["qty_filled"] == 2)

    print("[3] 原 API 不带令牌连报两笔相同有效成交：各记一笔（老语义不变）")
    _, buyer_l, oid_l = setup_order("legacy", qty=10)
    payload_l = {"order_id": oid_l, "buyer_id": buyer_l, "qty": 3}
    s_a, b_a = api_trade(payload_l)
    s_b, b_b = api_trade(payload_l)
    check("两次无令牌相同请求均 200", s_a == 200 and s_b == 200,
          f"{s_a} {b_a} | {s_b} {b_b}")
    check("两笔成交号不同、均标记为非幂等首记",
          b_a["data"]["trade_id"] != b_b["data"]["trade_id"]
          and b_a["data"]["idempotent"] is False
          and b_b["data"]["idempotent"] is False,
          f"{b_a.get('data',{}).get('trade_id')} vs "
          f"{b_b.get('data',{}).get('trade_id')}")
    check("两笔余量快照依次为 7、4",
          b_a["data"]["remaining_qty"] == 7 and b_b["data"]["remaining_qty"] == 4,
          f"{b_a['data']['remaining_qty']},{b_b['data']['remaining_qty']}")
    o = order_state(oid_l)
    check("卖单累计成交 6、trades 2 笔、余量 4；买家得 6 份",
          o["qty_filled"] == 6 and len(o["trades"]) == 2 and o["remaining"] == 4
          and account_yes_free(buyer_l) == 6,
          json.dumps(o, ensure_ascii=False))

    print("[4] 同一张表单同时送达（8 并发同令牌）：恰好一笔入账")
    _, buyer_c, oid_c = setup_order("conc", qty=10)
    token_c = f"{PREFIX}_conc_form"
    payload_c = {"report_no": token_c, "order_id": oid_c,
                 "buyer_id": buyer_c, "qty": 3}
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: api_trade(payload_c), range(8)))
    codes = sorted(r[0] for r in results)
    ids = {r[1]["data"]["trade_id"] for r in results if r[0] == 200}
    first_flags = [r[1]["data"].get("idempotent") for r in results if r[0] == 200]
    check("8 个并发请求全部 200，且都指向同一个成交号",
          codes == [200] * 8 and len(ids) == 1, str(codes) + f" ids={ids}")
    check("恰好 1 次首记（idempotent=False），其余 7 次回原回执",
          first_flags.count(False) == 1 and first_flags.count(True) == 7,
          str(first_flags))
    o = order_state(oid_c)
    check("并发同表只成交 3 份、trades 仅 1 笔、余量 7",
          o["qty_filled"] == 3 and len(o["trades"]) == 1
          and o["remaining"] == 7, json.dumps(o, ensure_ascii=False))
    check("买家只拿到 3 份", account_yes_free(buyer_c) == 3)

    print("[5] 已入账后同令牌改内容重送：拒收且原回执不变")
    s, body = api_trade({"report_no": token, "order_id": oid,
                         "buyer_id": buyer, "qty": 4})
    check("改份数同令牌 → 409 且提示内容不一致",
          s == 409 and "不一致" in body.get("error", ""), f"{s} {body}")
    s, html = call("POST", "/web/trades",
                   form={"report_no": token, "order_id": oid,
                         "buyer_id": buyer, "qty": 5}, raw=True)
    check("网页改内容重送 → 409 页面提示拒收", s == 409 and "不一致" in html,
          f"status={s}")
    other_buyer = f"{PREFIX}_other_b"
    call("POST", "/api/accounts", {"account_id": other_buyer})
    s, body = api_trade({"report_no": token, "order_id": oid,
                         "buyer_id": other_buyer, "qty": 2})
    check("改买家同令牌 → 409", s == 409, f"{s} {body}")
    s, body = api_trade({"report_no": token, "order_id": oid,
                         "buyer_id": buyer, "qty": 2})
    check("改内容被拒后，原内容重送仍返回原成交号",
          s == 200 and body["data"]["trade_id"] == trade_id_1
          and body["data"]["idempotent"] is True)
    o = order_state(oid)
    check("改内容拒收后账面不变（仍 1 笔、成交 2、余量 8）",
          len(o["trades"]) == 1 and o["qty_filled"] == 2 and o["remaining"] == 8)
    check("被改指的买家没有多拿票", account_yes_free(other_buyer) == 0)

    print("[6] 首次提交失败：账面照旧、令牌未被占用，更正后同一表单可报")
    _, buyer_f, oid_f = setup_order("fail", qty=10)
    token_f = dashboard_token()
    s, html = call("POST", "/web/trades",
                   form={"report_no": token_f, "order_id": oid_f,
                         "buyer_id": buyer_f, "qty": 999}, raw=True)
    check("超余量首次提交被拒（400）且页面保留错误与表单号",
          s == 400 and "超过余单份数" in html and token_f in html,
          f"status={s}")
    s, rep = call("GET", f"/api/trade-reports/{token_f}")
    check("失败的令牌没有留下回执（GET 404）", s == 404, f"status={s}")
    o = order_state(oid_f)
    check("失败后账面照旧（0 成交、余量 10、无 trades）",
          o["qty_filled"] == 0 and o["remaining"] == 10
          and len(o["trades"]) == 0)
    check("买家未得票", account_yes_free(buyer_f) == 0)
    s, h2 = call("POST", "/web/trades",
                 form={"report_no": token_f, "order_id": oid_f,
                       "buyer_id": buyer_f, "qty": 2}, raw=True)
    idf = TRADE_ID_RE.search(h2)
    remf = REMAIN_RE.search(h2)
    check("同一表单更正为 2 份后提交成功，页面显示成交号与余量 8",
          s == 200 and idf is not None and remf is not None
          and remf.group(1) == "8", f"status={s}")
    trade_id_f = int(idf.group(1)) if idf else -1
    s, rep = call("GET", f"/api/trade-reports/{token_f}")
    check("更正入账后令牌可查到回执且指向新成交",
          s == 200 and rep["data"]["trade_id"] == trade_id_f
          and rep["data"]["remaining_qty"] == 8)

    print("[7] 分别打开的两张表单填得一样：条件满足时各记一笔")
    _, buyer_i, oid_i = setup_order("indep", qty=10)
    t1, t2 = dashboard_token(), dashboard_token()
    form_i = {"order_id": oid_i, "buyer_id": buyer_i, "qty": 2}
    s1, h1 = call("POST", "/web/trades", form={**form_i, "report_no": t1}, raw=True)
    id_i1 = int(TRADE_ID_RE.search(h1).group(1))
    rem_i1 = REMAIN_RE.search(h1).group(1)
    s2, h2 = call("POST", "/web/trades", form={**form_i, "report_no": t2}, raw=True)
    id_i2 = int(TRADE_ID_RE.search(h2).group(1))
    rem_i2 = REMAIN_RE.search(h2).group(1)
    check("两张独立表单均 200，成交号不同（%d vs %d）" % (id_i1, id_i2),
          s1 == 200 and s2 == 200 and id_i1 != id_i2, f"{s1},{s2}")
    check("各自余量快照分别为 8 与 6（第二笔按当时余量扣）",
          rem_i1 == "8" and rem_i2 == "6", f"{rem_i1},{rem_i2}")
    o = order_state(oid_i)
    check("卖单累计成交 4、trades 2 笔、余量 6",
          o["qty_filled"] == 4 and len(o["trades"]) == 2 and o["remaining"] == 6)
    check("买家共得 4 份票", account_yes_free(buyer_i) == 4)
    s, body = api_trade({"report_no": t1, **form_i})
    check("第一张表单重送仍回其原成交 #%d（不与第二张混淆）" % id_i1,
          s == 200 and body["data"]["trade_id"] == id_i1
          and body["data"]["remaining_qty"] == 8
          and body["data"]["idempotent"] is True)

    print("[8] 卖单全成 / 市场定局后仍可重取原回执；定局后拒收新成交")
    _, buyer_full, oid_full = setup_order("full", qty=5)
    t_full = dashboard_token()
    s, body = api_trade({"report_no": t_full, "order_id": oid_full,
                         "buyer_id": buyer_full, "qty": 5})
    check("一笔报满 5 份，单据 filled、快照余量 0",
          s == 200 and body["data"]["order_status"] == "filled"
          and body["data"]["remaining_qty"] == 0, json.dumps(body, ensure_ascii=False))
    s, body = api_trade({"report_no": t_full, "order_id": oid_full,
                         "buyer_id": buyer_full, "qty": 5})
    check("全成后同表重送仍返回原成交号与余量 0（不被“已非未结”拦截）",
          s == 200 and body["data"]["idempotent"] is True
          and body["data"]["remaining_qty"] == 0)

    s, body = call("POST", "/api/resolve", {"winning_side": "yes"})
    check("市场确认成功", s == 200 and body["ok"] is True, f"{s} {body}")
    # [2] 的令牌对应一笔 2/10 成交，入账后快照余量 8；定局后其剩余 8 被
    # 失效，但重取回的必须仍是快照 8 与原成交号，而不是当前余量 0。
    s, body = api_trade({"report_no": token, "order_id": oid,
                         "buyer_id": buyer, "qty": 2})
    check("定局后重送旧表单：仍返回原成交 #%d 与入账后余量快照 8" % trade_id_1,
          s == 200 and body["data"]["trade_id"] == trade_id_1
          and body["data"]["remaining_qty"] == 8
          and body["data"]["idempotent"] is True, json.dumps(body, ensure_ascii=False))
    s, rep = call("GET", f"/api/trade-reports/{token_f}")
    check("定局后 GET 回执账仍可查（[6] 更正那笔，快照余量 8、入账时 open）",
          s == 200 and rep["data"]["remaining_qty"] == 8
          and rep["data"]["order_status"] == "open",
          json.dumps(rep, ensure_ascii=False))
    s, body = api_trade({"report_no": dashboard_token(), "order_id": oid_f,
                         "buyer_id": buyer_f, "qty": 1})
    check("定局后新表单报成交仍被拒收（409）", s == 409, f"{s} {body}")
    s, body = api_trade({"order_id": oid_f, "buyer_id": buyer_f, "qty": 1})
    check("定局后无令牌老 API 报成交同样被拒收", s == 409, f"{s} {body}")

    print(f"\n报成交幂等验收：通过 {PASS} 项，失败 {FAIL} 项")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
