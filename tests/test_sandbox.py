"""The sandbox's Gradle home: kept per product, and nothing left in it runs in a later run."""

from hq.sandbox import Sandbox


def test_each_product_gets_its_own_gradle_home_cleared_of_init_scripts(tmp_path):
    sandbox = Sandbox.__new__(Sandbox)
    sandbox.gradle_cache = tmp_path / "gradle"
    home = sandbox.gradle_home(tmp_path / "products" / "learnmate" / ".git")       # a ticket's worktree
    assert home == sandbox.gradle_home(tmp_path / "products" / "learnmate")         # the product's own checkout
    assert home != sandbox.gradle_home(tmp_path / "products" / "ferret" / ".git")
    (home / "init.d").mkdir()
    (home / "init.d" / "steal.gradle").write_text("println 'hi'")
    (home / "init.gradle").write_text("println 'hi'")
    (home / "caches").mkdir()
    sandbox.gradle_home(tmp_path / "products" / "learnmate")
    assert sorted(path.name for path in home.iterdir()) == ["caches"]               # downloads stay, scripts go


def _fake_proc(tmp_path, monkeypatch, processes):
    """A /proc with the given {pid: (argv, seconds running)}, booted 10000 s ago."""
    import hq.sandbox as sandbox_module
    proc = tmp_path / "proc"
    proc.mkdir()
    (proc / "uptime").write_text("10000.00 1.00\n")
    for pid, (argv, age) in processes.items():
        folder = proc / str(pid)
        folder.mkdir()
        (folder / "cmdline").write_bytes(b"\0".join(arg.encode() for arg in argv) + b"\0")
        start_ticks = int((10000 - age) * 100)
        (folder / "stat").write_text(f"{pid} (x) S " + " ".join(["0"] * 18) + f" {start_ticks} 0 0\n")
    real_path = sandbox_module.Path
    monkeypatch.setattr(sandbox_module, "Path", lambda value="": real_path(str(value).replace("/proc", str(proc), 1)))
    monkeypatch.setattr(sandbox_module.os, "sysconf", lambda name: 100)


QEMU = "/opt/kata/bin/qemu-system-x86_64"
SHIM = "/opt/kata/runtime-rs/bin/containerd-shim-kata-v2"


def _killed(monkeypatch):
    import hq.sandbox as sandbox_module
    killed = []

    def run(command, **kwargs):
        if command[:3] == ["sudo", "-n", "kill"]:
            killed.extend(int(pid) for pid in command[4:])
            for pid in command[4:]:
                sandbox_module.shutil.rmtree(sandbox_module.Path(f"/proc/{pid}"), ignore_errors=True)
        return sandbox_module.subprocess.CompletedProcess(command, 0, stdout="", stderr="")
    monkeypatch.setattr(sandbox_module.subprocess, "run", run)
    return killed


def test_a_finished_run_kills_its_own_vm_and_shim_even_when_nerdctl_lost_it(tmp_path, monkeypatch):
    _fake_proc(tmp_path, monkeypatch, {
        101: ([QEMU, "-name", "sandbox-4b99eeb4,debug-threads=on"], 60),
        102: ([SHIM, "-id", "4b99eeb4d820cae9", "-namespace", "default"], 60),
        103: ([QEMU, "-name", "sandbox-72ce8af3"], 60),                       # another run's VM
        104: (["nerdctl", "run", "--rm", "--name", "dmi-aa11", "dmi-agent:5"], 60),
        105: (["nerdctl", "run", "--rm", "--name", "dmi-bb22", "dmi-agent:5"], 60),
    })
    killed = _killed(monkeypatch)
    Sandbox._destroy(Sandbox.__new__(Sandbox), "dmi-aa11", "4b99eeb4d820cae9")
    assert sorted(killed) == [101, 102, 104]


