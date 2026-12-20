"""The activity pages behind HQ's site: the public Grafana dashboard at /dashboard (proxied, so Grafana itself is
never exposed), the operator's login, and the log explorer it unlocks.

Everyone sees the public dashboard with a locked card in place of the operator-only panels (spend breakdowns, logs).
The operator logs in with DMI_PRIVATE_PASSWORD (or GRAFANA_ADMIN_PASSWORD) and gets a cookie that shows those panels
and the log explorer. A password shorter than MIN_PASSWORD switches the login off: it is reachable from the internet.
"""
import hashlib
import hmac
import http.client
import json
import os
import threading
import time
from urllib.parse import parse_qs, parse_qsl, unquote, urlsplit

from . import logview

PUBLIC_DASH = "/activity/public-dashboards/"
MIN_PASSWORD = 12      # the login is reachable from the internet, so a short password switches it off
TRIES_PER_VISITOR = 5  # wrong passwords per visitor per ten minutes
GLOBAL_TRIES = 25      # wrong passwords, from anyone, per ten minutes
LOCK_PANEL = 98        # the locked card everyone else sees ...
GATED_FROM = 90        # ... in place of the operator-only panels: every panel with an id from here up
FAILURES = {}          # visitor -> times of recent wrong passwords
FAILURES_LOCK = threading.Lock()     # requests are served on many threads
LOCAL = ("127.0.0.1", "::1")         # cloudflared runs on this machine; only it may say who the visitor is

LOGIN_PAGE = """<!doctype html><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">
<title>Log in</title><body style="margin:0;min-height:100vh;display:grid;place-items:center;background:#0d0d10;color:#eee;font:16px system-ui">
<div style="width:min(340px,90vw)"><h1 style="font-size:22px;margin:0 0 6px">Log in</h1>
<p style="opacity:.7;margin:0 0 18px">{message}</p>{form}<p style="margin-top:22px"><a href="/dashboard" style="color:#f5a524">Back to the dashboard</a></p></div>
<style>form{{display:flex;gap:8px}}input{{flex:1;padding:10px;border-radius:8px;border:1px solid #444;background:#17171c;color:#eee}}
button{{padding:10px 16px;border-radius:8px;border:0;background:#f5a524;color:#111;font-weight:600;cursor:pointer}}</style>"""

LOGS_LINK = ("<style>#dmi-logs{position:fixed;right:16px;bottom:16px;z-index:9999;padding:9px 16px;border-radius:99px;"
             "background:#f5a524;color:#111;font:600 14px system-ui,sans-serif;text-decoration:none;"
             "box-shadow:0 6px 24px rgba(0,0,0,.5)}</style>"
             "<script>addEventListener('DOMContentLoaded',function(){var a=document.createElement('a');a.id='dmi-logs';"
             "a.href='/dashboard/logs';a.target='_top';a.textContent='Log explorer →';document.body.appendChild(a)})</script>")


def public_token(hq):
    """The token of the dashboard shared publicly (deploy/obs writes it), or None while nothing is shared."""
    try:
        return json.loads((hq.state_dir / "obs" / "public.json").read_text())["token"]
    except (OSError, ValueError, KeyError):
        return None


def password():
    return os.environ.get("DMI_PRIVATE_PASSWORD") or os.environ.get("GRAFANA_ADMIN_PASSWORD")


def login_enabled():
    return bool(password()) and len(password()) >= MIN_PASSWORD


def cookie_value(secret):
    return hmac.new(secret.encode(), b"dmi-private", hashlib.sha256).hexdigest()


def private_ok(headers):
    """The operator's pages need the cookie /dashboard/login sets after the password, on the LAN or through the tunnel."""
    if not login_enabled():
        return False
    wanted = cookie_value(password()).encode()
    for cookie in (headers.get("Cookie") or "").replace(" ", "").split(";"):
        name, _, value = cookie.partition("=")
        if name == "dmip" and value.isascii() and hmac.compare_digest(value.encode(), wanted):   # others are skipped
            return True
    return False


def operator_only(panel_id):
    return panel_id >= GATED_FROM and panel_id != LOCK_PANEL


def activity_allowed(hq, method, path, private=False):
    """What the public may reach on Grafana: the one public dashboard, its static files and its data queries.
    Never the login, the API, Explore or another dashboard. The operator-only panels' queries need private=True
    (already checked by private_ok); proxy also removes those panels from the dashboard for everyone else."""
    token = public_token(hq)
    if not token:
        return False
    flat = unquote(unquote(path))                 # no tricks: dot segments, encoded slashes, backslashes
    if ".." in flat.split("/") or "\\" in flat or "//" in flat or "%" in flat or "\x00" in flat:
        return False
    if method in ("GET", "HEAD"):
        return (path in (PUBLIC_DASH + token, "/activity/api/frontend/settings")
                or path.startswith(("/activity/public/", f"/activity/api/public/dashboards/{token}")))
    prefix = f"/activity/api/public/dashboards/{token}/panels/"
    if method != "POST" or not path.startswith(prefix):
        return False
    panel = path[len(prefix):].split("/")[0]
    return private or not (panel.isdigit() and operator_only(int(panel)))


