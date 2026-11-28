"""Dashboard: black, simple, phone-installable, password-protected. Run: python -m dashboard.app"""
import csv
import hmac
import io
import os
import secrets
import time
from datetime import datetime, timedelta
from functools import wraps
from zoneinfo import ZoneInfo

from flask import Flask, Response, jsonify, redirect, request, send_from_directory, session
from werkzeug.middleware.proxy_fix import ProxyFix

from urllib.parse import quote_plus

from scanner import db, schwab
from scanner.config import ASSET_LABEL, EDITABLE, Config

cfg = Config()
TZ = ZoneInfo(os.getenv("TZ_NAME", "America/Chicago"))
app = Flask(__name__, static_folder="static", static_url_path="/static")
app.json.sort_keys = False      # keep market order BTC, Gold, Silver, Oil, Nat Gas
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)   # behind Caddy (HTTPS)
conn = db.connect(cfg.db_path)

# Session secret is created once and kept in the database, so logins survive restarts.
_secret = db.get(conn, "session_secret")
if not _secret:
    _secret = secrets.token_hex(32)
    db.put(conn, "session_secret", _secret)
app.secret_key = _secret
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
                  PERMANENT_SESSION_LIFETIME=timedelta(days=30))

_fails = {}   # ip -> [count, first_fail_ts]   simple brute-force lockout


def _locked(ip):
    n, t0 = _fails.get(ip, (0, 0))
    if time.time() - t0 > 600:
        _fails.pop(ip, None)
        return False
    return n >= 5


def auth(f):
    @wraps(f)
    def wrap(*a, **kw):
        if cfg.dash_password and not session.get("ok"):
            if request.path.startswith("/api/") or request.path.endswith(".csv"):
                return jsonify(error="login required"), 401
            return redirect("/login")
        return f(*a, **kw)
    return wrap


def _login_page(error=""):
    html = open(os.path.join(app.static_folder, "login.html"), encoding="utf-8").read()
    return html.replace("{{ERROR}}", error)


@app.get("/login")
def login_form():
    if not cfg.dash_password or session.get("ok"):
        return redirect("/")
    return _login_page()


@app.post("/login")
def login():
    ip = request.remote_addr or "?"
    if _locked(ip):
        return _login_page("Too many attempts. Try again in 10 minutes."), 429
    u, p = request.form.get("username", ""), request.form.get("password", "")
    if hmac.compare_digest(u, cfg.dash_user) and hmac.compare_digest(p, cfg.dash_password or ""):
        _fails.pop(ip, None)
        session.clear()
        session["ok"] = True
        session.permanent = bool(request.form.get("remember"))
        app.config["SESSION_COOKIE_SECURE"] = request.scheme == "https"
        return redirect("/")
    n, t0 = _fails.get(ip, (0, time.time()))
    _fails[ip] = (n + 1, t0)
    return _login_page("Wrong username or password."), 401


@app.get("/logout")
def logout():
    session.clear()
    return redirect("/login")


# App files: public on purpose (no data in them) so the phone can install the app.
@app.get("/manifest.json")
def manifest():
    return send_from_directory(app.static_folder, "manifest.json", mimetype="application/manifest+json")


@app.get("/sw.js")
def service_worker():
    r = send_from_directory(app.static_folder, "sw.js", mimetype="application/javascript")
    r.headers["Cache-Control"] = "no-cache"
    return r


@app.get("/icons/<path:name>")
def icons(name):
    return send_from_directory(os.path.join(app.static_folder, "icons"), name)


def summary(mode):
    start = datetime.now(TZ).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    rows = [dict(r) for r in conn.execute("SELECT * FROM trades WHERE mode=?", (mode,))]
    done = [r for r in rows if r["status"] in ("won", "lost")]
    today = [r for r in done if (r["settled_ts"] or 0) >= start]
    wins = sum(1 for r in done if r["status"] == "won")
    return {
        "pnl_all": round(sum(r["pnl"] for r in done), 2),
        "pnl_today": round(sum(r["pnl"] for r in today), 2),
        "trades": len(done),
        "open": sum(1 for r in rows if r["status"] == "open"),
        "win_rate": round(100 * wins / len(done), 1) if done else None,
        "signals_today": sum(1 for r in rows if r["ts"] >= start),
    }


@app.get("/")
@auth
def index():
    return send_from_directory(app.static_folder, "index.html")


