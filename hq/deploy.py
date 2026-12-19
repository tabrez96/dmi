"""Deployed apps. A test instance is a copy of a product that HQ redeploys from `develop` after each merge, so the
tester can use the real app before a release; a release instance runs what was launched, redeployed from `master`.

Every app is listed in `/srv/dmi/registry.yaml` (`deploy.registry` in the config). A test instance is an entry with
`test_of: <product slug>`, a release instance one with `release_of: <product slug>`. The app's folder
(`/srv/dmi/apps/<name>/`) holds `compose.dmi.yml`, `.env` and `source/`, which HQ replaces with the code it deploys.
The compose file tags its images `${APP_VERSION}`, so the previous version is still there to go back to when a deploy
fails its health check. An entry with `host: user@address` runs on that machine, reached over SSH with the key in
`deploy.ssh_key`; its folder is there, and HQ keeps only its records (`deploy.json`, `e2e.json`, logs, the tester's
passwords) in the local folder.

    chalkboard-test:
      test_of: chalkboard
      host: ubuntu@192.168.70.232                                # optional: the machine it runs on
      hostname: chalkboard-test.tabrez.xyz
      port: 8201
      health: /healthz
      logins:                                                    # one per kind of user the tester signs in as
        - {as: teacher, username: creed@example.com, password_file: secrets/tester-password}
    chalkboard:
      release_of: chalkboard                                     # redeployed from master after each launch
      host: ubuntu@192.168.70.232
      hostname: chalkboard.tabrez.xyz
      port: 8200
      health: /healthz
    tailorly-test:
      test_of: tailorly
      hostname: tailorly-test.tabrez.xyz
      port: 8104
      health: /sign-in/
      after_deploy: ["python manage.py migrate --noinput"]     # run in the `web` service once it is up
"""

import http.client
import io
import json
import shlex
import shutil
import subprocess
import tarfile
import time
import urllib.error
import urllib.request
from pathlib import Path

import yaml

from . import gitops

DEFAULT_REGISTRY = "/srv/dmi/registry.yaml"
DEFAULT_APPS = "/srv/dmi/apps"


class DeployError(Exception):
    pass


def registry(cfg):
    path = Path(cfg.get("deploy", {}).get("registry", DEFAULT_REGISTRY))
    if not path.is_file():
        return {}
    return (yaml.safe_load(path.read_text()) or {}).get("apps") or {}


def test_instance(cfg, slug):
    """(name, entry) of the product's test instance, or None when it has none."""
    return _instance(cfg, "test_of", slug)


def release_instance(cfg, slug):
    """(name, entry) of the app running the product's latest release, or None when it isn't deployed."""
    return _instance(cfg, "release_of", slug)


def _instance(cfg, field, slug):
    for name, entry in registry(cfg).items():
        if slug and entry.get(field) == slug:
            return name, entry
    return None


def app_dir(cfg, name):
    return Path(cfg.get("deploy", {}).get("apps", DEFAULT_APPS)) / name


def deployed_version(cfg, name):
    try:
        return json.loads((app_dir(cfg, name) / "deploy.json").read_text()).get("version")
    except (OSError, ValueError):
        return None


def logins(cfg, name, entry):
    """The tester's sign-ins on the test instance: [{"as", "username", "password"}], one per kind of user. The
    passwords stay in the app's secrets folder; only the tester's run gets them."""
    found = []
    for spec in entry.get("logins") or []:
        if not isinstance(spec, dict) or not spec.get("username") or not spec.get("password_file"):
            continue
        try:
            password = (app_dir(cfg, name) / spec["password_file"]).read_text().strip()
        except OSError:
            continue
        found.append({"as": spec.get("as") or "user", "username": str(spec["username"]), "password": password})
    return found


def api_token(cfg, name, entry):
    """The tester's token for an API-only test instance (`api: {token_file, header}`), or None. Like the passwords, it
    stays in the app's secrets folder; only the tester's run gets it."""
    api = entry.get("api")
    if not isinstance(api, dict) or not api.get("token_file"):
        return None
    try:
        token = (app_dir(cfg, name) / api["token_file"]).read_text().strip()
    except OSError:
        return None
    return {"header": api.get("header") or "Authorization", "value": f"{api.get('scheme', 'Bearer')} {token}".strip(),
            "client": api.get("client") or "an app", "spec": api.get("spec") or ""}


class _Place:
    """Where an app runs: this box, or the machine in its entry's `host`, reached over SSH."""

    def __init__(self, cfg, name, entry):
        self.host = entry.get("host")
        self.folder = f"{DEFAULT_APPS}/{name}" if self.host else str(app_dir(cfg, name))
        self.key = Path(cfg.get("deploy", {}).get("ssh_key", "~/.ssh/dmi-deploy")).expanduser()

    def run(self, command, data=None, timeout=1800):
        """`command` (a list) in the app's folder. -> stdout; DeployError when it fails."""
        if self.host:
            command = ["ssh", "-i", str(self.key), "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes",
                       "-o", "ConnectTimeout=15", self.host, f"cd {shlex.quote(self.folder)} && {shlex.join(command)}"]
        done = subprocess.run(command, check=False, cwd=None if self.host else self.folder, input=data,
                              capture_output=True, timeout=timeout)
        stdout, stderr = done.stdout.decode(errors="replace"), done.stderr.decode(errors="replace")
        if done.returncode:
            raise DeployError(f"{' '.join(command[-1:] if self.host else command)[:200]} failed: "
                              f"{(stderr or stdout).strip()[-1500:]}")
        return stdout