def _address_script(token):
    """Grafana's page routes on its own path, so it boots on that path; once loaded the address bar goes back to
    /dashboard (and stays there when Grafana updates the time range)."""
    return ("<script>(function(){var L=" + json.dumps(PUBLIC_DASH + token) + ",D='/dashboard',h=history,"
            "s=location.search+location.hash;"
            "h.replaceState(h.state,'',L+s);function back(u){return typeof u==='string'&&u.split('?')[0]===L?D+u.slice(L.length):u}"
            "function fix(){if(location.pathname===L)h.replaceState(h.state,'',D+location.search+location.hash);"
            "['pushState','replaceState'].forEach(function(m){var o=h[m];h[m]=function(a,b,u){return o.call(h,a,b,back(u))}})}"
            "addEventListener('load',function(){setTimeout(fix,400)})})()</script>")


def proxy(hq, handler, method, private=False, page=False):
    """Forward an allowed request to Grafana and relay the answer (cookies stripped both ways).
    page=True serves the public dashboard's page itself, whatever address it was asked at (/dashboard)."""
    target = urlsplit((hq.cfg.get("observability") or {}).get("grafana", "http://127.0.0.1:3000"))
    body = None
    if method == "POST":
        length = body_length(handler)
        if length > 100_000:
            handler.close_connection = True     # the body stays unread: never reuse this connection
            handler.send_error(413)
            return
        body = handler.rfile.read(length)
    forwarded = {name: value for name, value in handler.headers.items() if name.lower() in
                 ("accept", "accept-language", "accept-encoding", "content-type", "user-agent")}
    token = public_token(hq)
    upstream = PUBLIC_DASH + token if page else handler.path
    strip = handler.path.split("?")[0] == f"/activity/api/public/dashboards/{token}"
    if strip or page:                           # this answer is rewritten, so it must not arrive compressed
        forwarded = {name: value for name, value in forwarded.items() if name.lower() != "accept-encoding"}
        forwarded["Accept-Encoding"] = "identity"
    connection = http.client.HTTPConnection(target.hostname, target.port or 80, timeout=30)
    try:
        # a HEAD of a rewritten page is answered from the GET, so its length matches; the body is never sent
        upstream_method = "GET" if method == "HEAD" and (strip or page) else method
        connection.request(upstream_method, upstream, body=body, headers=forwarded)
        response = connection.getresponse()
        data = response.read()
    except (OSError, http.client.HTTPException):
        handler.send_error(502)
        return
    finally:
        connection.close()
    if strip and response.status == 200:
        try:
            doc = json.loads(data)
            # logged in: the operator-only panels, no card; everyone else: the card, no operator-only panels
            doc["dashboard"]["panels"] = _visible(doc["dashboard"].get("panels", []), private)
            data = json.dumps(doc).encode()
        except (ValueError, KeyError, TypeError):
            handler.send_error(502)             # never pass the log panel on if it can't be taken out
            return
    if page and response.status == 200:
        html = data.decode("utf-8", "replace")
        start = html.lower().find("<head>")
        start = 0 if start < 0 else start + len("<head>")
        data = (html[:start] + _address_script(token) + (LOGS_LINK if private else "") + html[start:]).encode()
    handler.send_response(response.status)
    for name, value in response.getheaders():
        if name.lower() in ("content-type", "content-encoding", "cache-control", "etag", "last-modified", "vary"):
            if (strip or page) and name.lower() in ("etag", "last-modified", "content-encoding"):
                continue
            handler.send_header(name, value)
    if strip or page:
        handler.send_header("Cache-Control", "no-store")
    # a plain HEAD has no body to measure: pass on the length Grafana gave
    length = response.getheader("Content-Length") if method == "HEAD" and not (strip or page) else str(len(data))
    if length is not None:
        handler.send_header("Content-Length", length)
    handler.send_header("X-Content-Type-Options", "nosniff")
    handler.send_header("Referrer-Policy", "no-referrer")
    handler.end_headers()
    if method != "HEAD":
        handler.wfile.write(data)


def body_length(handler):
    """The request's Content-Length, never negative (a bad one reads as empty)."""
    try:
        return max(0, int(handler.headers.get("Content-Length") or 0))
    except ValueError:
        return 0