@app.get("/api/state")
@auth
def state():
    s = db.get(conn, "state", {}) or {}
    s["killed"] = bool(db.get(conn, "kill", False))
    s["kill_reason"] = db.get(conn, "kill_reason", "")
    s["paper"] = summary("paper")
    s["live"] = summary("live")
    s["recent"] = db.recent(conn, 20)
    s["server_ts"] = time.time()
    s["labels"] = ASSET_LABEL
    s["mode"] = db.get(conn, "trading_mode") or s.get("mode") or cfg.trading_mode   # switch shows instantly
    k = db.get(conn, "kalshi_key")
    s["kalshi"] = ({"connected": True, "key_hint": "…" + k["key_id"][-4:], "demo": bool(k.get("demo")),
                    "connected_at": k.get("connected_at"), "balance": k.get("balance")}
                   if k else {"connected": bool(cfg.api_key_id and cfg.private_key_path), "key_hint": "from .env"
                              if cfg.api_key_id else None, "demo": cfg.demo})
    sw = schwab.status(cfg.key_dir)
    eng = s.get("schwab") or {}
    sw.update(feed=eng.get("feed"), error=eng.get("error"), callback=f"{request.host_url.rstrip('/')}/schwab/callback")
    s["schwab"] = sw
    return jsonify(s)


@app.post("/api/mode")
@auth
def set_mode():
    body = request.get_json(silent=True) or {}
    mode = body.get("mode")
    if mode not in ("paper", "live"):
        return jsonify(ok=False, error="mode must be paper or live"), 400
    if mode == "live":
        if (body.get("confirm") or "").strip().upper() != "LIVE":
            return jsonify(ok=False, error='Type LIVE to confirm'), 400
        k = db.get(conn, "kalshi_key")
        if not k and not (cfg.api_key_id and cfg.private_key_path):
            return jsonify(ok=False, error="Connect your Kalshi account first"), 400
    db.put(conn, "trading_mode", mode)
    return jsonify(ok=True, mode=mode)


def _verify_key(key_id, pem_path, demo):
    """Make one signed balance call to prove the key works. Returns balance in dollars."""
    import dataclasses
    from scanner.kalshi import KalshiTrader
    kcfg = dataclasses.replace(cfg, api_key_id=key_id, private_key_path=pem_path, demo=demo)
    return KalshiTrader(kcfg).balance()


@app.post("/api/kalshi-key")
@auth
def save_key():
    from cryptography.hazmat.primitives import serialization
    body = request.get_json(silent=True) or {}
    key_id = (body.get("key_id") or "").strip()
    pem = (body.get("pem") or "").strip()
    demo = bool(body.get("demo"))
    if not key_id or len(key_id) < 8:
        return jsonify(ok=False, error="Paste the Key ID from Kalshi"), 400
    if "PRIVATE KEY" not in pem:
        return jsonify(ok=False, error="Paste the whole private key, including the BEGIN and END lines"), 400
    try:
        serialization.load_pem_private_key(pem.encode(), password=None)
    except Exception:
        return jsonify(ok=False, error="That private key could not be read. Copy it again exactly."), 400

    os.makedirs(cfg.key_dir, mode=0o700, exist_ok=True)
    final = os.path.join(cfg.key_dir, "kalshi_key.pem")
    tmp = final + ".new"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(pem + "\n")
    try:
        balance = _verify_key(key_id, tmp, demo)
    except Exception as e:
        os.remove(tmp)
        msg = str(e)
        hint = "Kalshi rejected the key — check the Key ID matches this private key"
        if "demo" not in msg and demo:
            hint += ", and that it is a DEMO key (demo.kalshi.co)"
        return jsonify(ok=False, error=f"{hint}. ({msg[:120]})"), 400
    os.replace(tmp, final)
    db.put(conn, "kalshi_key", {"key_id": key_id, "path": os.path.abspath(final), "demo": demo,
                                "version": str(time.time()), "connected_at": time.time(), "balance": balance})
    return jsonify(ok=True, balance=balance, demo=demo)


@app.delete("/api/kalshi-key")
@auth
def delete_key():
    path = os.path.join(cfg.key_dir, "kalshi_key.pem")
    if os.path.exists(path):
        os.remove(path)
    db.put(conn, "kalshi_key", None)
    db.put(conn, "trading_mode", "paper")      # no key = no live trading
    return jsonify(ok=True)


