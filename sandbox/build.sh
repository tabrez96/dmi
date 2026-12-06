#!/usr/bin/env bash
# Build the agent image and load it into containerd (where Kata runs it).  Usage: sandbox/build.sh [tag]
set -euo pipefail
cd "$(dirname "$0")/.."
TAG="${1:-dmi-agent:5}"
# A build takes ~9 GB of memory and disk on top of every running agent's microVM: on 2026-12-03 one alongside three
# agents ran the box out of memory and froze it. So the two never overlap. Every agent run holds this lock shared from
# before it boots until its VM is gone, and the build holds it exclusively: it starts only when no run holds it, and
# runs that come along wait until the build ends. The kernel drops the lock when the build exits, however it exits.
LOCK=/run/lock/dmi-agent-build.lock
exec 9>>"$LOCK"
if ! flock -n -x 9; then
  echo "agents are running (or another build is); build when they've finished." >&2
  exit 1
fi
# A VM that outlived its run holds no lock: count the agents' Kata microVMs too (`nerdctl ps` can miss them).
running=$(pgrep -c -f '^/opt/kata/bin/qemu-system' || true)
if [ "$running" -gt 0 ]; then
  echo "$running agent microVM(s) running; build when they've finished." >&2
  exit 1
fi
sudo docker build -q -f sandbox/agent.Dockerfile -t "$TAG" . >/dev/null
sudo docker save "$TAG" | sudo nerdctl load -q >/dev/null
# Boot it once under Kata; every tool must run, or the build fails (with its error shown).
sudo nerdctl run --rm --runtime io.containerd.kata.v2 "$TAG" sh -ec '
  uname -r
  pi --version
  claude --version
  swift --version | head -1
  uv --version
  uv python find 3.14
  uv python find 3.15
  java -version 2>&1 | head -1
  gradle --version | grep "^Gradle"
  ls "$ANDROID_HOME/platforms"
  postgres --version
  ls /opt/playwright | grep chromium
  # the database really starts and answers, as the agent user would run it
  initdb -D /tmp/pg >/dev/null
  pg_ctl -D /tmp/pg -o "-k /tmp" -l /tmp/pg.log -w start >/dev/null
  psql -h /tmp -d postgres -v ON_ERROR_STOP=1 -At -c "create extension vector" -c "\dx vector"
'
echo "built and loaded $TAG"
