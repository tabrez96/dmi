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