# ---------------- Schwab (live futures prices for Silver / Oil / Nat Gas) ----------------
def _schwab_redirect():
    return f"{request.host_url.rstrip('/')}/schwab/callback"


@app.post("/api/schwab-app")
@auth
def schwab_save_app():
    body = request.get_json(silent=True) or {}
    key, secret = (body.get("key") or "").strip(), (body.get("secret") or "").strip()
    if len(key) < 16 or len(secret) < 8:
        return jsonify(ok=False, error="Paste the App Key and Secret from developer.schwab.com → Apps"), 400
    schwab.save_app(cfg.key_dir, key, secret, _schwab_redirect())
    return jsonify(ok=True, login_url=schwab.auth_url(cfg.key_dir), callback=_schwab_redirect())


@app.get("/api/schwab-login")
@auth
def schwab_login():
    url = schwab.auth_url(cfg.key_dir)
    return redirect(url) if url else redirect("/#schwab")


@app.get("/schwab/callback")
@auth
def schwab_callback():
    code = request.args.get("code")
    if not code:
        return redirect("/?schwab=" + quote_plus(request.args.get("error") or "no code from Schwab"))
    try:
        schwab.exchange_code(cfg.key_dir, code)
    except Exception as e:
        return redirect("/?schwab=" + quote_plus(f"login failed: {str(e)[:150]}"))
    return redirect("/?schwab=connected")


@app.delete("/api/schwab")
@auth
def schwab_delete():
    schwab.disconnect(cfg.key_dir)
    return jsonify(ok=True)


@app.post("/api/kill")
@auth
def kill():
    db.put(conn, "kill", True)
    db.put(conn, "kill_reason", "stopped from dashboard")
    return jsonify(ok=True)


@app.post("/api/resume")
@auth
def resume():
    db.put(conn, "kill", False)
    db.put(conn, "kill_reason", "")
    return jsonify(ok=True)


# ---------------- Google Sheet feed ----------------
# The sheet pulls /sheet/<secret>.csv with =IMPORTDATA(). The secret link is the only key,
# so it is long and random, and can be replaced from the dashboard at any time.
def _sheet_token(rotate=False):
    t = None if rotate else db.get(conn, "sheet_token")
    if not t:
        t = secrets.token_urlsafe(24)
        db.put(conn, "sheet_token", t)
    return t


@app.get("/api/sheet-link")
@auth
def sheet_link():
    rotate = request.args.get("new") == "1"
    return jsonify(url=f"{request.host_url.rstrip('/')}/sheet/{_sheet_token(rotate)}.csv")


@app.get("/sheet/<token>.csv")
def sheet_csv(token):
    good = db.get(conn, "sheet_token")
    if not good or not hmac.compare_digest(token, good):
        return Response("not found", 404)
    rows = [dict(r) for r in conn.execute("SELECT * FROM trades ORDER BY ts DESC LIMIT 5000")]
    buf = io.StringIO()
    w = csv.writer(buf)
    # Column order is fixed: the sheet's color rules point at D, E, K and L.
    # Time and Time left are written as plain text so Google Sheets shows them as-is.
    w.writerow(["Time", "Mode", "Market", "Call", "Bought", "Qty", "Price", "Odds %", "Edge",
                "Time left", "Result", "P&L", "Momentum", "Price source", "Day", "Day P&L"])
    day_of = lambda r: datetime.fromtimestamp(r["ts"], TZ).strftime("%a %b %d")
    day_total = {}
    for r in rows:                                   # total settled P&L per day (midnight-midnight Central)
        if r.get("pnl") is not None:
            k = (r["mode"], day_of(r))
            day_total[k] = day_total.get(k, 0.0) + r["pnl"]
    for r in rows:
        fair = r.get("fair")
        odds = None if fair is None else (fair if r["side"] == "yes" else 1 - fair)
        ml = r.get("minutes_left")
        w.writerow([
            datetime.fromtimestamp(r["ts"], TZ).strftime("%a %b %d · %I:%M %p"),
            r["mode"].upper(),
            ASSET_LABEL.get(r["asset"], r["asset"] or ""),
            r.get("direction") or "",
            r["side"].upper(),
            int(r["contracts"]) if float(r["contracts"]).is_integer() else r["contracts"],
            f'{r["price"]:.2f}',
            "" if odds is None else round(odds * 100),
            "" if r.get("edge") is None else f'{r["edge"]:.3f}',
            "" if ml is None else f"{round(ml * 60) // 60}m {round(ml * 60) % 60:02d}s",
            r["status"].upper(),
            "" if r.get("pnl") is None else f'{r["pnl"]:.2f}',
            "" if r.get("mom_z") is None else f'{abs(r["mom_z"]):.2f}',
            r.get("src") or "",
            day_of(r),
            f'{day_total.get((r["mode"], day_of(r)), 0.0):.2f}',
        ])
    return Response(buf.getvalue(), mimetype="text/csv",
                    headers={"Cache-Control": "no-store"})


