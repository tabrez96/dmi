import json
import urllib.error
import urllib.request

from hq import activity, dashboard


def test_snapshot_and_status_page(hq, tmp_path):
    t = hq.board.create("Do a thing")
    rid = hq.board.start_run("ticket", t, "engineer", "claude", "m", tmp_path / "log")
    snap = dashboard.snapshot(hq)
    darryl = next(c for c in snap["crew"] if c["name"] == "Darryl")
    assert darryl["now"]["label"] == f"T-{t}" and darryl["now"]["title"] == "Do a thing"
    assert darryl["now"]["product"] == ""
    hq.board.finish_run(rid, True, 0.5)
    snap = dashboard.snapshot(hq)
    darryl = next(c for c in snap["crew"] if c["name"] == "Darryl")
    assert "now" not in darryl and darryl["last"]["ok"] and "cost_24h" not in snap and "model" not in str(snap["crew"])
    srv = dashboard.serve(hq, "127.0.0.1", 0)
    port = srv.server_address[1]
    try:
        assert b"Live board" in urllib.request.urlopen(f"http://127.0.0.1:{port}/").read()          # the home page
        assert b"Waiting on a decision" in urllib.request.urlopen(f"http://127.0.0.1:{port}/status").read()
        assert urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{port}/status", method="HEAD")).status == 200
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/nothing-here")
            assert False
        except urllib.error.HTTPError as e:
            assert e.code == 404
        assert json.load(urllib.request.urlopen(f"http://127.0.0.1:{port}/api"))["crew"]
    finally:
        srv.shutdown()


def test_page_scripts_are_valid_javascript(tmp_path):
    """A stray quote in the page's script silently blanks the page, so check the syntax."""
    import re
    import shutil
    import subprocess

    import pytest
    node = shutil.which("node")
    if not node:
        pytest.skip("node isn't installed, so the page's script can't be checked")
    for name, html in (("status", dashboard.PAGE), ("product", dashboard.PRODUCT_FILE.read_text()),
                       ("home", dashboard.SITE_FILE.read_text())):
        js = re.search(r"<script>(.*?)</script>", html, re.DOTALL).group(1)
        f = tmp_path / f"{name}.js"
        f.write_text(js)
        r = subprocess.run([node, "--check", str(f)], capture_output=True, text=True, check=False)
        assert r.returncode == 0, f"{name}: {r.stderr}"


def test_design_gallery_is_served_read_only(hq):
    import http.client

    from hq import dashboard
    pid = hq.board.create_product("Nudge: a menu bar app")
    hq.board.update_product(pid, slug="nudge", number=1, state="building")
    shot = hq.products_dir / "nudge" / "design" / "screens" / "S01-x"
    shot.mkdir(parents=True)
    (shot / "screen.html").write_text("<p>mock</p>")
    (shot / "spec.md").write_text("---\nid: S01\nname: X\n---\n")
    (hq.products_dir / "nudge" / ".git").mkdir()
    (hq.products_dir / "nudge" / ".git" / "config").write_text("no")
    (hq.root / "secret.txt").write_text("no")
    srv = dashboard.serve(hq, "127.0.0.1", 0)
    conn = http.client.HTTPConnection("127.0.0.1", srv.server_address[1])

    def get(path):
        conn.request("GET", path)
        r = conn.getresponse()
        return r.status, r.getheader("Content-Security-Policy"), r.getheader("Location"), r.read()
    assert b"Nudge" in get("/design/")[3] and b"nudge/index.html" in get("/design/")[3]
    assert get("/design/nudge")[0] == 301 and get("/design/nudge")[2] == "/design/nudge/"
    assert b"S01" in get("/design/nudge/")[3]
    status, csp, _, body = get("/design/nudge/screens/S01-x/screen.html")
    assert status == 200 and "default-src 'none'" in csp and body == b"<p>mock</p>"
    assert get("/design/nudge/../.git/config")[0] == 404 and get("/design/nudge/.git/config")[0] == 404
    assert get("/design/../secret.txt")[0] == 404 and get("/design/%2e%2e/secret.txt")[0] == 404
    (shot / "states").mkdir()
    (shot / "states" / "empty state.png").write_bytes(b"png")
    (shot / "states" / "logo.SVG").write_text("<svg/>")
    assert get("/design/nudge/screens/S01-x/states/empty%20state.png")[0] == 200     # spaces come encoded
    assert "default-src 'none'" in get("/design/nudge/screens/S01-x/states/logo.SVG")[1]
    assert "default-src 'none'" in get("/design/nudge/screens/S01-x/screen.html%2F")[1]   # an alias of the file
    assert get("/design/nudge/")[1] is None                                       # the gallery's own pages run
    srv.shutdown()


