"""HQ's web pages, served from its own process (stdlib only): the public home page (/), the live status page (/status and its data, /api), each
product's public page (/p/<slug>, its data at /api/product/<slug>), the design gallery (/design), and GitHub's build
webhook (/hooks/github). The activity dashboard, its login and the log explorer are in hq/activity.py. They only read the board; the webhook only tells
HQ to look at GitHub again.
"""
import hashlib
import hmac
import json
import os
import re
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import activity, gallery, gitops, library, policy, refs


def _subject(hq, kind, rid):
    """(label, title) of what a run or message is about."""
    try:
        if kind == "ticket":
            return f"T-{rid}", hq.board.get(rid)["title"]
        if kind == "product":
            product = hq.board.product(rid)
            return refs.product_ref(product), refs.split_title(product["title"])[0]
    except KeyError:
        pass
    return (kind or "chat"), ""


def _product_name(hq, kind, rid):
    """The product a run is about ('' when it belongs to none)."""
    try:
        if kind == "ticket":
            pid = hq.board.get(rid)["product_id"]
            return refs.split_title(hq.board.product(pid)["title"])[0] if pid else ""
        if kind == "product":
            return refs.split_title(hq.board.product(rid)["title"])[0]
    except KeyError:
        pass
    return ""


def _section(md, name):
    """The text under '## name' in a markdown brief, up to the next heading."""
    m = re.search(r"^##\s+" + name + r"[^\n]*\n(.*?)(?=^##\s|\Z)", md, re.DOTALL | re.MULTILINE | re.IGNORECASE)
    return m.group(1).strip() if m else ""


def _plain(text):
    text = re.sub(r"\[\[?([^\]]*)\]\]?\(([^)]*)\)", r"\1 (\2)", text)   # links keep their words and where they go
    return re.sub(r"[ \t]+", " ", text).strip()


def _blocks(text, limit=6):
    """Paragraphs, bullets and numbered steps of a page section as [{'p': ...}|{'li': [...]}|{'ol': [...]}]; stops
    at any evidence. A paragraph's wrapped lines are one paragraph, and a list carries on across blank lines."""
    out, items, kind, paragraph = [], [], "li", []

    def close_paragraph():
        if paragraph:
            out.append({"p": _plain(" ".join(paragraph))})
            paragraph.clear()

    def close_list():
        nonlocal items
        if items:
            out.append({kind: items})
            items = []

    for raw in text.splitlines():
        line = raw.strip()
        if re.match(r"(#+\s*(?:\*\*)?|\*\*)(evidence|sources?)\b", line, re.IGNORECASE):   # the research is for the crew
            break
        step = re.match(r"\d+[.)]\s+(.*)", line)
        if line.startswith(("- ", "* ")) or step:
            close_paragraph()
            if items and kind != ("ol" if step else "li"):
                close_list()
            kind = "ol" if step else "li"
            items.append(_plain(step.group(1) if step else line[2:]))
        elif not line:
            close_paragraph()                       # a blank line ends a paragraph, not a list
        elif items and not paragraph and raw[:1] in (" ", "\t"):
            items[-1] = _plain(f"{items[-1]} {line}")     # an indented line goes on with the item above it
        elif line.startswith(("|", "#")):
            close_paragraph()
            close_list()
        else:
            close_list()
            paragraph.append(line)
    close_paragraph()
    close_list()
    return out[:limit]


def _mark(hq, prod):
    """The URL of a product's mark (design/brand/mark.svg, served by the design gallery), or None. The file's time
    is in the URL so a redrawn mark shows up straight away."""
    repo = hq.design_repo(prod)
    mark = library.design_dir(repo) / "brand" / "mark.svg" if repo else None
    if not mark or not mark.is_file():
        return None
    return f"/design/{prod['slug']}/brand/mark.svg?v={int(mark.stat().st_mtime)}"