def _visible(panels, private):
    """The panels this visitor may see, rows' own (collapsed) panels included."""
    kept = []
    for panel in panels:
        if panel.get("id") == LOCK_PANEL if private else operator_only(panel.get("id", 0)):
            continue
        if isinstance(panel.get("panels"), list):
            panel = {**panel, "panels": _visible(panel["panels"], private)}
        kept.append(panel)
    return kept


def redirect(handler, location, cookie=None):
    handler.send_response(302)
    if cookie:
        handler.send_header("Set-Cookie", cookie)
    handler.send_header("Location", location)
    handler.send_header("Content-Length", "0")
    handler.end_headers()


def _send(handler, body, ctype, head=False):
    handler.send_response(200)
    handler.send_header("Content-Type", ctype)
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("X-Frame-Options", "DENY")
    handler.send_header("X-Content-Type-Options", "nosniff")
    handler.send_header("Referrer-Policy", "no-referrer")
    handler.end_headers()
    if not head:
        handler.wfile.write(body)


def logs(hq, handler, path, head=False):
    """The log explorer: the operator's page and its data, only with the login cookie."""
    if not private_ok(handler.headers):
        return redirect(handler, "/dashboard/login")
    params = dict(parse_qsl(urlsplit(handler.path).query))
    base = (hq.cfg.get("observability") or {}).get("victorialogs", "")
    as_json = "application/json"
    try:
        if path == "/dashboard/logs":
            body, ctype = logview.page().encode(), "text/html; charset=utf-8"
        elif not base:
            body, ctype = json.dumps({"error": "the activity log is not switched on (observability.victorialogs)"}).encode(), as_json
        elif path == "/dashboard/logs/data":
            limit = max(1, min(int(params.get("limit") or 300), logview.MAX_ROWS))
            body = json.dumps({"rows": logview.rows(base, params, resolve=hq.board.resolve_ref), "limit": limit}).encode()
            ctype = as_json
        elif path == "/dashboard/logs/hist":
            body, ctype = json.dumps(logview.histogram(base, params, resolve=hq.board.resolve_ref)).encode(), as_json
        elif path == "/dashboard/logs/options":
            body, ctype = json.dumps(logview.options(base, params)).encode(), as_json
        else:
            return handler.send_error(404)
    except Exception as e:  # noqa: BLE001 - the log store is down or the query was bad: say so on the page
        body = json.dumps({"error": f"couldn't read the log: {e!r}", "rows": [], "times": [], "series": {}}).encode()
        ctype = as_json
    _send(handler, body, ctype, head)


def login_page(handler, message="", head=False):
    if not login_enabled():
        message, form = f"Logging in is switched off (set a password of at least {MIN_PASSWORD} characters).", ""
    else:
        form = ('<form method="post" action="/dashboard/login"><input type="password" name="password" '
                'placeholder="Password" autofocus required><button>Log in</button></form>')
    _send(handler, LOGIN_PAGE.format(message=message, form=form).encode(), "text/html; charset=utf-8", head)


def login(handler):
    length = body_length(handler)
    if length > 2000:                          # no password is that long; the rest stays unread, so close after
        handler.close_connection = True
    raw = handler.rfile.read(min(length, 2000)).decode(errors="replace")
    if not login_enabled():
        return login_page(handler)
    # through the tunnel every request comes from cloudflared on this machine, so the visitor is in its header;
    # anyone else is who they connect from (a LAN client can't pass for someone else)
    address = handler.client_address[0]
    from_here = address in LOCAL or address == handler.connection.getsockname()[0]   # this machine, by any address
    visitor = (handler.headers.get("Cf-Connecting-Ip") or address) if from_here else address
    given = (parse_qs(raw).get("password") or [""])[0]
    with FAILURES_LOCK:                       # the check and the count of a wrong try are one step
        now = time.time()
        for key in list(FAILURES):
            FAILURES[key] = [when for when in FAILURES[key] if now - when < 600]
            if not FAILURES[key]:
                del FAILURES[key]
        mine = FAILURES.get(visitor, [])
        blocked = len(mine) >= TRIES_PER_VISITOR or sum(len(times) for times in FAILURES.values()) >= GLOBAL_TRIES
        right = not blocked and hmac.compare_digest(given.encode(), password().encode())
        if not blocked and not right:
            FAILURES[visitor] = [*mine, now]
        elif right:
            FAILURES.pop(visitor, None)
    if blocked:
        return login_page(handler, "Too many tries. Wait ten minutes.")
    if not right:
        return login_page(handler, "Wrong password.")
    secure = "; Secure" if "https" in (handler.headers.get("X-Forwarded-Proto", "") + handler.headers.get("Cf-Visitor", "")) else ""
    redirect(handler, "/dashboard",
             f"dmip={cookie_value(password())}; Path=/; HttpOnly; SameSite=Strict; Max-Age=2592000{secure}")