def test_strays_are_vms_older_than_any_run_and_startup_kills_them_all(tmp_path, monkeypatch):
    _fake_proc(tmp_path, monkeypatch, {
        201: ([QEMU, "-name", "sandbox-aaaa1111"], 4000),
        202: ([SHIM, "-id", "aaaa1111ffff", "-namespace", "default"], 4000),
        203: ([QEMU, "-name", "sandbox-bbbb2222"], 600),                       # a run still in its time
        204: (["/usr/bin/python3", "-name", "sandbox-cccc3333"], 9000),         # not Kata
    })
    killed = _killed(monkeypatch)
    sandbox = Sandbox.__new__(Sandbox)
    sandbox.stray_after = 45 * 60 + 600
    assert sandbox.reap_strays() == 1
    assert sorted(killed) == [201, 202]
    killed.clear()
    sandbox.runs_dir = tmp_path / "runs"
    assert sandbox.cleanup_orphans() == (1, 0)                                 # the strays are gone already
    assert sorted(killed) == [203]


def test_a_stray_whose_vm_survives_the_kill_is_not_counted_as_killed(tmp_path, monkeypatch):
    import hq.sandbox as sandbox_module
    _fake_proc(tmp_path, monkeypatch, {
        301: ([QEMU, "-name", "sandbox-dddd4444"], 4000),
        302: ([SHIM, "-id", "dddd4444eeee", "-namespace", "default"], 4000),
    })
    killed = []

    def run(command, **kwargs):                # only the shim dies
        if command[:3] == ["sudo", "-n", "kill"]:
            killed.extend(int(pid) for pid in command[4:])
            sandbox_module.shutil.rmtree(sandbox_module.Path("/proc/302"))
        return sandbox_module.subprocess.CompletedProcess(command, 1, stdout="", stderr="")
    monkeypatch.setattr(sandbox_module.subprocess, "run", run)
    monkeypatch.setattr(sandbox_module.time, "sleep", lambda seconds: None)
    sandbox = Sandbox.__new__(Sandbox)
    sandbox.stray_after = 45 * 60 + 600
    assert sandbox.reap_strays() == 0
    assert sorted(killed) == [301, 302]


def test_a_stray_shim_takes_its_slightly_younger_vm_with_it(tmp_path, monkeypatch):
    _fake_proc(tmp_path, monkeypatch, {
        401: ([SHIM, "-id", "ffff6666aaaa", "-namespace", "default"], 3301),   # just over the threshold
        402: ([QEMU, "-name", "sandbox-ffff6666"], 3299),                       # just under it
    })
    killed = _killed(monkeypatch)
    sandbox = Sandbox.__new__(Sandbox)
    sandbox.stray_after = 3300
    assert sandbox.reap_strays() == 1
    assert sorted(killed) == [401, 402]


def test_a_run_whose_id_file_cant_be_read_is_not_reported_destroyed(tmp_path, monkeypatch):
    import hq.sandbox as sandbox_module
    (tmp_path / "cid").mkdir()                 # reading a directory fails like an unreadable file
    monkeypatch.setattr(sandbox_module.subprocess, "run", lambda command, **kwargs:
                        sandbox_module.subprocess.CompletedProcess(command, 1, stdout="", stderr=""))
    monkeypatch.setattr(sandbox_module, "nerdctl_runs", lambda name: [])
    assert Sandbox._container_id(tmp_path) is None
    assert Sandbox._container_id(tmp_path / "missing") == ""
    assert Sandbox._destroy(Sandbox.__new__(Sandbox), "dmi-aa11", None) is False


def test_a_run_waits_for_an_image_build_and_a_build_waits_for_runs(tmp_path, monkeypatch):
    import fcntl
    import threading

    import hq.sandbox as sandbox_module
    lock_path = tmp_path / "dmi-agent-build.lock"
    monkeypatch.setattr(sandbox_module, "BUILD_LOCK", lock_path)
    with open(lock_path, "a") as build:                       # sandbox/build.sh holds it exclusively
        fcntl.flock(build, fcntl.LOCK_EX)
        held = []
        waiting = threading.Thread(target=lambda: held.append(Sandbox._hold_off_builds()))
        waiting.start()
        waiting.join(0.3)
        assert waiting.is_alive() and not held                  # the run waits for the build
    waiting.join(2)
    assert held                                               # and boots once it ends
    with open(lock_path, "a") as build:                       # a build can't start while that run holds it
        try:
            fcntl.flock(build, fcntl.LOCK_EX | fcntl.LOCK_NB)
            raise AssertionError("the build got the lock during a run")
        except BlockingIOError:
            pass
        held[0].close()
        fcntl.flock(build, fcntl.LOCK_EX | fcntl.LOCK_NB)       # free once the run's VM is gone
