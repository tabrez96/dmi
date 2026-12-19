"""The tester's end-to-end runs. After work merges to a product's `develop`, HQ deploys it to the product's test
instance (see deploy.py) and the tester uses the running app in a browser: the tickets that shipped since the last
run, then the core journeys. What is broken comes back as proposed tickets for the owner to approve.

A product takes part once the deploy registry has a test instance for it (`test_of: <slug>`). Each instance's
`e2e.json` records the version last tested, so develop is tested once per change. The owner can also ask for a run
with `/test`: it starts at the next tick.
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
        request = self._tests_asked().pop(pid, "")
        name, entry = found
        try:
            self._test_run(role, product, name, entry, request)
        except Exception as e:  # noqa: BLE001 - one bad test run must not kill HQ
            self.say(f"!! {refs.product_ref(product)} test run: {e!r}")
            self._save_test(name, version=self._develop_head(product), verdict="error")
            self.board.post("product", pid, "hq", f"The test run on {entry['hostname']} broke ({e}). It runs again "
                            "when develop changes, or when you ask for one.", kind="status")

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


def _shortened(description, limit=3000):
    """A ticket's description cut to `limit`, its acceptance criteria (what the tester checks) always kept whole."""
    text, marker, criteria = description.partition("\n\nAcceptance criteria:\n")
    return text[:limit] + (marker + criteria if marker else "")


def same_bug(title, other):
    """Two bug titles that say the same thing in slightly different words (case, quotes, a word or two)."""
    def words(text):
        return " ".join(re.findall(r"[a-z0-9]+", text.lower()))
    return SequenceMatcher(None, words(title), words(other)).ratio() >= 0.85
