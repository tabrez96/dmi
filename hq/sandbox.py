"""Run one agent turn inside a fresh Kata microVM.

Each run gets its own VM (its own kernel), booted from the dmi-agent image:
  - only its working directory is writable (mounted at the same path, so prompts stay valid);
    the product repo's git data and extra dirs are read-only; the rest of the host is invisible
  - read-only root filesystem; /tmp and $HOME are scratch space that vanishes with the VM
  - network: the dmi-agents bridge, locked down so the only reachable thing is the gate
  - credentials: a short-lived run token for the gate, never a real key
  - CPU and memory limits, and HQ waits for free memory before booting another VM
"""

import fcntl
import json
import os
import secrets
import shutil
import subprocess
import threading
import time
from pathlib import Path

from . import harness

ROOT = Path(__file__).resolve().parents[1]
INSTALLED_NETWORK = Path("/usr/local/sbin/dmi-sandbox-network")   # root-owned copy (sandbox/install-boot.sh)
BUILD_LOCK = Path("/run/lock/dmi-agent-build.lock")   # runs hold it shared, sandbox/build.sh exclusively


def network_script():
    return INSTALLED_NETWORK if INSTALLED_NETWORK.exists() else ROOT / "sandbox" / "network.sh"


def provider_of(harness_name, model):
    return "anthropic" if harness_name == "claude" else model.split("/", 1)[0]


def mem_available_mb():
    try:
        for line in open("/proc/meminfo"):
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) // 1024
    except OSError:
        pass
    return 0


def kata_processes():
    """(pid, sandbox id, seconds running) of every Kata hypervisor and shim on the box. The id is the container's
    (the shim has it whole, the hypervisor's `-name sandbox-<id>` may have only its start)."""
    found = []
    try:
        booted = time.time() - float(Path("/proc/uptime").read_text().split()[0])
    except OSError:
        return found
    ticks = os.sysconf("SC_CLK_TCK")
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            argv = [arg.decode(errors="replace") for arg in (entry / "cmdline").read_bytes().split(b"\0") if arg]
            stat = (entry / "stat").read_text()
        except OSError:
            continue
        if not argv or not argv[0].startswith("/opt/kata/"):
            continue
        sandbox_id = None
        if "qemu-system" in argv[0] and "-name" in argv[:-1]:
            name = argv[argv.index("-name") + 1].split(",")[0]
            sandbox_id = name.removeprefix("sandbox-") if name.startswith("sandbox-") else None
        elif "containerd-shim-kata" in argv[0] and "-id" in argv[:-1]:
            sandbox_id = argv[argv.index("-id") + 1]
        if sandbox_id:
            started = booted + int(stat.rsplit(")", 1)[1].split()[19]) / ticks
            found.append((int(entry.name), sandbox_id, time.time() - started))
    return found


def nerdctl_runs(name):
    """PIDs of the `nerdctl run` client still attached to the container called `name`."""
    pids = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            argv = [arg.decode(errors="replace") for arg in (entry / "cmdline").read_bytes().split(b"\0") if arg]
        except OSError:
            continue
        if len(argv) > 3 and argv[0].endswith("nerdctl") and argv[1] == "run" and name in argv[2:] \
                and argv[argv.index(name) - 1] == "--name":
            pids.append(int(entry.name))
    return pids


def same_sandbox(first, second):
    return bool(first and second) and (first.startswith(second) or second.startswith(first))


class SandboxError(Exception):
    pass


