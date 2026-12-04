"""Flask 路由：网页表单 + 同功能的 JSON API（自测脚本走 API）。"""
from __future__ import annotations

from uuid import uuid4

from flask import (Blueprint, Flask, abort, flash, jsonify, redirect,
                   render_template, request, url_for)

from . import queries, services
from .db import init_db, write_tx
from .errors import ServiceError

api = Blueprint("api", __name__, url_prefix="/api")

# 报成交表单实例号的可接受字段名：网页隐藏域用 report_no；
# 同时兼容 request_no / form_id 等常见命名与幂等头，方便外部脚本按
# 各自习惯携带“同一张表单”的身份。
TRADE_KEY_FIELDS = ("report_no", "trade_report_no", "trade_request_no",
                    "form_no", "form_id", "form_token", "client_token",
                    "idempotency_key", "request_no")


def _payload() -> dict:
    if request.is_json:
        data = request.get_json(silent=True) or {}
        if not isinstance(data, dict):
            raise ServiceError("JSON body 必须是对象")
        return data
    return {k: v for k, v in request.form.items() if v != ""}


def _want_json() -> bool:
    return request.is_json or request.path.startswith("/api/")


def _trade_key(p: dict) -> str | None:
    """从请求体/头中取报成交表单实例号；没有则返回 None（走原 API 语义）。"""
    for name in TRADE_KEY_FIELDS:
        value = p.get(name)
        if value is not None and str(value).strip():
            return str(value).strip()
    header_key = request.headers.get("X-Idempotency-Key")
    if header_key and header_key.strip():
        return header_key.strip()
    return None


def _new_trade_form() -> dict:
    """每张总览页报成交表单的实例令牌（一次 GET 一张新表单）。"""
    return {"report_no": f"tr_{uuid4().hex}", "order_id": "",
            "buyer_id": "", "qty": "1"}


def _dashboard_context(trade_form: dict | None = None,
                       trade_receipt: dict | None = None,
                       trade_error: str | None = None) -> dict:
    return {
        "market": queries.get_market(),
        "accounts": queries.list_accounts()[:20],
        "invariants": queries.verify_invariants(),
        "trade_form": trade_form if trade_form is not None else _new_trade_form(),
        "trade_receipt": trade_receipt,
        "trade_error": trade_error,
    }


def _handle(callable_, *args):
    """统一执行服务调用，HTML 出错回页面、JSON 出错回错误体。"""
    try:
        with write_tx() as conn:
            result = callable_(conn, *args)
    except ServiceError as exc:
        if _want_json():
            return jsonify({"error": exc.message}), exc.code
        flash(f"操作被拒：{exc.message}", "error")
        return redirect(request.referrer or url_for("page_dashboard"))
    if _want_json():
        return jsonify({"ok": True, "data": result})
    flash(f"操作成功：{result}", "ok")
    return redirect(request.referrer or url_for("page_dashboard"))


# ---------------- JSON API ----------------

@api.post("/accounts")
def api_create_account():
    return _handle(services.create_account, _payload().get("account_id"))


@api.post("/lock")
def api_lock():
    p = _payload()
    return _handle(services.lock_coins, p.get("account_id"), p.get("amount"))


@api.post("/orders")
def api_place_order():
    p = _payload()
    return _handle(services.place_sell_order,
                   p.get("seller_id"), p.get("side"), p.get("qty"))


@api.post("/orders/<int:order_id>/cancel")
def api_cancel_order(order_id):
    return _handle(services.cancel_sell_order, order_id)


@api.post("/trades")
def api_report_trade():
    p = _payload()
    return _handle(services.report_trade,
                   p.get("order_id"), p.get("buyer_id"), p.get("qty"),
                   _trade_key(p))


@api.get("/trade-reports/<report_no>")
def api_trade_report(report_no):
    data = queries.get_trade_report(report_no)
    if data is None:
        return jsonify({"error": "报成交表单号不存在，或该表单首次提交未成功入账"}), 404
    return jsonify({"ok": True, "data": data})


@api.post("/resolve")
def api_resolve():
    return _handle(services.resolve_market, _payload().get("winning_side"))


@api.post("/redeem")
def api_redeem():
    p = _payload()
    return _handle(services.redeem, p.get("account_id"),
                   p.get("request_no"), p.get("side"), p.get("qty"))


@api.get("/accounts/<account_id>")
def api_account(account_id):
    data = queries.get_account(account_id)
    if data is None:
        return jsonify({"error": "账户不存在"}), 404
    return jsonify({"ok": True, "data": data})


@api.get("/orders")
def api_orders():
    return jsonify({"ok": True, "data": queries.list_orders(
        status=request.args.get("status") or None,
        page=request.args.get("page", 1),
        page_size=request.args.get("page_size", 50),
    )})