def _compose(place, name, version, *args, timeout=1800):
    """`docker compose` for one app (sudo: HQ runs as a normal user)."""
    try:
        return place.run(["sudo", "-n", "env", f"APP_VERSION={version}", "docker", "compose", "-p", name,
                          "-f", "compose.dmi.yml", *args], timeout=timeout)
    except DeployError as e:
        raise DeployError(f"docker compose {' '.join(args)} failed: {str(e).split(' failed: ', 1)[-1]}") from e


def healthy(entry, tries=12, pause=5, place=None):
    """The app answers on its local port as the tunnel would ask it (its hostname, over HTTPS)."""
    url = f"http://127.0.0.1:{entry['port']}{entry.get('health', '/')}"
    for attempt in range(tries):
        status = _status(url, entry["hostname"], place)
        if status and status < 500:
            return True                          # it answered: a sign-in redirect or a 401 is a running app
        if attempt < tries - 1:
            time.sleep(pause)
    return False


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None                              # urllib then raises the redirect as an HTTPError with its status


def _status(url, hostname, place):
    """The HTTP status the app answers with, or 0 when it doesn't answer."""
    if place and place.host:
        try:
            out = place.run(["curl", "-s", "-o", "/dev/null", "-m", "10", "-w", "%{http_code}", "-H", f"Host: {hostname}",
                             "-H", "X-Forwarded-Proto: https", url], timeout=30)
        except (DeployError, subprocess.TimeoutExpired):
            return 0
        return int(out.strip() or 0) if out.strip().isdigit() else 0
    request = urllib.request.Request(url, headers={"Host": hostname, "X-Forwarded-Proto": "https"})
    try:            # the first answer counts, as with curl: a sign-in redirect is a running app
        with urllib.request.build_opener(_NoRedirect).open(request, timeout=10) as response:
            return response.status
    except urllib.error.HTTPError as e:
        return e.code
    except (OSError, http.client.HTTPException):    # no answer, or not HTTP: not running
        return 0


def _export(repo, ref, place):
    """The code at `ref`, without its git history, in place of the old `source/`."""
    archive = gitops.git(repo, "archive", "--format=tar", ref, binary=True).stdout
    if place.host:
        unpack = "rm -rf source.new && mkdir source.new && tar -x -C source.new && rm -rf source && mv source.new source"
        place.run(["sh", "-c", unpack], data=archive, timeout=600)
        return
    source = Path(place.folder) / "source"
    fresh = source.with_name("source.new")
    shutil.rmtree(fresh, ignore_errors=True)
    fresh.mkdir()
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        tar.extractall(fresh, filter="data")
    shutil.rmtree(source, ignore_errors=True)
    fresh.rename(source)


def deploy(cfg, name, entry, repo, ref="develop"):
    """Build and start the app from `ref`. Returns the version (short commit) now running. A version that doesn't
    come up healthy is replaced by the previous one, and DeployError says why."""
    folder, place = app_dir(cfg, name), _Place(cfg, name, entry)
    commit = gitops.git(repo, "rev-parse", ref).stdout.strip()            # exported as resolved: ref may move on
    version = gitops.git(repo, "rev-parse", "--short", commit).stdout.strip()
    previous = deployed_version(cfg, name)
    if version == previous:
        return version
    log = folder / "logs" / f"deploy-{time.strftime('%Y%m%dT%H%M%S')}-{version}.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    try:
        _export(repo, commit, place)
        log.write_text(_compose(place, name, version, "build"))
        _compose(place, name, version, "up", "-d", timeout=600)
        for step in entry.get("after_deploy") or []:
            _compose(place, name, version, "exec", "-T", "web", "sh", "-c", step, timeout=600)
        if not healthy(entry, place=place):
            raise DeployError(f"{entry['hostname']} didn't answer on port {entry['port']} after the deploy")
    except (DeployError, subprocess.TimeoutExpired) as e:
        if not previous:
            raise DeployError(f"{e} (nothing to go back to)") from e
        try:
            _compose(place, name, previous, "up", "-d", timeout=600)
            if not healthy(entry, place=place):
                raise DeployError(f"{previous} didn't answer either")
        except (DeployError, subprocess.TimeoutExpired) as rollback:
            # nothing known to be running: the record names no version, so deploying `previous` again really starts it
            note = ""
            try:
                _save_record(folder, {"version": None, "previous": previous, "health": "down"})
            except DeployError as unsaved:
                note = f"; {_forget_record(folder, unsaved)}"
            raise DeployError(f"{e}; going back to {previous} failed too: {rollback}{note}") from e
        raise DeployError(f"{e} (back on {previous})") from e
    try:
        _save_record(folder, {"version": version, "previous": previous, "health": "ok",
                              "url": f"https://{entry['hostname']}"})
    except DeployError as unsaved:     # the old record would still name `previous` as running
        raise DeployError(f"{version} is running with no record: {_forget_record(folder, unsaved)}") from unsaved
    return version


def _forget_record(folder, unsaved):
    """After a failed save: remove deploy.json so no stale version counts as running. -> what happened, to report."""
    try:
        (folder / "deploy.json").unlink(missing_ok=True)
        return f"{unsaved}, so the record was removed"
    except OSError as stuck:
        return f"{unsaved}, and removing it failed too ({stuck}): delete {folder / 'deploy.json'} by hand"


def _save_record(folder, record):
    """deploy.json, replaced whole so a failed write can't leave half a record."""
    path, partial = folder / "deploy.json", folder / "deploy.json.tmp"
    try:
        partial.write_text(json.dumps({**record, "deployed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}))
        partial.replace(path)
    except OSError as e:
        raise DeployError(f"the deploy record couldn't be saved ({record.get('version') or 'nothing'} is what runs): {e}") from e
