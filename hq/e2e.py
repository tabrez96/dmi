"""The tester's end-to-end runs. After work merges to a product's `develop`, HQ deploys it to the product's test
instance (see deploy.py) and the tester uses the running app in a browser: the tickets that shipped since the last
run, then the core journeys. What is broken comes back as proposed tickets for the owner to approve.

A product takes part once the deploy registry has a test instance for it (`test_of: <slug>`). Each instance's
`e2e.json` records the version last tested, so develop is tested once per change. The owner can also ask the tester
in chat ("@Creed test the employee side"), or with `/test`: a run starts at the next tick, with what they asked for.

A first launch (v1) waits for a run on what develop is then: the launch question comes with the tester's report.
"""

import json
import re
import shutil
import time
from difflib import SequenceMatcher
from pathlib import Path

from . import deploy, gitops, policy, prompts, refs, team

ROLE = "tester"
MAX_TICKETS = 8          # the shipped tickets a run checks; older ones are covered by the smoke test
MAX_BUGS = 5
KNOWN_TICKETS = 60         # the product's newest tickets the tester sees, so it doesn't file what is already known
MAX_ATTACHMENTS = 4
LAUNCH_REQUEST = ("Before the first launch (v1): test the whole product end to end, every core journey, as each kind of "
                  "user, on a phone-sized and a desktop-sized window.")