@api.get("/orders/<int:order_id>")
def api_order(order_id):
    data = queries.get_order(order_id)
    if data is None:
        return jsonify({"error": "挂单不存在"}), 404
    return jsonify({"ok": True, "data": data})

@api.get("/health")
def api_health():
    return jsonify({"ok": True, "data": queries.verify_invariants()})


# ---------------- 网页 ----------------

def page_dashboard():
    return render_template("dashboard.html", **_dashboard_context())


def web_report_trade():
    """总览页“按单号报成交”表单的专用入口。

    表单自带 report_no（每张表单一个）：同表重送由服务层幂等返回原回执；
    网页直接在总览页渲染回执/错误并保留原表单内容与同一令牌，失败后可
    当场更正再报，无需重新打开表单。
    """
    p = _payload()
    key = _trade_key(p)
    form_state = {
        "report_no": key or _new_trade_form()["report_no"],
        "order_id": p.get("order_id") or "",
        "buyer_id": p.get("buyer_id") or "",
        "qty": p.get("qty") or "1",
    }
    try:
        with write_tx() as conn:
            result = services.report_trade(
                conn, p.get("order_id"), p.get("buyer_id"), p.get("qty"),
                report_no=key,
            )
    except ServiceError as exc:
        if _want_json():
            return jsonify({"error": exc.message}), exc.code
        # 首次提交失败：事务已回滚、账面照旧，令牌未留回执；
        # 保留用户已填内容与同一表单号，更正后可直接再报。
        return render_template(
            "dashboard.html",
            **_dashboard_context(trade_form=form_state, trade_error=exc.message),
        ), exc.code

    if _want_json():
        return jsonify({"ok": True, "data": result})
    # 网页表单：在总览页内直接展示本次/原回执（含原成交号与入账后余量），
    # 表单仍保留同一令牌，再次点击即走幂等重送。
    return render_template(
        "dashboard.html",
        **_dashboard_context(trade_form=form_state, trade_receipt=result),
    )


def page_accounts():
    return render_template("accounts.html",
                           accounts=queries.list_accounts(),
                           market=queries.get_market())


def page_account_detail(account_id):
    data = queries.get_account(account_id)
    if data is None:
        abort(404)
    return render_template("account_detail.html", a=data)


def page_orders():
    status = request.args.get("status") or None
    page = request.args.get("page", 1)
    data = queries.list_orders(status=status, page=page)
    return render_template("orders.html", data=data, status=status or "")


def page_order_detail(order_id):
    data = queries.get_order(order_id)
    if data is None:
        abort(404)
    return render_template("order_detail.html", o=data)


def page_trades():
    data = queries.list_trades(page=request.args.get("page", 1))
    return render_template("trades.html", data=data)


def page_events():
    data = queries.list_events(page=request.args.get("page", 1))
    return render_template("events.html", data=data)


def create_app() -> Flask:
    app = Flask(__name__)
    app.secret_key = "offline-prediction-market-drill"
    app.register_blueprint(api)

    app.add_url_rule("/", view_func=page_dashboard)
    app.add_url_rule("/accounts", view_func=page_accounts)
    app.add_url_rule("/accounts/<account_id>", view_func=page_account_detail)
    app.add_url_rule("/orders", view_func=page_orders)
    app.add_url_rule("/orders/<int:order_id>", view_func=page_order_detail)
    app.add_url_rule("/trades", view_func=page_trades)
    app.add_url_rule("/events", view_func=page_events)

    # 表单 POST（逻辑与 API 共用同一服务层）
    app.add_url_rule("/web/accounts", view_func=api_create_account,
                     methods=["POST"])
    app.add_url_rule("/web/lock", view_func=api_lock, methods=["POST"])
    app.add_url_rule("/web/orders", view_func=api_place_order, methods=["POST"])
    app.add_url_rule("/web/orders/<int:order_id>/cancel",
                     view_func=api_cancel_order, methods=["POST"])
    app.add_url_rule("/web/trades", view_func=web_report_trade, methods=["POST"])
    app.add_url_rule("/web/resolve", view_func=api_resolve, methods=["POST"])
    app.add_url_rule("/web/redeem", view_func=api_redeem, methods=["POST"])

    @app.errorhandler(ServiceError)
    def handle_service_error(exc):
        return jsonify({"error": exc.message}), exc.code

    @app.template_filter("yesno_zh")
    def yesno_zh(value):
        return {"yes": "是票", "no": "否票", "open": "未结",
                "cancelled": "已撤", "filled": "全成",
                "invalidated": "已失效"}.get(value, value)

    init_db()
    return app


app = create_app()