def _release(hq, prod):
    """The product's latest launch (`v2`), or None if it was never launched."""
    repo = hq.design_repo(prod)
    return gitops.latest_release(repo) if repo and (repo / ".git").exists() else None


UNCOUNTED = (policy.REJECTED, policy.PROPOSED)    # dropped, or never approved: not part of the product's progress


def product_page(hq, slug):
    """What a product's public page shows: the problem it solves, how it helps and who it's for (from its
    design/page.md, the public template), progress and its screens."""
    prod = next((product for product in hq.board.products() if product.get("number")
                 and product["state"] != policy.P_REJECTED and product.get("slug") == slug), None)
    if not prod:
        return None
    name, tagline = refs.product_ref(prod), refs.split_title(prod["title"])[1] or ""
    design = library.design_dir(hq.design_repo(prod))
    try:          # the public words: design/page.md, written for strangers (never the brief, which is for the crew)
        page = (design / library.PAGE_FILE).read_text()
    except OSError:
        page = ""
    try:          # and design/guide.md: how to set it up and use it
        guide = (design / library.GUIDE_FILE).read_text()
    except OSError:
        guide = ""
    tickets = [ticket for ticket in hq.board.list(product_id=prod["id"]) if ticket["state"] not in UNCOUNTED]
    screens = []      # the same cards as the design gallery; each opens that screen's slideshow
    for screen in hq.screens_for(prod):
        slides = gallery.screen_slides(screen)
        picture = slides[0][1]                    # screen.png, or the screen itself when it is an SVG
        if not screen["retired"] and (screen["path"] / picture).is_file():
            screens.append({"id": screen["id"], "name": screen["name"], "purpose": screen["purpose"],
                            "status": screen["status"], "views": len(slides),
                            "img": f"/design/{slug}/screens/{screen['dir']}/{picture}",
                            "href": f"/design/{slug}/view/{screen['dir']}"})
    return {"name": name, "slug": slug, "tagline": tagline, "state": prod["state"], "repo": prod.get("github_repo"),
            "problem": _blocks(_section(page, "The problem")), "solution": _blocks(_section(page, "How it helps")),
            "who": _blocks(_section(page, "Who it's for")),
            "setup": _blocks(_section(guide, "Getting started"), limit=8),
            "usage": _blocks(_section(guide, "How to use it"), limit=12),
            "total": len(tickets), "shipped": sum(ticket["state"] == policy.SHIPPED for ticket in tickets),
            "screens": screens,
            "logo": _mark(hq, prod), "release": _release(hq, prod)}