class Sandbox:
    # A VM that just booted hasn't used its memory yet, so MemAvailable doesn't show it. Launches reserve their size
    # for this long, so two runs starting together can't both pass the check against the same free memory.
    BOOT_SETTLE_SECONDS = 60

    def __init__(self, cfg, gate, state_dir):
        s = cfg["sandbox"]
        self.image, self.network = s["image"], s["network"]
        self.gate_url = f"http://{s['gate']['ip']}:{s['gate']['port']}"
        self.gate_host = s["gate"]["ip"]
        self.default_vm = s.get("vm", {"cpus": 2, "memory_mb": 2048})
        self.headroom_mb = s.get("memory_headroom_mb", 768)
        self._memory_lock, self._booting = threading.Lock(), []     # (started at, MB) of launches still settling
        self.gate = gate
        self.runs_dir = Path(state_dir) / "runs"
        self.gradle_cache = Path(state_dir) / "cache" / "gradle"    # downloaded libraries, kept between runs, per product
        self.tools_dir = ROOT / "tools"
        # No run outlives the slowest role's (or a chat's) timeout, so a Kata VM older than this belongs to nobody
        timeouts = [role.get("timeout_minutes", 30) for role in cfg.get("roles", {}).values()]
        longest = max([*timeouts, cfg.get("chat", {}).get("timeout_minutes", 30), 30])
        self.stray_after = longest * 60 + 600

    # -- health --

    def check_network(self):
        r = subprocess.run(["sudo", "-n", str(network_script()), "check"], capture_output=True, text=True)
        if r.returncode != 0:
            raise SandboxError(f"sandbox network not locked down: {(r.stdout + r.stderr).strip()} "
                               "(run: sudo systemctl restart dmi-sandbox-network)")

    def check(self):
        """Fail closed: refuse to run agents unless the lockdown and the image are in place."""
        self.check_network()
        r = subprocess.run(["sudo", "-n", "nerdctl", "image", "inspect", self.image],
                           capture_output=True, text=True)
        if r.returncode != 0:
            raise SandboxError(f"image {self.image} missing (run: sandbox/build.sh)")

    def cleanup_orphans(self):
        """At HQ startup nothing should be running: remove VMs and scratch dirs a previous HQ left behind."""
        r = subprocess.run(["sudo", "-n", "nerdctl", "ps", "-a", "--format", "{{.Names}}"],
                           capture_output=True, text=True)
        names = [n for n in r.stdout.split() if n.startswith("dmi-")]
        if names:
            subprocess.run(["sudo", "-n", "nerdctl", "rm", "-f", *names], capture_output=True)
        # A VM can outlive its container (a hung run removed by hand, a VM that never finished booting). At startup
        # nothing of ours should be running, so every Kata hypervisor and shim still alive is an orphan.
        processes = kata_processes()
        self._kill([pid for pid, _, _ in processes])
        dirs = list(self.runs_dir.glob("*")) if self.runs_dir.exists() else []
        for d in dirs:
            shutil.rmtree(d, ignore_errors=True)
        return max(len(names), len({sandbox_id[:8] for _, sandbox_id, _ in processes})), len(dirs)

    def reap_strays(self):
        """While HQ runs: kill Kata VMs older than any run can be. A VM whose start failed or whose container Kata lost
        track of keeps its memory until killed, and each one left makes the next boot likelier to fail. -> VMs killed"""
        processes = kata_processes()
        stale = {sandbox_id[:8] for _, sandbox_id, age in processes if age > self.stray_after}
        old = [(pid, sandbox_id) for pid, sandbox_id, _ in processes if sandbox_id[:8] in stale]   # VM and shim alike
        alive = self._kill([pid for pid, _ in old])
        survivors = {sandbox_id[:8] for pid, sandbox_id in old if pid in alive}
        return len({sandbox_id[:8] for _, sandbox_id in old} - survivors)    # a VM counts once all its processes died

    def _destroy(self, name, container_id):
        """Remove a run's container and make sure its VM and shim are gone: `nerdctl rm` fails on a container Kata
        lost track of ("Unknown"), and a VM that failed to boot has no container left to remove. -> whether it's gone"""
        self._kill(nerdctl_runs(name))         # a timed-out run's `nerdctl run` outlives the sudo that HQ killed
        try:
            subprocess.run(["sudo", "-n", "nerdctl", "rm", "-f", name], capture_output=True, timeout=60)
        except subprocess.TimeoutExpired:
            pass                               # a hung removal must not keep the VM (or the run's token and lock)
        if container_id is None:               # its id file couldn't be read: the stray sweep gets the VM later
            return False
        if not container_id:
            return True
        own = [pid for pid, sandbox_id, _ in kata_processes() if same_sandbox(sandbox_id, container_id)]
        return not self._kill(own)

    @staticmethod
    def _kill(pids):
        """Kill by PID: a `pkill -f` pattern would also match the sudo/shell command line carrying it. -> PIDs still
        alive a few seconds later (the stray sweep tries those again)"""
        if not pids:
            return set()
        subprocess.run(["sudo", "-n", "kill", "-KILL", *map(str, pids)], capture_output=True)
        alive = set(pids)
        for _ in range(20):
            alive = {pid for pid in alive if Path(f"/proc/{pid}").exists()}
            if not alive:
                break
            time.sleep(0.1)
        return alive

    # -- one run --

    def run(self, harness_name, model, role_cfg, system, prompt, cwd, log_path, label, add_dirs=()):
        cwd, log_path = Path(cwd).resolve(), Path(log_path)
        vm = {**self.default_vm, **role_cfg.get("vm", {})}
        self.check_network()   # every run: never boot a VM onto an open network
        timeout = role_cfg.get("timeout_minutes", 30) * 60
        run_id = secrets.token_hex(4)
        name = f"dmi-{run_id}"
        run_dir = self.runs_dir / run_id
        token = None
        # A worktree's .git file says where its git metadata lives, and HQ runs git on the host after the run.
        # It can't be mounted read-only (Kata empties a file mounted inside another mount), so it's put back.
        dotgit = cwd / ".git"
        saved_dotgit = dotgit.read_bytes() if dotgit.is_file() and not dotgit.is_symlink() else None
        build_lock = None
        try:
            build_lock = self._hold_off_builds()
            self._wait_for_memory(vm["memory_mb"])
            run_dir.mkdir(parents=True, exist_ok=True)
            token = self.gate.issue(label, {provider_of(harness_name, model)}, web=role_cfg.get("web", False),
                                    packages=role_cfg.get("packages", False), ttl=timeout + 300,
                                    max_requests=role_cfg.get("max_requests", 600), sites=role_cfg.get("sites", ()))
            cmd, via_stdin = harness.build_command(harness_name, model, role_cfg, system, add_dirs)
            if not via_stdin:
                cmd.append(prompt)
            (run_dir / "models.json").write_text(json.dumps(self._pi_models()))
            args = self._nerdctl_args(name, cwd, run_dir, add_dirs, vm, token, harness_name, role_cfg, via_stdin)
            # stdin never reaches end-of-file through the VM's stdio forwarding, so claude's prompt is read
            # from a file instead, and pi (prompt as an argument, but it waits on an open stdin) gets /dev/null.
            (run_dir / "prompt.txt").write_text(prompt)
            launch = 'exec "$@" </dmi-run/prompt.txt' if via_stdin else 'exec "$@" </dev/null'
            wrapper = ["sh", "-c", 'mkdir -p "$HOME/.pi/agent" && cp /dmi-run/models.json "$HOME/.pi/agent/" '
                                   f'&& {launch}', "--", *cmd]
            with open(log_path, "w") as log:
                log.write(f"$ [microVM {name}, {vm['cpus']} cpu, {vm['memory_mb']} MB] {cmd[0]} --model {model} "
                          f"(cwd={cwd})\n\n--- prompt ---\n{prompt}\n\n--- output ---\n")
                log.flush()
                try:
                    p = subprocess.run(args + wrapper, stdin=subprocess.DEVNULL,
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=timeout)
                except subprocess.TimeoutExpired:
                    gone = self._destroy(name, self._container_id(run_dir))
                    log.write(f"\n\n[HQ] timed out after {timeout}s; "
                              f"{'VM destroyed' if gone else 'VM still running, the stray sweep will retry'}\n")
                    return harness.RunOutcome(exit_code=124, cost_usd=None, timed_out=True)
                log.write(p.stdout)
                noise = [ln for ln in p.stderr.splitlines() if "level=warning" not in ln
                         and "forward signal child exited" not in ln]
                if noise:
                    log.write("\n--- stderr ---\n" + "\n".join(noise) + "\n")
            return harness.RunOutcome(exit_code=p.returncode, cost_usd=harness._cost(harness_name, p.stdout),
                                      text=harness._text(harness_name, p.stdout),
                                      usage_limited=harness._usage_limited(harness_name, p.stdout))
        finally:
            try:
                # `--rm` removes a run that ended normally; one that failed to boot or crashed can leave its VM running
                self._destroy(name, self._container_id(run_dir))
                if token is not None:
                    self.gate.revoke(token)
                shutil.rmtree(run_dir, ignore_errors=True)
                if saved_dotgit is not None:
                    self._restore_file(dotgit, saved_dotgit)
            finally:
                if build_lock is not None:
                    build_lock.close()                  # only now, with the VM gone, may an image build start

    @staticmethod
    def _hold_off_builds():
        """Hold the build lock shared for this run: waits while sandbox/build.sh builds the agent image (the two
        together ran the box out of memory), and keeps a build from starting until this run's VM is gone."""
        lock = open(BUILD_LOCK, "a")  # noqa: SIM115 - held for the whole run, closed in run()'s finally
        fcntl.flock(lock, fcntl.LOCK_SH)
        return lock

    def _wait_for_memory(self, need_mb, max_wait=900):
        """Wait until there is room for a VM of `need_mb`, then reserve it while the VM boots."""
        deadline = time.time() + max_wait
        while True:
            with self._memory_lock:
                now = time.time()
                self._booting = [(started, mb) for started, mb in self._booting
                                 if now - started < self.BOOT_SETTLE_SECONDS]
                booting_mb = sum(mb for _, mb in self._booting)
                if mem_available_mb() - booting_mb >= need_mb + self.headroom_mb:
                    self._booting.append((now, need_mb))
                    return
            if time.time() > deadline:
                raise SandboxError(f"not enough free memory for a {need_mb} MB VM after {max_wait}s")
            time.sleep(5)

    @staticmethod
    def _container_id(run_dir):
        """The run's container id from the file nerdctl writes as root: "" if there is none (the VM never got that
        far), None if it couldn't be read."""
        cid_file = Path(run_dir) / "cid"
        try:
            return cid_file.read_text().strip()
        except FileNotFoundError:
            return ""
        except OSError:                        # written under a stricter umask: read it the way it was written
            read = subprocess.run(["sudo", "-n", "cat", str(cid_file)], capture_output=True, text=True, check=False)
            return read.stdout.strip() if read.returncode == 0 else None

    def _pi_models(self):
        """Point pi's built-in providers at the gate; the run token is the API key."""
        return {"providers": {p: {"baseUrl": f"{self.gate_url}/llm/{p}/v1", "apiKey": "$DMI_RUN_TOKEN"}
                              for p in ("nvidia", "openrouter")}}

    def _nerdctl_args(self, name, cwd, run_dir, add_dirs, vm, token, harness_name, role_cfg, via_stdin):
        args = ["sudo", "-n", "nerdctl", "run", "--rm", "--name", name, "--cidfile", str(run_dir / "cid"),
                "--runtime", "io.containerd.kata.v2", "--network", self.network,
                # No DNS: lookups fail instantly instead of waiting out timeouts on dropped packets.
                # (Everything an agent needs is reached by the gate's IP address.)
                "--dns", "127.0.0.1",
                "--cpus", str(vm["cpus"]), "--memory", f"{vm['memory_mb']}m",
                "--read-only", "--tmpfs", "/tmp:rw,exec,size=1g", "--tmpfs", "/home/agent:rw,exec,size=1g,mode=1777",
                "--security-opt", "no-new-privileges", "--cap-drop", "ALL",
                "-w", str(cwd),
                "-v", f"{cwd}:{cwd}:rw",
                "-v", f"{run_dir}:/dmi-run:ro",
                "-v", f"{self.tools_dir}:{self.tools_dir}:ro"]
        git_common = self._git_common_dir(cwd)
        if git_common:
            args += ["-v", f"{git_common}:{git_common}:ro"]
        for d in add_dirs:
            d = Path(d).resolve()
            if d.exists() and d != cwd:
                args += ["-v", f"{d}:{d}:ro"]
        android = "/opt/android-sdk"
        env = {"HOME": "/home/agent", "DMI_GATE": self.gate_url, "DMI_RUN_TOKEN": token, "PI_OFFLINE": "1",
               "JAVA_HOME": "/usr/lib/jvm/java-17-openjdk-amd64", "ANDROID_HOME": android, "ANDROID_SDK_ROOT": android,
               "PATH": f"{self.tools_dir}:/opt/swift/usr/bin:/opt/gradle/bin:{android}/cmdline-tools/latest/bin:"
                       f"{android}/platform-tools:/usr/lib/postgresql/18/bin:/usr/local/bin:/usr/bin:/bin"}
        if harness_name == "claude":
            env.update({"ANTHROPIC_BASE_URL": f"{self.gate_url}/llm/anthropic", "ANTHROPIC_AUTH_TOKEN": token,
                        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "DISABLE_AUTOUPDATER": "1",
                        "DISABLE_TELEMETRY": "1", "DISABLE_ERROR_REPORTING": "1"})
        if role_cfg.get("packages") or role_cfg.get("sites"):
            proxy = f"http://dmi:{token}@{self.gate_host}:{self.gate_url.rsplit(':', 1)[1]}"
            env.update({"HTTPS_PROXY": proxy, "HTTP_PROXY": proxy, "https_proxy": proxy, "http_proxy": proxy,
                        "NO_PROXY": self.gate_host, "no_proxy": self.gate_host})
            port = self.gate_url.rsplit(":", 1)[1]
            # Java ignores HTTPS_PROXY: Gradle gets the same gate, token and all, as JVM properties
            env["JAVA_TOOL_OPTIONS"] = " ".join(
                f"-D{scheme}.{key}={value}" for scheme in ("https", "http")
                for key, value in (("proxyHost", self.gate_host), ("proxyPort", port), ("proxyUser", "dmi"),
                                   ("proxyPassword", token))) + (
                f" -Dhttp.nonProxyHosts={self.gate_host} -Djdk.http.auth.tunneling.disabledSchemes=")
            env["GRADLE_USER_HOME"] = "/home/agent/.gradle"
            args += ["-v", f"{self.gradle_home(git_common or cwd)}:/home/agent/.gradle:rw"]
        for k, v in env.items():
            args += ["-e", f"{k}={v}"]
        return args + [self.image]

    # What Gradle runs on every build from its home, rather than from the repo (where a pull request shows it)
    GRADLE_HOME_CODE = ("init.gradle", "init.gradle.kts", "init.d", "gradle.properties")

    def gradle_home(self, repo):
        """The Gradle home a run on `repo` mounts: one per product (a run can't reach another product's), and cleared
        of init scripts and properties first, so nothing a run leaves there runs in a later one unreviewed."""
        repo = Path(repo)
        home = self.gradle_cache / (repo.parent.name if repo.name == ".git" else repo.name)
        home.mkdir(parents=True, exist_ok=True)
        for name in self.GRADLE_HOME_CODE:
            planted = home / name
            if planted.is_dir() and not planted.is_symlink():
                shutil.rmtree(planted)
            elif planted.exists() or planted.is_symlink():
                planted.unlink()
        return home

    @staticmethod
    def _restore_file(path, content):
        """Put `path` back as a plain file holding `content`, whatever the run turned it into."""
        if not path.is_symlink() and path.is_file() and path.read_bytes() == content:
            return
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        elif path.exists() or path.is_symlink():
            path.unlink()
        path.write_bytes(content)

    @staticmethod
    def _git_common_dir(cwd):
        """A worktree's .git file points into the repo's .git dir; mount that read-only so git works."""
        dotgit = cwd / ".git"
        if dotgit.is_file():
            line = dotgit.read_text().strip()
            if line.startswith("gitdir:"):
                wt = Path(line.split(":", 1)[1].strip())
                return wt.parent.parent if wt.parent.name == "worktrees" else wt
        return None
