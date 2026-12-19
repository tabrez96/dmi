"""The tester's end-to-end runs: develop is deployed to the test instance and tested once per change."""

import json

import pytest
import yaml

from hq import deploy, e2e, gitops, policy
from tests.conftest import drain, roles


def launched(hq, monkeypatch, title="Shop: orders for tailors"):
    pid = hq.board.create_product(title)
    hq.board.update_product(pid, state=policy.LAUNCHED, slug="shop")
    gitops.init_product(hq.products_dir / "shop")
    registry = {"apps": {"shop-test": {"test_of": "shop", "hostname": "shop-test.example.com", "port": 9104,
                                       "logins": [{"as": "owner", "username": "9000000001",
                                                   "password_file": "secrets/tester"}]}}}
    (hq.root / "registry.yaml").write_text(yaml.safe_dump(registry))
    secrets = deploy.app_dir(hq.cfg, "shop-test") / "secrets"
    secrets.mkdir(parents=True)
    (secrets / "tester").write_text("s3cret\n")
    deployed = []

    def fake_deploy(cfg, name, entry, repo, ref="develop"):
        deployed.append(name)
        return gitops.git(repo, "rev-parse", "--short", ref).stdout.strip()

    monkeypatch.setattr(deploy, "deploy", fake_deploy)
    return pid, deployed


def test_develop_is_tested_once_per_change(hq, monkeypatch):
    pid, deployed = launched(hq, monkeypatch)
    drain(hq)
    assert roles(hq).count("tester") == 1 and deployed == ["shop-test"]
    report = [m for m in hq.board.messages("product", pid) if m["author"] == "tester"]
    assert report[-1]["verdict"] == "pass"
    assert any(name.endswith("report.md") for name in json.loads(report[-1]["files"]))
    assert not (hq.workdir / "E2E-shop" / ".dmi" / "sign-in.json").exists()      # the password doesn't stay
    drain(hq)
    assert roles(hq).count("tester") == 1                     # develop hasn't moved: nothing to test

    hq.ask_for_test(pid)                                      # /test runs it again anyway
    drain(hq)
    assert roles(hq).count("tester") == 2


def test_develop_is_tested_at_most_once_a_day(hq, monkeypatch):
    import time as clock
    pid, _ = launched(hq, monkeypatch)
    hq.cfg["roles"]["tester"]["test_every_hours"] = 24
    drain(hq)
    assert roles(hq).count("tester") == 1                     # never tested: right away
    product = hq.board.product(pid)
    monkeypatch.setattr(hq, "_develop_head", lambda product: "newer")      # another merge
    assert not hq._test_due(product)                          # tested less than a day ago
    now = clock.time()
    monkeypatch.setattr(clock, "time", lambda: now + 25 * 3600)
    assert hq._test_due(product)


def test_bugs_become_proposed_tickets(hq, monkeypatch):
    pid, _ = launched(hq, monkeypatch, "Shop [e2e-fail]")
    drain(hq)
    bugs = hq.board.list([policy.PROPOSED], product_id=pid)
    assert [bug["title"] for bug in bugs] == ["Save does nothing"]
    gate = [m for m in hq.board.messages("ticket", bugs[0]["id"]) if m["kind"] == "gate"]
    assert [action["id"] for action in json.loads(gate[0]["actions"])] == ["approve", "reject"]
    hq.ask_for_test(pid)
    drain(hq)
    assert len(hq.board.list([policy.PROPOSED], product_id=pid)) == 1       # the same bug isn't filed twice


def test_a_dropped_bug_or_a_reworded_one_isnt_filed_again(hq, monkeypatch):
    pid, _ = launched(hq, monkeypatch, "Shop [e2e-fail]")
    drain(hq)
    bug = hq.board.list([policy.PROPOSED], product_id=pid)[0]
    hq.reject(bug["id"], "Working as designed.")
    hq.ask_for_test(pid)
    drain(hq)
    assert hq.board.list([policy.PROPOSED], product_id=pid) == []                # the owner dropped it once
    known = "\n".join(hq._known_tickets(pid))
    assert f"T-{bug['id']} [dropped] Save does nothing (dropped: Working as designed.)" in known


def test_same_bug_matches_rewordings_not_different_bugs():
    assert e2e.same_bug("Sources page overflows horizontally on a phone-sized window",
                        "Sources page overflows sideways on a phone-sized window")
    assert e2e.same_bug('Delete source confirmation does not list "approved plans"',
                        "Delete source confirmation does not list the approved plans")
    assert not e2e.same_bug("Login fails", "Logout fails")


def test_a_failed_deploy_is_reported_not_tested(hq, monkeypatch):
    pid, _ = launched(hq, monkeypatch)

    def broken(*args, **kwargs):
        raise deploy.DeployError("build failed")

    monkeypatch.setattr(deploy, "deploy", broken)
    drain(hq)
    assert "tester" not in roles(hq)
    assert any("couldn't put develop" in m["body"] for m in hq.board.messages("product", pid))
    assert hq.board.product(pid)["state"] == policy.LAUNCHED


def test_no_test_server_no_test(hq):
    pid = hq.board.create_product("Nudge")
    hq.board.update_product(pid, state=policy.LAUNCHED, slug="nudge")
    with pytest.raises(ValueError):
        hq.ask_for_test(pid)
    drain(hq)
    assert "tester" not in roles(hq)


def test_no_tester_role_no_test_and_a_paused_product_waits(hq, monkeypatch):
    pid, deployed = launched(hq, monkeypatch)
    hq.set_paused(hq.board.product(pid), True)
    hq.ask_for_test(pid)
    hq.test_turn("tester", pid)                               # queued before the pause: doesn't start
    assert deployed == [] and pid in hq._tests_asked()        # and what was asked waits for /resume
    del hq.cfg["roles"]["tester"]
    assert hq._due_tests() == []