def snapshot(hq):
    now = time.time()
    board = hq.board
    runs = board.runs_since(now - 86400)
    open_runs = [run for run in runs if run["ended"] is None]
    crew = []
    for key, member in hq.cfg["team"].items():
        roles = set(member["roles"])
        mine = [run for run in runs if run["role"] in roles]
        current = next((run for run in reversed(open_runs) if run["role"] in roles), None)
        done = [run for run in mine if run["ended"]]
        last = max(done, key=lambda run: run["ended"]) if done else None     # runs finish out of order
        row = {"name": key.title(), "emoji": member["emoji"], "title": member["title"], "runs": len(mine)}
        if current:
            label, title = _subject(hq, current["subject"], current["subject_id"])
            row["now"] = {"role": current["role"], "label": label, "title": title,
                          "product": _product_name(hq, current["subject"], current["subject_id"]),
                          "secs": int(now - current["started"]), "chat": current["subject"] == "chat"}
        if last:
            label, title = _subject(hq, last["subject"], last["subject_id"])
            row["last"] = {"role": last["role"], "label": label, "title": title, "ok": bool(last["ok"]),
                           "ago": int(now - last["ended"])}
        crew.append(row)
    products = []
    for product in board.products():
        if product["state"] == policy.P_REJECTED or not product.get("number"):     # only products that were approved
            continue
        tickets = [ticket for ticket in board.list(product_id=product["id"]) if ticket["state"] not in UNCOUNTED]
        counts = {}
        for ticket in tickets:
            counts[ticket["state"]] = counts.get(ticket["state"], 0) + 1
        products.append({"name": refs.product_ref(product), "slug": product.get("slug"),
                         "tagline": refs.split_title(product["title"])[1] or "", "repo": product.get("github_repo"),
                         "state": product["state"], "tickets": counts, "total": len(tickets),
                         "shipped": counts.get("shipped", 0), "logo": _mark(hq, product),
                         "release": _release(hq, product)})
    waiting = []
    for ticket in board.list(states=policy.NEEDS_PM):
        waiting.append({"label": f"T-{ticket['id']}", "title": ticket["title"], "state": ticket["state"],
                        "pr": ticket.get("pr_url")})
    for product in board.products():
        if product["state"] in policy.PRODUCT_NEEDS_PM:
            waiting.append({"label": refs.product_ref(product), "title": refs.split_title(product["title"])[1] or "",
                            "state": product["state"], "pr": None})
    open_states = [state for state in policy.STATES if state not in (policy.SHIPPED, policy.REJECTED)]
    tickets = [{"label": f"T-{ticket['id']}", "title": ticket["title"], "state": ticket["state"],
                "claimed_by": ticket.get("claimed_by"), "pr": ticket.get("pr_url")}
               for ticket in board.list(states=open_states)]
    return {"now": now, "crew": crew, "products": products, "waiting": waiting, "tickets": tickets}