@app.get("/sheet/<token>/daily.csv")
def sheet_daily_csv(token):
    """One row per day (midnight-midnight Central), newest first. For a 'Daily' tab in the sheet."""
    good = db.get(conn, "sheet_token")
    if not good or not hmac.compare_digest(token, good):
        return Response("not found", 404)
    days = {}
    for r in conn.execute("SELECT * FROM trades WHERE status IN ('won','lost') ORDER BY ts DESC"):
        d = datetime.fromtimestamp(r["ts"], TZ)
        key = d.strftime("%Y-%m-%d")
        x = days.setdefault(key, {"label": d.strftime("%a %b %d"), "n": 0, "w": 0, "pnl": 0.0, "ln": 0, "lpnl": 0.0})
        if r["mode"] == "live":
            x["ln"] += 1; x["lpnl"] += r["pnl"]
        else:
            x["n"] += 1; x["w"] += r["status"] == "won"; x["pnl"] += r["pnl"]
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Day", "Trades", "Wins", "Win %", "P&L", "Live trades", "Live P&L"])
    for key in sorted(days, reverse=True):
        x = days[key]
        w.writerow([x["label"], x["n"], x["w"], round(100 * x["w"] / x["n"]) if x["n"] else "",
                    f'{x["pnl"]:.2f}', x["ln"], f'{x["lpnl"]:.2f}'])
    return Response(buf.getvalue(), mimetype="text/csv", headers={"Cache-Control": "no-store"})


@app.get("/sheet/<token>/tests.csv")
def sheet_tests_csv(token):
    """Strategy test, maker test and early-exit test results, for a 'Tests' tab in the sheet."""
    good = db.get(conn, "sheet_token")
    if not good or not hmac.compare_digest(token, good):
        return Response("not found", 404)
    st = db.get(conn, "state", {}) or {}
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Test", "Name", "What it does", "Trades", "Win %", "P&L", "Per trade (cents)", "Notes"])
    main = st.get("main_strategy") or "A"
    for v in st.get("variants") or []:
        w.writerow(["Strategy", f'{v["id"]} {v["name"]}', v["what"], v["trades"],
                    "" if v["win_rate"] is None else v["win_rate"], f'{v["pnl"]:.2f}',
                    "" if v["per_trade"] is None else round(v["per_trade"] * 100, 1),
                    ("★ MAIN STRATEGY · " if v["id"] == main else "") + f'{v.get("open", 0)} open'])
    for x in st.get("variants_by_asset") or []:
        w.writerow(["By market", f'{x["id"]} {x["name"]}', x["asset"], x["trades"], x["win_rate"],
                    f'{x["pnl"]:.2f}', round(x["per_trade"] * 100, 1), ""])
    m = st.get("maker_test")
    if m:
        w.writerow(["Maker", "Resting bids", "Join/beat best bid, never take the ask", m["settled"],
                    "" if m["win_rate"] is None else m["win_rate"], f'{m["pnl"]:.2f}',
                    "" if m["per_trade"] is None else round(m["per_trade"] * 100, 1),
                    f'{m["posted"]} posted, {m["filled"]} filled ({m["fill_rate"]}%), {m["cancelled"]} cancelled'])
        w.writerow(["Maker", "Taking the ask (A)", "Same period", m["a_all_n"], "", f'{m["a_all_pnl"]:.2f}',
                    "" if m["a_per_trade"] is None else round(m["a_per_trade"] * 100, 1),
                    f'A on same windows as fills: {m["a_same_n"]} trades, {m["a_same_pnl"]:.2f}'])
    for x in st.get("exit_test") or []:
        w.writerow(["Early exit", x["name"], "", x["trades"], "", f'{x["pnl"]:.2f}', "",
                    "" if x["rule"] == "hold" else f'{x["exits"]} sold early; losses cut {x["saved"]:.2f}; wins given up {x["gave_up"]:.2f}'])
    w.writerow([])
    w.writerow(["Updated", datetime.fromtimestamp(st.get("ts") or time.time(), TZ).strftime("%a %b %d · %I:%M %p"),
                "Since: strategies " + (datetime.fromtimestamp(st["variant_since"], TZ).strftime("%b %d %I:%M %p")
                                        if st.get("variant_since") else "?")])
    return Response(buf.getvalue(), mimetype="text/csv", headers={"Cache-Control": "no-store"})