def test_screen_version_changes_with_the_screen_but_not_its_screenshot(tmp_path):
    import subprocess

    from hq import library
    git = lambda *a: subprocess.run(["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@t", *a],
                                    check=True, capture_output=True)
    d = tmp_path / "design" / "screens" / "S01-a"
    d.mkdir(parents=True)
    git("init", "-q")
    (d / "screen.html").write_text("v1")
    git("add", "-A"); git("commit", "-qm", "one")
    v1 = library.screen_version(tmp_path, "design/screens/S01-a")
    (d / "screen.png").write_bytes(b"png")
    git("add", "-A"); git("commit", "-qm", "shot")
    assert library.screen_version(tmp_path, "design/screens/S01-a") == v1
    (d / "screen.html").write_text("v2")
    git("add", "-A"); git("commit", "-qm", "two")
    assert library.screen_version(tmp_path, "design/screens/S01-a") != v1


def test_github_webhook_needs_the_secret_and_a_valid_signature(hq, monkeypatch):
    import hashlib
    import hmac
    import http.client
    import json
    import time

    from hq import dashboard
    seen = []
    monkeypatch.setattr(hq, "github_event", lambda event, payload: seen.append(payload), raising=False)
    srv = dashboard.serve(hq, "127.0.0.1", 0)
    body = json.dumps({"action": "completed", "workflow_run": {"id": 1}}).encode()

    def post(sig=None, event="workflow_run"):
        c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1])
        h = {"X-GitHub-Event": event, "Content-Type": "application/json"}
        if sig:
            h["X-Hub-Signature-256"] = sig
        c.request("POST", "/hooks/github", body=body, headers=h)
        return c.getresponse().status
    good = "sha256=" + hmac.new(b"hook-secret", body, hashlib.sha256).hexdigest()
    try:
        monkeypatch.delenv("GITHUB_WEBHOOK_SECRET", raising=False)
        assert post(good) == 404                       # no secret configured: the route does not exist
        monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", "hook-secret")
        assert post() == 401 and post("sha256=" + "0" * 64) == 401 and not seen
        assert post(good, "ping") == 200 and not seen
        assert post(good) == 202
        for _ in range(50):
            if seen:
                break
            time.sleep(0.05)
        assert seen and seen[0]["workflow_run"]["id"] == 1
    finally:
        srv.shutdown()


def test_progress_counts_only_approved_work(hq):
    from hq import policy
    pid = hq.board.create_product("Pingr: never miss a thing")
    hq.board.update_product(pid, slug="pingr", number=1, state="building")
    for state in (policy.SHIPPED, policy.APPROVED, policy.PROPOSED, policy.REJECTED):
        hq.board.create(state, product_id=pid, state=state)
    product = next(p for p in dashboard.snapshot(hq)["products"] if p["slug"] == "pingr")
    assert (product["shipped"], product["total"]) == (1, 2)
    assert (dashboard.product_page(hq, "pingr")["shipped"], dashboard.product_page(hq, "pingr")["total"]) == (1, 2)