PAGE = """<!doctype html><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">
<title>Dunder Mifflin</title>
<style>
:root{--bg:#f6f6f4;--card:#fff;--ink:#1c1c1a;--mute:#6b6b66;--line:#e4e4df;--ok:#1f8a4c;--warn:#b26a00;--bad:#c0392b;--acc:#2f5fd0}
@media(prefers-color-scheme:dark){:root{--bg:#161615;--card:#201f1e;--ink:#ececea;--mute:#9a9a94;--line:#33322f;--ok:#4cc27d;--warn:#e0a040;--bad:#e5695b;--acc:#7da2ff}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.45 system-ui,sans-serif;padding:16px;max-width:1100px;margin:auto}
h1{font-size:20px;margin:0 0 2px}h2{font-size:13px;text-transform:uppercase;letter-spacing:.06em;color:var(--mute);margin:26px 0 8px}
.sub{color:var(--mute);font-size:13px}.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(250px,1fr));gap:10px}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px}
.who{font-weight:600}.role{color:var(--mute);font-weight:400}.busy{border-color:var(--acc)}
.dot{display:inline-block;width:8px;height:8px;border-radius:50%;background:var(--mute);margin-right:6px}.busy .dot{background:var(--acc);animation:p 1.2s infinite}
@keyframes p{50%{opacity:.3}}.mute{color:var(--mute);font-size:13px}.ok{color:var(--ok)}.bad{color:var(--bad)}.warn{color:var(--warn)}
table{width:100%;border-collapse:collapse;background:var(--card);border:1px solid var(--line);border-radius:10px;overflow:hidden}
td{padding:8px 10px;border-top:1px solid var(--line);vertical-align:top}tr:first-child td{border-top:0}td.k{white-space:nowrap;font-weight:600;width:1%}
.pill{font-size:12px;padding:1px 8px;border-radius:99px;border:1px solid var(--line);color:var(--mute);white-space:nowrap}
a{color:var(--acc)}.empty{color:var(--mute);padding:8px 2px}
</style>
<h1>Dunder Mifflin · live</h1><div class=sub id=meta>loading… · <a href="./">home</a></div>
<h2>Crew</h2><div class=grid id=crew></div>
<h2>Waiting on a decision</h2><div id=waiting></div>
<h2>Products</h2><div id=products></div>
<h2>Tickets in flight</h2><div id=tickets></div>
<script>
const E=s=>String(s??"").replace(/[&<>"]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
const dur=s=>s<90?s+"s":s<5400?Math.round(s/60)+" min":s<172800?Math.round(s/3600)+" h":Math.round(s/86400)+" d";
const st=s=>E(s.replace(/_/g," "));
function table(rows,empty){return rows.length?"<table>"+rows.join("")+"</table>":'<div class=empty>'+empty+'</div>'}
async function load(){
 try{const d=await (await fetch("/api",{cache:"no-store"})).json();
 document.getElementById("meta").innerHTML="Updated "+new Date().toLocaleTimeString()+' · <a href="./">home</a>';
 crew.innerHTML=d.crew.map(c=>{const n=c.now,l=c.last;
  const body=n?`<div>${E(n.label)} ${E(n.title)}</div><div class=mute>${n.chat?"chatting":E(n.role)} · ${dur(n.secs)}</div>`
   :`<div class=mute>Idle</div>`+(l?`<div class=mute>Last: ${E(l.label)} ${E(l.title)} <span class=${l.ok?"ok":"bad"}>${l.ok?"ok":"failed"}</span>, ${dur(l.ago)} ago</div>`:"");
  return `<div class="card ${n?"busy":""}"><div class=who><span class=dot></span>${c.emoji} ${E(c.name)} <span class=role>${E(c.title)}</span></div>${body}<div class=mute>${c.runs} runs in the last 24 h</div></div>`}).join("");
 waiting.innerHTML=table(d.waiting.map(w=>`<tr><td class=k>${E(w.label)}</td><td>${E(w.title)}${w.pr?` · <a href="${E(w.pr)}" target=_blank rel=noopener>PR</a>`:""}</td><td><span class=pill>${st(w.state)}</span></td></tr>`),"Nothing is waiting on a decision.");
 products.innerHTML=table(d.products.map(p=>`<tr><td class=k>${E(p.name)}</td><td><span class=pill>${st(p.state)}</span></td><td class=mute>${p.total?p.shipped+" of "+p.total+" tickets shipped":""}</td></tr>`),"No products yet.");
 tickets.innerHTML=table(d.tickets.map(t=>`<tr><td class=k>${E(t.label)}</td><td>${E(t.title)}${t.pr?` · <a href="${E(t.pr)}" target=_blank rel=noopener>PR</a>`:""}</td><td><span class=pill>${st(t.state)}</span></td></tr>`),"No open tickets.");
 }catch(e){meta.textContent="Can't reach HQ: "+e}}
load();setInterval(load,5000);
</script>"""

SITE_DIR = Path(__file__).with_name("site")
SITE_FILE = SITE_DIR / "index.html"             # the public home page
PRODUCT_FILE = SITE_DIR / "product.html"        # the shell every product page shares; it reads /api/product/<slug>
IMAGE_TYPES = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp",
               ".svg": "image/svg+xml"}

DESIGN_TYPES = {".html": "text/html; charset=utf-8", ".png": "image/png", ".jpg": "image/jpeg", ".webp": "image/webp",
                ".svg": "image/svg+xml", ".md": "text/plain; charset=utf-8"}


def raw_design_file(path):
    """Whether a /design path is a file from a product's design folder (agent-written, so it may run nothing), not one
    of the gallery's own pages (made here, with their own scripts)."""
    parts = [part for part in path[len("/design"):].split("/") if part]
    rest = parts[1:]
    return bool(rest) and rest != ["index.html"] and not (len(rest) == 2 and rest[0] == "view")