@app.post("/api/main-strategy")
@auth
def set_main_strategy():
    from scanner import variants
    sid = ((request.get_json(silent=True) or {}).get("id") or "").upper()
    if sid != "A" and not variants.by_id(sid):
        return jsonify(ok=False, error="unknown strategy"), 400
    db.put(conn, "main_strategy", sid)
    db.put(conn, "rules_changed_at", time.time())
    db.put(conn, "rules_changed_what", f"Main strategy switched to {sid}")
    return jsonify(ok=True, main=sid)


@app.post("/api/markets")
@auth
def set_market():
    body = request.get_json(silent=True) or {}
    asset = (body.get("asset") or "").upper()
    if asset not in ASSET_LABEL:
        return jsonify(ok=False, error="unknown market"), 400
    cur = set(db.get(conn, "paused_assets") or [])
    (cur.add if body.get("paused") else cur.discard)(asset)
    db.put(conn, "paused_assets", sorted(cur))
    return jsonify(ok=True, paused=sorted(cur))


# ---------------- settings from the phone ----------------
@app.get("/api/settings")
@auth
def get_settings():
    saved = db.get(conn, "settings") or {}
    return jsonify(fields=[{"key": k, "label": v[0], "min": v[1], "max": v[2], "step": v[3],
                            "value": saved.get(k, getattr(cfg, k))} for k, v in EDITABLE.items()])


@app.post("/api/settings")
@auth
def save_settings():
    body = request.get_json(silent=True) or {}
    cur = dict(db.get(conn, "settings") or {})
    changed = []
    for k, v in body.items():
        if k not in EDITABLE:
            continue
        label, lo, hi, _ = EDITABLE[k]
        try:
            v = round(float(v), 4)
        except (TypeError, ValueError):
            return jsonify(ok=False, error=f"{label}: not a number"), 400
        if not lo <= v <= hi:
            return jsonify(ok=False, error=f"{label}: must be between {lo:g} and {hi:g}"), 400
        if cur.get(k, getattr(cfg, k)) != v:
            changed.append(f"{label} {v:g}")
        cur[k] = v
    lo_p = cur.get("min_price", cfg.min_price)
    hi_p = cur.get("max_price", cfg.max_price)
    if lo_p >= hi_p:
        return jsonify(ok=False, error="Lowest price must be below highest price"), 400
    if cur.get("trade_start_hour", cfg.trade_start_hour) == cur.get("trade_end_hour", cfg.trade_end_hour) \
            and cur.get("trade_start_hour", cfg.trade_start_hour) not in (0, 24):
        return jsonify(ok=False, error="Start and stop hours can't be the same (use 0 and 24 for all day)"), 400
    if not changed:
        return jsonify(ok=True, changed=[])
    db.put(conn, "settings", cur)
    db.put(conn, "rules_changed_at", time.time())               # starts a fresh 24h before/after scorecard
    db.put(conn, "rules_changed_what", (body.get("note") or ", ".join(changed))[:120])
    return jsonify(ok=True, changed=changed)


@app.get("/export.csv")
@auth
def export():
    rows = [dict(r) for r in conn.execute("SELECT * FROM trades ORDER BY ts")]
    buf = io.StringIO()
    if rows:
        w = csv.DictWriter(buf, fieldnames=list(rows[0].keys()))
        w.writeheader()
        for r in rows:
            r["ts"] = datetime.fromtimestamp(r["ts"], TZ).strftime("%Y-%m-%d %H:%M:%S")
            if r["settled_ts"]:
                r["settled_ts"] = datetime.fromtimestamp(r["settled_ts"], TZ).strftime("%Y-%m-%d %H:%M:%S")
            w.writerow(r)
    return Response(buf.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": "attachment; filename=kalshi_trades.csv"})


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=cfg.dash_port)
