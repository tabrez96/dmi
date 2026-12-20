import json
import urllib.error
import urllib.request

from hq import dashboard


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
    for name, html in (("status", dashboard.PAGE),):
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