def design_file(hq, rel):
    """(bytes, content type) for the design gallery, or None. Read-only: the pages are made on the spot and files
    are read from the product repo's design/ folder, nothing else. "dir" means a folder (its index page)."""
    parts = [part for part in rel.split("/") if part]
    rest = parts[1:]
    if parts and rest and rest != ["index.html"] and not (len(rest) == 2 and rest[0] == "view"):
        return _design_folder_file(hq, parts[0], rest)       # a file: no need to read every product's screens
    entries = hq.gallery_entries()
    if not parts or parts == ["index.html"]:
        return gallery.gallery_index(entries).encode(), ("dir" if not parts else DESIGN_TYPES[".html"])
    entry = next((each for each in entries if each["slug"] == parts[0]), None)
    if entry is None:
        return None
    if not rest or rest == ["index.html"]:
        return gallery.gallery_product(entry).encode(), ("dir" if not rest else DESIGN_TYPES[".html"])
    screen = next((each for each in entry["screens"] if each["dir"] == rest[1] and not each["retired"]), None)
    return (gallery.gallery_screen(entry, screen).encode(), DESIGN_TYPES[".html"]) if screen else None   # its slideshow


def _design_folder_file(hq, slug, rest):
    product = next((each for each in hq.board.products()
                    if each.get("slug") == slug and each["state"] != policy.P_REJECTED), None)
    repo = hq.design_repo(product) if product else None
    if not repo or not library.design_dir(repo).is_dir():
        return None
    root = library.design_dir(repo).resolve()
    file = (root / "/".join(rest)).resolve()
    if root not in file.parents or not file.is_file() or file.suffix.lower() not in DESIGN_TYPES:
        return None
    return file.read_bytes(), DESIGN_TYPES[file.suffix.lower()]


def _run_hook(hq, event, payload):
    try:
        hq.github_event(event, payload)
    except Exception as e:  # noqa: BLE001 - a bad payload is logged; the webhook thread must not die loudly  # noqa: BLE001 - a bad webhook payload must never take the site down
        hq.say(f"!! build webhook: {e}")