class TestRuns:
    """Mixed into HQ: the e2e part of the tick, and the tester's turn."""

    def _tests_asked(self):
        """{product id: what the owner asked the run to cover ("" for everything)}"""
        return self.__dict__.setdefault("_e2e_asked", {})

    def ask_for_test(self, pid, request=""):
        """A run on the product's test instance at the next tick, even if develop hasn't moved. -> what happens, in a
        sentence for the owner."""
        product = self.board.product(pid)
        if ROLE not in self.cfg["roles"]:
            raise ValueError("there is no tester in the crew (`roles.tester` in the config)")
        if not product.get("slug") or not deploy.test_instance(self.cfg, product["slug"]):
            raise ValueError(f"{refs.product_ref(product)} has no test server yet")
        asked = self._tests_asked()
        asked[pid] = "\n".join(part for part in (asked.get(pid, ""), request.strip()) if part)
        if self._test_running(pid):
            return "A test run is going on now; yours starts as soon as it ends."
        return "The test run starts now; the report comes to the product's channel."

    def _test_running(self, pid):
        with self._flight_lock:
            return ("test_turn", ROLE, pid) in self._inflight

    def test_status(self, product):
        """For the tester's chat: the product's test server, its last run, and whether one is going on now."""
        found = product.get("slug") and deploy.test_instance(self.cfg, product["slug"])
        if not found:
            return f"{product['title']} has no test server."
        last = self._last_test(found[0])
        head = self._develop_head(product) or "unknown"
        lines = [f"{product['title']}: test server https://{found[1]['hostname']}, develop at {head}."]
        if last:
            lines.append(f"Last run: {last.get('verdict')} on {last.get('version')}, "
                         f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(last.get('at', 0)))}.")
        if self._test_running(product["id"]):
            lines.append("A test run is going on right now.")
        return " ".join(lines)

    def _last_test(self, name):
        try:
            return json.loads((deploy.app_dir(self.cfg, name) / "e2e.json").read_text())
        except (OSError, ValueError):
            return {}

    def _save_test(self, name, **record):
        if "covered" not in record:        # a run that didn't finish: the tickets since the last one are still to check
            last = self._last_test(name)
            record["covered"] = last.get("covered", last.get("at", 0))
        try:
            (deploy.app_dir(self.cfg, name) / "e2e.json").write_text(json.dumps({**record, "at": time.time()}))
        except OSError as e:          # only the record is lost: never a failure of the product
            self.say(f"!! {name}: couldn't save the test record: {e!r}")

    def _develop_head(self, product):
        repo = self.products_dir / product["slug"]
        if not (repo / ".git").exists():
            return ""
        return gitops.git(repo, "rev-parse", "--short", "develop", check=False).stdout.strip()

    def _test_due(self, product):
        if ROLE not in self.cfg["roles"] or not product.get("slug") or self._is_paused(product["id"]):
            return False
        found = deploy.test_instance(self.cfg, product["slug"])
        if not found:
            return False
        if product["id"] in self._tests_asked():
            return True
        head, last = self._develop_head(product), self._last_test(found[0])
        if not head or head == last.get("version"):
            return False
        every = self.cfg["roles"][ROLE].get("test_every_hours", 0)     # 0: after every merge
        return time.time() - last.get("at", 0) >= every * 3600

    def _due_tests(self):
        if ROLE not in self.cfg["roles"] or self._claude_paused(ROLE) or self._waiting_for_runs(ROLE):
            return []
        return [(self.test_turn, ROLE, product["id"])
                for product in self.board.products(list(policy.BUILT_STATES)) if self._test_due(product)]

    def test_turn(self, role, pid):
        """Deploy develop to the test instance, then the tester's run on it. Never raises: a broken test run must
        not count against the product the way a failed design turn does."""
        product = self.board.product(pid)
        found = deploy.test_instance(self.cfg, product["slug"])
        if not found or self._over_budget(role) or self._is_paused(pid):
            return                       # paused after it was queued: what was asked waits for /resume
        request = self._tests_asked().pop(pid, "") or (LAUNCH_REQUEST if self.needs_launch_test(product) else "")
        name, entry = found
        try:
            self._test_run(role, product, name, entry, request)
        except Exception as e:  # noqa: BLE001 - one bad test run must not kill HQ
            self.say(f"!! {refs.product_ref(product)} test run: {e!r}")
            self._save_test(name, version=self._develop_head(product), verdict="error")
            self.board.post("product", pid, "hq", f"The test run on {entry['hostname']} broke ({e}). It runs again "
                            "when develop changes, or when you ask for one.", kind="status")
        self._launch_after_test(pid, name)

    def _test_run(self, role, product, name, entry, request=""):
        pid, last, started = product["id"], self._last_test(name), time.time()
        try:
            version = deploy.deploy(self.cfg, name, entry, self.products_dir / product["slug"])
        except (deploy.DeployError, gitops.GitError) as e:
            self._save_test(name, version=self._develop_head(product), verdict="deploy_failed")
            return self.board.post("product", pid, "hq", f"I couldn't put develop on the test server "
                                   f"({entry['hostname']}), so nothing was tested: {e}", recipient="pm",
                                   kind="escalation")
        shipped = sorted(self.board.list([policy.SHIPPED], product_id=pid), key=lambda ticket: ticket["updated_at"])
        # since the last run started: a ticket that shipped during that run wasn't in what it tested
        tickets = [ticket for ticket in shipped if ticket["updated_at"] > last.get("covered", last.get("at", 0))][-MAX_TICKETS:]
        cwd = self.workdir / f"E2E-{product['slug']}"
        shutil.rmtree(cwd / ".dmi", ignore_errors=True)
        (cwd / ".dmi" / "e2e").mkdir(parents=True)
        try:                     # the sign-ins are written while the prompt is built: removed whatever happens next
            system, prompt = prompts.build(self.root, role, product=product, identity=team.identity(self.cfg, role),
                                           extra=self._test_extra(cwd, name, entry, version, tickets, request, pid))
            rc = {**self.cfg["roles"][role], "sites": [entry["hostname"]]}
            self.say(f"{refs.product_ref(product)} -> {role} on {entry['hostname']} ({version})")
            self._notify(role, f"testing {product['title'][:40]} on {entry['hostname']}")
            result = self._invoke(role, system, prompt, cwd, "product", product, rc=rc)
        finally:
            self._notify(role, None)
            for secret in ("sign-in.json", "api-token.json"):
                try:
                    (cwd / ".dmi" / secret).unlink(missing_ok=True)
                except OSError as e:     # still report the run; say what was left behind
                    self.say(f"!! {refs.product_ref(product)}: couldn't remove .dmi/{secret}: {e!r}")
        if result is None:
            self._save_test(name, version=version, verdict="no_result")
            return self.board.post("product", pid, "hq", f"The test run on {entry['hostname']} ended without a "
                                   "result. It runs again when develop changes, or when you ask for one.", kind="status")
        filed = self._report_test(role, product, cwd, result, version)
        verdict = "pass" if result.get("verdict") == "pass" else "fail"         # as posted in the channel
        self._save_test(name, version=version, verdict=verdict, bugs=filed, covered=started)

    def _test_extra(self, cwd, name, entry, version, tickets, request="", pid=None):
        lines = ["## Mode: end-to-end test", f"Test instance: https://{entry['hostname']} (develop at {version}).",
                 "Reach it only through the gate proxy in $HTTPS_PROXY; nothing else is reachable."]
        sign_ins, api = deploy.logins(self.cfg, name, entry), deploy.api_token(self.cfg, name, entry)
        if api:
            (cwd / ".dmi" / "api-token.json").write_text(json.dumps({"header": api["header"], "value": api["value"]}))
            lines.append(f"This instance is an API only: its users reach it through {api['client']}, which you can't "
                         "run. Test the API itself with HTTP requests (curl or Node's fetch through the gate proxy), "
                         f"sending the header in `.dmi/api-token.json` ({{header, value}}); never print its value. "
                         + (f"Its API description is at {api['spec']}. " if api["spec"] else "") +
                         "Check each ticket's server side, and leave its screens to the crew's own tests. "
                         "HQ deletes the file after the run.")
        elif sign_ins:
            (cwd / ".dmi" / "sign-in.json").write_text(json.dumps(sign_ins))
            kinds = ", ".join(sign_in["as"] for sign_in in sign_ins)
            lines.append(f"Your sign-ins ({kinds}) are in `.dmi/sign-in.json`: a list of {{as, username, password}}. "
                         "Test each kind of user's side. HQ deletes the file after the run.")
        else:
            lines.append("There is no sign-in for you on this instance: test what a signed-out visitor can.")
        if request:
            lines += ["", "## The owner asked for this run", request, "Cover what they asked first, then the rest."]
        if tickets:
            lines += ["", "## Merged since the last test run: check each against its acceptance criteria"]
            for ticket in tickets:
                lines += ["", f"### T-{ticket['id']}: {ticket['title']}", _shortened(ticket["description"] or "")]
        else:
            lines += ["", "Nothing new merged since the last run: do the smoke test of the core journeys."]
        return "\n".join(lines + self._known_tickets(pid))

    def _known_tickets(self, pid):
        """The product's tickets, newest first: what is open is being worked on, what was dropped the owner decided
        against (with why), what shipped is fixed. The tester files only what none of them covers."""
        known = sorted(self.board.list(product_id=pid), key=lambda ticket: ticket["id"], reverse=True)[:KNOWN_TICKETS] \
            if pid else []
        if not known:
            return []
        lines = ["", "## Tickets this product already has (newest first)",
                 ("Before you add a bug, check this list. Don't file one that an open ticket covers (it is being worked "
                  "on), that was dropped (the owner decided; the reason is given), or that shipped, unless you can show "
                  "the shipped fix doesn't work: then say \"Regression of T-<n>\" in its description. One problem is one "
                  "bug, however you'd word it.")]
        for ticket in known:
            why = ""
            if ticket["state"] == policy.REJECTED:
                notes = [event["note"] for event in self.board.events(ticket["id"])
                         if event["kind"] == "feedback" and event["note"]]
                why = f" (dropped: {notes[-1].splitlines()[0][:160]})" if notes else " (dropped)"
            state = {policy.SHIPPED: "shipped", policy.REJECTED: "dropped"}.get(ticket["state"], "open")
            lines.append(f"- T-{ticket['id']} [{state}] {ticket['title']}{why if state == 'dropped' else ''}")
        return lines

    def _report_test(self, role, product, cwd, result, version):
        pid, e2e = product["id"], (cwd / ".dmi" / "e2e").resolve()
        # the attachments are sent later: kept in a folder of this run's own, which the next run doesn't clear
        kept = self.workdir / f"E2E-{product['slug']}-reports" / f"{time.strftime('%Y%m%dT%H%M%S')}-{version}"
        kept.mkdir(parents=True, exist_ok=True)
        report = kept / "report.md"
        report.write_text(f"# {product['title']} at {version}\n\n{result.get('report') or '(no report)'}\n")
        shots = []
        listed = result.get("screenshots")
        for path in listed if isinstance(listed, list) else []:
            shot = (cwd / str(path)).resolve()
            if shot.parent == e2e and shot.suffix == ".png" and shot.is_file() and not (cwd / str(path)).is_symlink():
                shots.append(Path(shutil.copy2(shot, kept / shot.name)))
        verdict = "pass" if result.get("verdict") == "pass" else "fail"
        filed = []
        with self._product_lock(pid):
            # Shipped tickets are left out: a bug seen again after its fix is a regression, worth filing
            known = [ticket["title"] for ticket in self.board.list(product_id=pid) if ticket["state"] != policy.SHIPPED]
            bugs = result.get("bugs")
            for bug in (bugs if isinstance(bugs, list) else [])[:MAX_BUGS]:
                title = str(bug.get("title") or "").strip()[:120] if isinstance(bug, dict) else ""
                if title and not any(same_bug(title, other) for other in known):
                    known.append(title)
                    filed.append(self.board.create(title, str(bug.get("description") or ""), state=policy.PROPOSED,
                                                   actor=role, product_id=pid))
        for tid in filed:
            self._gate("ticket", tid, f"{team.name(team.member_for_role(self.cfg, role) or role)} found this on the "
                       f"test server ({version}). Approve to have it fixed, or drop it.", self.PROPOSAL_BUTTONS)
        message = result.get("message") or f"Tested {version}: {verdict}."
        if filed:
            message += "\n\nFiled for you to approve: " + ", ".join(f"T-{tid}" for tid in filed)
        self.board.post("product", pid, role, message, verdict=verdict,
                        files=[report, *shots[:MAX_ATTACHMENTS - 1]])
        return filed

    # -- releases: what was launched goes onto the product's server --

    def _released_head(self, product):
        repo = self.products_dir / (product.get("slug") or "")
        if not product.get("slug") or not (repo / ".git").exists():
            return ""
        try:
            if not gitops.latest_release(repo):  # master exists from setup on, but only a launch (a release tag) is deployed
                return ""
        except gitops.GitError as e:             # one broken repo mustn't stop the tick for every product
            self.say(f"!! {refs.product_ref(product)}: couldn't read the release tags: {e}")
            return ""
        return gitops.git(repo, "rev-parse", "--short", "--verify", "-q", gitops.RELEASE, check=False).stdout.strip()

    def _due_releases(self):
        jobs = []
        for product in self.board.products(list(policy.BUILT_STATES)):
            found = deploy.release_instance(self.cfg, product.get("slug"))
            head = found and self._released_head(product)
            if head and head not in (deploy.deployed_version(self.cfg, found[0]), self._release_failed(found[0])):
                jobs.append((self.release_turn, "hq", product["id"]))
        return jobs

    def _release_failed(self, name):
        try:
            return (deploy.app_dir(self.cfg, name) / "release-failed").read_text().strip()
        except OSError:
            return ""

    def release_turn(self, role, pid):
        """Deploy `master` (the latest launch) to the product's server. Never raises: the previous version keeps
        running when this one fails, and the same version isn't tried again until something new is released."""
        product = self.board.product(pid)
        found = deploy.release_instance(self.cfg, product.get("slug"))
        if not found:                    # the registry changed since this job was queued
            return
        name, entry = found
        repo, head = self.products_dir / product["slug"], self._released_head(product)
        self.say(f"{refs.product_ref(product)} -> release {head} on {entry['hostname']}")
        try:
            version = deploy.deploy(self.cfg, name, entry, repo, ref=head)    # what was checked, not master now
        except Exception as e:  # noqa: BLE001 - a failed deploy is reported, never fatal to HQ
            folder = deploy.app_dir(self.cfg, name)
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "release-failed").write_text(head)
            running = deploy.deployed_version(self.cfg, name)
            still = f" `{running}` is still running." if running else " Nothing is known to be running there now."
            return self.board.post("product", pid, "hq", f"I couldn't put the release on https://{entry['hostname']} "
                                   f"({e}).{still}", recipient="pm", kind="escalation")
        (deploy.app_dir(self.cfg, name) / "release-failed").unlink(missing_ok=True)
        tag = gitops.git(repo, "describe", "--tags", "--exact-match", version, check=False).stdout.strip() or version
        self.board.post("product", pid, "hq", f"🌐 `{tag}` is live at https://{entry['hostname']}.", kind="status")

    # -- the test before a first launch --

    def _first_launch(self, product):
        repo = self.design_repo(product)
        if product["state"] != policy.READY_TO_LAUNCH:
            return False
        try:
            return not (repo and (repo / ".git").exists() and gitops.latest_release(repo))
        except gitops.GitError:          # tags unreadable: not known to be a first launch, so the plain question
            return False

    def needs_launch_test(self, product):
        """A first launch waits until the tester has run on what develop is now, when the product has a test server."""
        found = product.get("slug") and deploy.test_instance(self.cfg, product["slug"])
        if ROLE not in self.cfg["roles"] or not found or not self._first_launch(product):
            return False
        last = self._last_test(found[0])      # a run that didn't finish (deploy failed, no result) tested nothing
        return last.get("version") != self._develop_head(product) or last.get("verdict") not in ("pass", "fail")

    def start_launch_test(self, product, done=None):
        """All tickets are done before a first launch: the tester's run first, then the launch question."""
        self.ask_for_test(product["id"], LAUNCH_REQUEST)
        tester = team.name(team.member_for_role(self.cfg, ROLE) or ROLE)
        shipped = f" ({done} shipped)" if done is not None else ""
        hostname = deploy.test_instance(self.cfg, product["slug"])[1]["hostname"]
        self.board.post("product", product["id"], "hq", f"All tickets done{shipped}. Before v1 goes out, {tester} tests "
                        f"it end to end on {hostname}; the launch question comes with his report.", kind="status")

    def _launch_after_test(self, pid, name):
        """After a run on a product waiting for its first launch: the launch question, with what the run found."""
        product = self.board.product(pid)
        if not self._first_launch(product):
            return
        if self.needs_launch_test(product):
            last = self._last_test(name)
            if last.get("verdict") in ("pass", "fail") and last.get("version") != self._develop_head(product):
                self.ask_for_test(pid, LAUNCH_REQUEST)   # develop moved during the run: test what launches, now
            return
        self._gate("product", pid, *self.launch_question(product))

    def launch_question(self, product, done=None):
        """The launch question; for a first launch tested on what develop is now, with what the run found."""
        text, actions = self._launch_gate(product, done)
        found = product.get("slug") and deploy.test_instance(self.cfg, product["slug"])
        if not found or not self._first_launch(product) or self.needs_launch_test(product):
            return text, actions
        last = self._last_test(found[0])
        tester = team.name(team.member_for_role(self.cfg, ROLE) or ROLE)
        bugs = ", ".join(f"T-{tid}" for tid in last.get("bugs") or [])
        if last.get("verdict") == "pass":
            summary = f"{tester} tested `{last.get('version')}` end to end: it passed."
        elif bugs:
            summary = (f"{tester} found problems in `{last.get('version')}`: {bugs}. Approve them to have them fixed "
                       "first (he tests again before the launch), or launch as it is.")
        else:
            summary = (f"The end-to-end test of `{last.get('version')}` didn't pass ({last.get('verdict')}): see the "
                       "messages above before you launch.")
        return f"{summary}\n\n{text}", actions

    def untested_launch_note(self, product):
        """For a first launch's question: a web product (it has a Dockerfile) that has no test server to try it on."""
        repo = self.design_repo(product)
        if (not self._first_launch(product) or not repo or not (repo / "Dockerfile").exists()
                or deploy.test_instance(self.cfg, product.get("slug") or "")):
            return ""
        return " It hasn't been tested end to end: it has no test server yet."

    def chat_test_context(self, subject):
        """What the tester sees in chat: the test servers and how to start a run."""
        products = [product for product in self.board.products(list(policy.BUILT_STATES))
                    if product.get("slug") and deploy.test_instance(self.cfg, product["slug"])]
        if subject and subject[0] == "product":
            products.sort(key=lambda product: product["id"] != subject[1])
        if not products:
            return ""
        return ("## Test runs\n" + "\n".join(f"- {self.test_status(product)}" for product in products) +
                "\nYou can't use a browser from chat, but you can start a real test run: when the PM asks you to test "
                "a product, add `\"test\": {\"product\": \"<name>\", \"what\": \"<what they asked you to cover, in "
                "their words>\"}` to your JSON. HQ starts the run (deploy develop, then you in Chromium with your "
                "sign-ins) and posts the report in the product's channel. Say you're on it; don't send them to "
                "a ticket or a command.")

    def chat_test(self, request, subject):
        """The tester's chat asked for a run (`"test"` in its reply). -> a sentence for the PM, or "" when nothing."""
        if not isinstance(request, dict):
            return ""
        pid = None
        if request.get("product"):           # named: that product or nothing, never the thread's by mistake
            try:
                kind, found = self.board.resolve_ref(str(request["product"]))
            except (KeyError, ValueError):
                kind = None
            if kind != "product":
                return f"(HQ doesn't know a product called {request['product']!r}: name it as `dmi board` does and ask again.)"
            pid = found
        elif subject and subject[0] == "product":
            pid = subject[1]
        if pid is None:
            return "(HQ couldn't tell which product to test: name it and ask again.)"
        try:
            return self.ask_for_test(pid, str(request.get("what") or ""))
        except ValueError as e:
            return f"(HQ: {e})"


def _shortened(description, limit=3000):
    """A ticket's description cut to `limit`, its acceptance criteria (what the tester checks) always kept whole."""
    text, marker, criteria = description.partition("\n\nAcceptance criteria:\n")
    return text[:limit] + (marker + criteria if marker else "")


def same_bug(title, other):
    """Two bug titles that say the same thing in slightly different words (case, quotes, a word or two)."""
    def words(text):
        return " ".join(re.findall(r"[a-z0-9]+", text.lower()))
    return SequenceMatcher(None, words(title), words(other)).ratio() >= 0.85
