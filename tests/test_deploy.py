"""Deployed apps: finding a product's test and release instances, and putting code on a remote one over SSH."""

import json
import subprocess

import pytest
import yaml

from hq import deploy, gitops


def test_instances_are_found_by_the_product_they_serve(tmp_path):
    registry = {"apps": {"shop-test": {"test_of": "shop", "port": 9104}, "shop": {"release_of": "shop", "port": 9100}}}
    (tmp_path / "registry.yaml").write_text(yaml.safe_dump(registry))
    cfg = {"deploy": {"registry": str(tmp_path / "registry.yaml"), "apps": str(tmp_path / "apps")}}
    assert deploy.test_instance(cfg, "shop") == ("shop-test", registry["apps"]["shop-test"])
    assert deploy.release_instance(cfg, "shop")[0] == "shop"
    assert deploy.test_instance(cfg, "other") is None and deploy.deployed_version(cfg, "shop") is None
    secrets = deploy.app_dir(cfg, "shop-test") / "secrets"
    secrets.mkdir(parents=True)
    (secrets / "tester").write_text("from-the-file\n")
    entry = {"logins": [{"as": "owner", "username": "owner@example.com", "password_file": "secrets/tester"}]}
    [login] = deploy.logins(cfg, "shop-test", entry)
    assert login["as"] == "owner" and login["username"] == "owner@example.com"
    assert login["password"] == "from-the-file"                    # read from the app's secrets folder, trimmed


def test_a_remote_app_is_deployed_over_ssh(tmp_path, monkeypatch):
    repo = tmp_path / "shop"
    gitops.init_product(repo)
    cfg = {"deploy": {"apps": str(tmp_path / "apps"), "ssh_key": "/keys/deploy"}}
    entry = {"host": "ubuntu@10.0.0.5", "hostname": "shop.example.com", "port": 8200, "health": "/healthz"}
    commands, real_run = [], subprocess.run

    def fake_run(command, **kwargs):
        if command[0] != "ssh":
            return real_run(command, **kwargs)                # git, locally
        commands.append(command)
        answer = b"200" if "curl" in command[-1] else b""
        return subprocess.CompletedProcess(command, 0, answer, b"")

    monkeypatch.setattr(subprocess, "run", fake_run)
    version = deploy.deploy(cfg, "shop", entry, repo)
    remote = [command for command in commands if command[0] == "ssh"]
    assert all("ubuntu@10.0.0.5" in command and "/keys/deploy" in command for command in remote)
    assert all(command[-1].startswith("cd /srv/dmi/apps/shop && ") for command in remote)
    assert any("tar -x" in command[-1] for command in remote) and any("compose" in command[-1] for command in remote)
    assert json.loads((tmp_path / "apps" / "shop" / "deploy.json").read_text())["version"] == version


def test_an_api_only_instance_gives_the_tester_a_token_not_a_browser(tmp_path):
    cfg = {"deploy": {"apps": str(tmp_path)}}
    (tmp_path / "learnmate-test" / "secrets").mkdir(parents=True)
    (tmp_path / "learnmate-test" / "secrets" / "device-token").write_text("abc\n")
    entry = {"api": {"token_file": "secrets/device-token", "client": "the Android app"}}
    assert deploy.api_token(cfg, "learnmate-test", entry) == {"header": "Authorization", "value": "Bearer abc",
                                                             "client": "the Android app", "spec": ""}
    assert deploy.api_token(cfg, "learnmate-test", {}) is None


def test_a_failed_rollback_is_reported_and_not_recorded_as_running(tmp_path, monkeypatch):
    repo = tmp_path / "shop"
    gitops.init_product(repo)
    cfg = {"deploy": {"apps": str(tmp_path / "apps")}}
    (tmp_path / "apps" / "shop").mkdir(parents=True)
    (tmp_path / "apps" / "shop" / "deploy.json").write_text(json.dumps({"version": "abc1234"}))

    def broken(*args, **kwargs):
        raise deploy.DeployError("compose failed")
    monkeypatch.setattr(deploy, "_compose", broken)
    with pytest.raises(deploy.DeployError, match="going back to abc1234 failed too"):
        deploy.deploy(cfg, "shop", {"hostname": "shop.example.com", "port": 8200}, repo)
    assert deploy.deployed_version(cfg, "shop") is None            # the next deploy of abc1234 really starts it