def test_a_product_page_shows_its_public_page_never_the_brief(hq):
    p = hq.board.create_product("Pingr: never miss a thing")
    hq.board.update_product(p, slug="pingr", number=1, state="building")
    lib = hq.products_dir / "pingr" / "design"
    (lib / "screens" / "S01-home").mkdir(parents=True)
    (lib / "screens" / "S01-home" / "screen.png").write_bytes(b"x")
    (lib / "brief.md").write_text("# Pingr\n\n## Problem\nThe owner and friends miss things.\n\n## Users & buyer\n- Buyer: nobody\n")
    assert dashboard.product_page(hq, "pingr")["problem"] == []          # no page.md yet: nothing, not the brief
    (lib / "page.md").write_text("# Pingr\n\n## The problem\nPeople **miss** things.\n- one\n\n**Evidence**: secret research\n\n"
                                 "## How it helps\nIt pings you.\n\n## Who it's for\n- Busy people\n")
    page = dashboard.product_page(hq, "pingr")
    assert page["solution"] == [{"p": "It pings you."}] and "owner" not in json.dumps(page)
    assert page["logo"] is None
    (lib / "brand").mkdir()
    (lib / "brand" / "mark.svg").write_text("<svg/>")
    assert dashboard.product_page(hq, "pingr")["logo"].startswith("/design/pingr/brand/mark.svg?v=")
    assert dashboard.snapshot(hq)["products"][0]["logo"] == dashboard.product_page(hq, "pingr")["logo"]
    assert page["problem"] == [{"p": "People **miss** things."}, {"li": ["one"]}]
    assert page["who"] == [{"li": ["Busy people"]}] and page["screens"][0]["name"] == "Home"
    assert "secret" not in json.dumps(page)


def test_a_product_page_shows_its_setup_and_how_to_steps(hq):
    p = hq.board.create_product("Pingr: never miss a thing")
    hq.board.update_product(p, slug="pingr", number=1, state="building")
    lib = hq.products_dir / "pingr" / "design"
    lib.mkdir(parents=True)
    (lib / "guide.md").write_text("# Pingr: guide\n\n## Getting started\n1. Open pingr.app (S01).\n2. Sign in.\n\n"
                                 "## How to use it\n**Set a reminder**\n1. Tap New (S02).\n- Tip: snooze it.\n")
    page = dashboard.product_page(hq, "pingr")
    assert page["setup"] == [{"ol": ["Open pingr.app (S01).", "Sign in."]}]
    assert page["usage"] == [{"p": "**Set a reminder**"}, {"ol": ["Tap New (S02)."]}, {"li": ["Tip: snooze it."]}]
    assert dashboard.product_page(hq, "nope") is None
    srv = dashboard.serve(hq, "127.0.0.1", 0)
    port = srv.server_address[1]
    try:
        assert b"/api/product/" in urllib.request.urlopen(f"http://127.0.0.1:{port}/p/pingr").read()
        assert json.load(urllib.request.urlopen(f"http://127.0.0.1:{port}/api/product/pingr"))["name"] == "Pingr"
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/p/nope")
            assert False
        except urllib.error.HTTPError as e:
            assert e.code == 404
    finally:
        srv.shutdown()


def test_page_text_keeps_link_targets_and_drops_research_headings():
    blocks = dashboard._blocks("Install from [the App Store](https://apps.apple.com/x).\n### Evidence\nResearch notes\n")
    assert blocks == [{"p": "Install from the App Store (https://apps.apple.com/x)."}]


def test_page_text_keeps_steps_and_paragraphs_whole():
    assert dashboard._blocks("1. Download.\n\n2. Sign in.\n\n3. Set up.") == [{"ol": ["Download.", "Sign in.", "Set up."]}]
    assert dashboard._blocks("One\nparagraph\nover\nmany\nlines\nof\ntext.") == [{"p": "One paragraph over many lines of text."}]
    assert dashboard._blocks("Public.\n### **Sources**\nPrivate notes") == [{"p": "Public."}]


def test_a_wrapped_step_stays_one_step():
    assert dashboard._blocks("1. Download from\n   https://example.com.\n2. Sign in.") == [
        {"ol": ["Download from https://example.com.", "Sign in."]}]