def make_handler(hq):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"     # keep-alive: the page's images share one connection
        timeout = 60                      # an idle or silent connection (port checks) gives its thread back

        def do_GET(self, head=False):
            path = self.path.split("?")[0].rstrip("/")
            design = False
            if path == "/activity" or path.startswith(("/activity/", "/dashboard")):
                return self._activity(path, head)
            if path == "/design" or path.startswith("/design/"):
                raw = self.path.split("?")[0]
                path = urllib.parse.unquote(path)          # "empty%20state.png" is the file "empty state.png"
                found = design_file(hq, path[len("/design"):])
                if found is None:
                    self.send_error(404)
                    return
                body, ctype = found
                if ctype == "dir" and not raw.endswith("/"):   # relative links in the pages need the slash
                    self.send_response(301)
                    self.send_header("Location", raw + "/")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                ctype = DESIGN_TYPES[".html"] if ctype == "dir" else ctype
                design = True
            elif path.startswith("/img/"):
                image = SITE_DIR / "img" / Path(path[5:]).name       # only files in hq/site/img
                if not image.is_file() or image.suffix.lower() not in IMAGE_TYPES:
                    self.send_error(404)
                    return
                body, ctype = image.read_bytes(), IMAGE_TYPES[image.suffix.lower()]
            elif re.fullmatch(r"/p/[a-z0-9-]+", path):
                if product_page(hq, path[3:]) is None:
                    self.send_error(404)
                    return
                body, ctype = PRODUCT_FILE.read_bytes(), "text/html; charset=utf-8"
            elif re.fullmatch(r"/api/product/[a-z0-9-]+", path):
                data = product_page(hq, path.rsplit("/", 1)[1])
                if data is None:
                    self.send_error(404)
                    return
                body, ctype = json.dumps(data).encode(), "application/json"
            elif path in ("", "/index.html"):
                body, ctype = SITE_FILE.read_bytes(), "text/html; charset=utf-8"
            elif path == "/status":
                body, ctype = PAGE.encode(), "text/html; charset=utf-8"
            elif path == "/api":
                try:
                    body, ctype = json.dumps(snapshot(hq)).encode(), "application/json"
                except Exception as e:  # noqa: BLE001 - the page shows what went wrong instead of going blank
                    body, ctype = json.dumps({"error": repr(e)}).encode(), "application/json"
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "public, max-age=3600" if path.startswith("/img/") else "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "SAMEORIGIN" if design else "DENY")   # the gallery frames mockups
            if design and raw_design_file(path) and ctype in (DESIGN_TYPES[".html"], DESIGN_TYPES[".svg"]):
                # a mockup is agent-written HTML: it may style itself and show data: images, nothing else
                self.send_header("Content-Security-Policy",
                                 "default-src 'none'; style-src 'unsafe-inline'; img-src data:; font-src data:")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            if not head:
                self.wfile.write(body)

        def _activity(self, path, head):
            """The public Grafana dashboard, the operator's login and the log explorer (hq/activity.py)."""
            method = "HEAD" if head else "GET"
            if path == "/activity":                # the old address
                if not activity.public_token(hq):
                    return self.send_error(404)
                return activity.redirect(self, "/dashboard")
            if path == "/dashboard":
                if not activity.public_token(hq):
                    return self.send_error(404)
                return activity.proxy(hq, self, method, activity.private_ok(self.headers), page=True)
            if self.path.split("?")[0] == "/dashboard/logs/":     # its links are relative to /dashboard/logs
                return activity.redirect(self, "/dashboard/logs")
            if path.startswith("/dashboard/logs"):
                return activity.logs(hq, self, path, head)
            if path == "/dashboard/login":
                return activity.login_page(self, head=head)
            if path == "/dashboard/logout":
                return activity.redirect(self, "/dashboard", "dmip=; Path=/; HttpOnly; SameSite=Strict; Max-Age=0")
            private = activity.private_ok(self.headers)
            if path.startswith("/activity/") and activity.activity_allowed(hq, method, self.path.split("?")[0], private):
                return activity.proxy(hq, self, method, private)
            return self.send_error(404)

        def do_POST(self):
            path = self.path.split("?")[0]
            if path == "/hooks/github":
                return self._github_hook()
            if path == "/dashboard/login":
                return activity.login(self)
            private = activity.private_ok(self.headers)
            if path.startswith("/activity/") and activity.activity_allowed(hq, "POST", path, private):
                return activity.proxy(hq, self, "POST", private)
            self.send_error(404)

        def _github_hook(self):
            """GitHub tells HQ a build finished. Only a request signed with GITHUB_WEBHOOK_SECRET is believed."""
            secret = os.environ.get("GITHUB_WEBHOOK_SECRET", "")
            n = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(n) if 0 < n <= 2_000_000 else b""
            if not secret:
                return self.send_error(404)
            want = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
            if not body or not hmac.compare_digest(want, self.headers.get("X-Hub-Signature-256", "")):
                return self.send_error(401)
            event = self.headers.get("X-GitHub-Event", "")
            if event in ("workflow_run", "issue_comment", "pull_request_review", "pull_request_review_comment"):
                try:
                    payload = json.loads(body)
                except ValueError:
                    return self.send_error(400)
                threading.Thread(target=lambda: _run_hook(hq, event, payload), daemon=True, name="ci-hook").start()
            out = b'{"ok":true}'
            self.send_response(202 if event != "ping" else 200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

        def do_HEAD(self):           # health checks (Caddy and friends) often use HEAD
            self.do_GET(head=True)

        def log_message(self, *args):
            pass
    return Handler


class _Server(ThreadingHTTPServer):
    request_queue_size = 128              # the default backlog is 5: a burst of connections would be refused
    daemon_threads = True


def serve(hq, host="127.0.0.1", port=8789):
    """Start the page in a background thread. Returns the server, or None if the port is taken."""
    try:
        server = _Server((host, port), make_handler(hq))
    except OSError as e:
        hq.say(f"Dashboard not started: {e}")
        return None
    threading.Thread(target=server.serve_forever, daemon=True, name="dashboard").start()
    hq.say(f"Dashboard on http://{host}:{port}")
    return server