def test_activity_proxy_only_allows_the_public_dashboard(hq):
    import json
    (hq.state_dir / "obs").mkdir(parents=True, exist_ok=True)
    (hq.state_dir / "obs" / "public.json").write_text(json.dumps({"token": "abc123"}))
    ok = activity.activity_allowed
    pub = "/activity/public-dashboards/abc123"
    assert ok(hq, "GET", pub) and ok(hq, "GET", "/activity/public/build/app.js")
    assert ok(hq, "POST", "/activity/api/public/dashboards/abc123/panels/5/query")
    assert not ok(hq, "GET", "/activity/public-dashboards/other")               # another token
    for path in ("/activity/login", "/activity/explore", "/activity/d/dmi-private/x", "/activity/api/datasources",
                 "/activity/api/dashboards/home", "/activity/api/health", "/activity/../login", "/activity/public/../login"):
        assert not ok(hq, "GET", path), path
    assert not ok(hq, "POST", "/activity/api/ds/query") and not ok(hq, "POST", pub)
    (hq.state_dir / "obs" / "public.json").unlink()
    assert not ok(hq, "GET", pub)                                                # nothing shared yet


def test_logs_card_unlocks_after_login_on_the_lan(hq, monkeypatch):
    import http.client
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    class FakeGrafana(BaseHTTPRequestHandler):      # a dashboard with the locked card (98), spend (91) and logs (99)
        def _answer(self):
            panels = [{"id": 1, "title": "Runs"}, {"id": 98, "title": "locked"}, {"id": 91, "title": "spend"}, {"id": 99, "title": "logs"}]
            body = json.dumps({"dashboard": {"panels": panels}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        do_GET = do_POST = _answer
        def log_message(self, *a): pass
    fake = HTTPServer(("127.0.0.1", 0), FakeGrafana)
    threading.Thread(target=fake.serve_forever, daemon=True).start()
    hq.cfg.setdefault("observability", {})["grafana"] = f"http://127.0.0.1:{fake.server_address[1]}"
    monkeypatch.setenv("GRAFANA_ADMIN_PASSWORD", "s3cret-long-enough")
    monkeypatch.delenv("DMI_PRIVATE_PASSWORD", raising=False)
    activity.FAILURES.clear()
    (hq.state_dir / "obs").mkdir(parents=True, exist_ok=True)
    (hq.state_dir / "obs" / "public.json").write_text('{"token": "PUB"}')
    srv = dashboard.serve(hq, "127.0.0.1", 0)
    conn = http.client.HTTPConnection("127.0.0.1", srv.server_address[1])

    def req(path, method="GET", body=None, **headers):
        conn.request(method, path, body=body, headers=headers)
        r = conn.getresponse()
        return r.status, r.getheader("Location"), r.getheader("Set-Cookie"), r.read()
    login = lambda pw, **h: req("/dashboard/login", "POST", f"password={pw}",
                                **{"Content-Type": "application/x-www-form-urlencoded", **h})
    ids = lambda body: [p["id"] for p in json.loads(body)["dashboard"]["panels"]]
    data = "/activity/api/public/dashboards/PUB"
    try:
        status, _, _, page = req("/dashboard")      # the dashboard itself at /dashboard: no redirect to Grafana's path
        assert status == 200 and b"replaceState" in page and b"/activity/public-dashboards/PUB" in page
        assert b"/dashboard/logs" not in page             # nobody sees the log explorer link until they log in
        assert req("/activity")[:2] == (302, "/dashboard")
        # everyone: the locked card instead of the logs, and no way to query them
        assert ids(req(data)[3]) == [1, 98]
        assert req(data + "/panels/1/query", "POST")[0] == 200
        assert req(data + "/panels/99/query", "POST")[0] == 404 and req(data + "/panels/91/query", "POST")[0] == 404
        assert req(data + "/panels/99/query", "POST", Cookie="dmip=guess")[0] == 404
        # the login page, a wrong password, then the right one
        status, _, _, page = req("/dashboard/login")
        assert status == 200 and b'type="password"' in page
        status, _, cookie, page = login("nope")
        assert status == 200 and cookie is None and b"Wrong password" in page
        status, loc, cookie, _ = login("s3cret-long-enough")
        assert status == 302 and loc == "/dashboard" and "HttpOnly" in cookie
        cookie = cookie.split(";")[0]
        assert ids(req(data, Cookie=cookie)[3]) == [1, 91, 99]        # spend and logs replace the card
        assert b"/dashboard/logs" in req("/dashboard", Cookie=cookie)[3]    # the log explorer link, for the operator only
        assert req(data + "/panels/99/query", "POST", Cookie=cookie)[0] == 200 and req(data + "/panels/91/query", "POST", Cookie=cookie)[0] == 200
        assert req("/dashboard/logout")[2].startswith("dmip=;")
        # through the Cloudflare tunnel the same login works, and the cookie is Secure
        tun = {"Cf-Connecting-Ip": "1.2.3.4", "X-Forwarded-Proto": "https"}
        status, _, got, _ = login("nope", **tun)
        assert status == 200 and got is None
        status, _, got, _ = login("s3cret-long-enough", **tun)
        assert status == 302 and "Secure" in got
        assert ids(req(data, Cookie=got.split(";")[0], **tun)[3]) == [1, 91, 99]
        assert ids(req(data, Cookie="dmip=guess", **tun)[3]) == [1, 98]
        # five wrong passwords lock the address out, even for the right one
        for _ in range(5):
            login("nope")
        status, _, got, page = login("s3cret-long-enough")
        assert got is None and b"Too many tries" in page
        # no password configured: nothing to log in with
        activity.FAILURES.clear()
        monkeypatch.delenv("GRAFANA_ADMIN_PASSWORD")
        assert b'type="password"' not in req("/dashboard/login")[3]
        assert login("s3cret-long-enough")[2] is None
    finally:
        srv.shutdown()
        fake.shutdown()


def test_log_explorer_needs_the_login(hq, monkeypatch):
    import http.client
    monkeypatch.setenv("DMI_PRIVATE_PASSWORD", "a-long-enough-password")
    hq.cfg.setdefault("observability", {})["victorialogs"] = ""
    srv = dashboard.serve(hq, "127.0.0.1", 0)
    conn = http.client.HTTPConnection("127.0.0.1", srv.server_address[1])
    cookie = f"dmip={activity.cookie_value('a-long-enough-password')}"
    for path in ("/dashboard/logs", "/dashboard/logs/data", "/dashboard/logs/hist"):
        conn.request("GET", path)
        r = conn.getresponse()
        r.read()
        assert r.status == 302 and r.getheader("Location") == "/dashboard/login"
    conn.request("GET", "/dashboard/logs", headers={"Cookie": cookie})
    r = conn.getresponse()
    assert r.status == 200 and b"Log explorer" in r.read()
    conn.request("GET", "/dashboard/logs/data?range=1h", headers={"Cookie": cookie})
    r = conn.getresponse()
    assert r.status == 200 and b"the activity log is not switched on" in r.read()   # no log store in the test config
    srv.shutdown()


def test_operator_panels_are_hidden_inside_rows_too():
    panels = [{"id": 1}, {"id": 5, "type": "row", "panels": [{"id": 2}, {"id": 91}]}, {"id": 98}]
    assert activity._visible(panels, private=False) == [{"id": 1}, {"id": 5, "type": "row", "panels": [{"id": 2}]}, {"id": 98}]
    assert activity._visible(panels, private=True) == [{"id": 1}, {"id": 5, "type": "row", "panels": [{"id": 2}, {"id": 91}]}]


def test_an_odd_cookie_doesnt_break_the_login_check(monkeypatch):
    monkeypatch.setenv("DMI_PRIVATE_PASSWORD", "a-long-enough-password")
    good = f"dmip={activity.cookie_value('a-long-enough-password')}"
    assert activity.private_ok({"Cookie": f"other=caf\u00e9; {good}"})
    assert not activity.private_ok({"Cookie": "dmip=caf\u00e9"})
