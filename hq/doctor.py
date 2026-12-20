"""`dmi doctor`: check every key and tool HQ needs, and say how to fix what is missing. Keys are never printed."""

import json
import os
import re
import shutil
import subprocess
import urllib.error
import urllib.request

from . import team

DISCORD_API = "https://discord.com/api/v10"
USER_AGENT = "DMI-HQ (dunder-mifflin, 1)"
MESSAGE_CONTENT_FLAGS = (1 << 18) | (1 << 19)   # GATEWAY_MESSAGE_CONTENT (+ _LIMITED)
ADMINISTRATOR = 1 << 3
BAD_HEADER = "the value is malformed (a stray space or newline in .env?)"   # never the value itself


def http_ok(url, headers, data=None):
    """(answered with 2xx, what happened)"""
    request = urllib.request.Request(url, headers=headers, data=data)
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return True, f"HTTP {response.status}"
    except urllib.error.HTTPError as e:
        return False, f"HTTP {e.code}"
    except ValueError:                       # its message would carry the header, key and all
        return False, BAD_HEADER
    except OSError as e:
        return False, str(e)


def discord_get(path, token):
    """(the JSON Discord answers with, None) or (None, what went wrong)"""
    request = urllib.request.Request(DISCORD_API + path, headers={"Authorization": f"Bot {token}",
                                                                  "User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.load(response), None
    except urllib.error.HTTPError as e:
        return None, f"HTTP {e.code}"
    except ValueError:
        return None, BAD_HEADER
    except OSError as e:
        return None, str(e)


def missing_permissions(granted):
    """The permissions HQ asks for when it is invited that a bot with `granted` lacks (none for an administrator)."""
    from .discord_text import HQ_PERMISSIONS
    if granted & ADMINISTRATOR:
        return []
    return [name.replace("_", " ").title() for name, wanted in HQ_PERMISSIONS
            if wanted and not granted & getattr(type(HQ_PERMISSIONS), name).flag]


def system_invite(app, guild_id):
    from .discord_text import HQ_PERMISSIONS
    return (f"https://discord.com/oauth2/authorize?client_id={app['id']}&scope=bot+applications.commands"
            f"&permissions={HQ_PERMISSIONS.value}&guild_id={guild_id}")


def is_discord_id(value):
    """Digits only, the way int() reads a Discord ID (str.isdigit also takes superscripts that int() refuses)."""
    return bool(value and re.fullmatch(r"[0-9]+", value.strip()))


def system_bot_checks(name, token, guild_id):
    """The system bot needs a valid token, the Message Content intent, and the permissions to run the server."""
    app, error = discord_get("/applications/@me", token)
    if error:
        return [(name, False, f"token rejected ({error})")]
    checks = [(name, True, f"token works ({app.get('name')})")]
    intent = bool((app.get("flags") or 0) & MESSAGE_CONTENT_FLAGS)
    checks.append(("  intent", intent, "Message Content on" if intent else
                   "turn on Message Content Intent (Developer Portal -> Bot)"))
    if not is_discord_id(guild_id):           # no server to look for, and no invite link to build
        checks.append(("  server", False, "set DISCORD_GUILD_ID to your server's ID first (see Discord IDs)"))
        return checks
    guilds, error = discord_get("/users/@me/guilds", token)
    if error:
        checks.append(("  server", False, f"couldn't check its servers ({error}); run doctor again"))
        return checks
    guild = next((guild for guild in guilds or [] if str(guild["id"]) == str(guild_id)), None)
    if not guild:
        checks.append(("  server", False, f"not in your server yet: invite it with {system_invite(app, guild_id)}"))
        return checks
    missing = missing_permissions(int(guild.get("permissions", 0)))
    checks.append(("  permissions", not missing, "all present" if not missing else
                   f"missing {', '.join(missing)}: re-invite with {system_invite(app, guild_id)}"))
    return checks


def sandbox_checks(hq):
    """Kata, the locked-down network, the agent image, and a Claude credential for the gate."""
    from .sandbox import INSTALLED_NETWORK, network_script
    if hq.cfg["safety"].get("sandbox") != "kata":
        return [("Sandbox", False, "safety.sandbox is not 'kata': agents run directly on this machine")]

    def as_root(*command):
        return _run(["sudo", "-n", *command])

    checks = []
    kata = _run(["/usr/local/bin/containerd-shim-kata-v2", "--version"])          # needs no root
    checks.append(("Kata", kata.returncode == 0, kata.stdout.split("version:")[-1].split(",")[0].strip()
                   if kata.returncode == 0 else "containerd-shim-kata-v2 not installed"))
    network = as_root(str(network_script()), "check")
    checks.append(("  lockdown", network.returncode == 0, (network.stdout + network.stderr).strip() or "?"))
    boot = _run(["systemctl", "is-enabled", "dmi-sandbox-network"]).stdout.strip()
    checks.append(("  on boot", boot == "enabled" and INSTALLED_NETWORK.exists(),
                   "dmi-sandbox-network.service enabled" if boot == "enabled"
                   else "not installed: run sudo sandbox/install-boot.sh"))
    image = hq.cfg["sandbox"]["image"]
    found = as_root("nerdctl", "image", "inspect", image)
    checks.append(("  image", found.returncode == 0, image if found.returncode == 0
                   else f"{image} missing: run sandbox/build.sh"))
    claude_roles = sorted(role for role, role_cfg in hq.cfg["_roles_real"].items() if role_cfg["harness"] == "claude")
    credential = os.environ.get("CLAUDE_CODE_OAUTH_TOKEN") or os.environ.get("ANTHROPIC_API_KEY")
    checks.append(("  Claude in VMs", bool(credential), "gate holds a Claude credential" if credential else
                   f"add CLAUDE_CODE_OAUTH_TOKEN (run `claude setup-token`) so {', '.join(claude_roles)} can run in VMs"))
    return checks


def key_checks():
    env = os.environ.get
    checks = []
    if env("NVIDIA_API_KEY"):
        body = json.dumps({"model": "nvidia/nemotron-3-ultra-550b-a55b", "max_tokens": 1,
                           "messages": [{"role": "user", "content": "hi"}]}).encode()
        ok, why = http_ok("https://integrate.api.nvidia.com/v1/chat/completions",
                          {"Authorization": f"Bearer {env('NVIDIA_API_KEY')}", "Content-Type": "application/json"}, body)
        if why in ("HTTP 429", "HTTP 503"):        # key accepted; the free tier is just busy
            ok, why = True, f"{why}: key accepted, but the model is busy right now (free tier)"
        checks.append(("NVIDIA key", ok, why))
    else:
        checks.append(("NVIDIA key", False, "NVIDIA_API_KEY not set"))
    if env("OPENROUTER_API_KEY"):
        checks.append(("OpenRouter key", *http_ok("https://openrouter.ai/api/v1/key",
                                                  {"Authorization": f"Bearer {env('OPENROUTER_API_KEY')}"})))
    else:
        checks.append(("OpenRouter key", False, "OPENROUTER_API_KEY not set"))
    if env("BRAVE_API_KEY"):
        checks.append(("Brave key", *http_ok("https://api.search.brave.com/res/v1/web/search?q=dunder+mifflin&count=1",
                                             {"Accept": "application/json", "X-Subscription-Token": env("BRAVE_API_KEY")})))
    else:
        checks.append(("Brave key", False, "BRAVE_API_KEY not set"))
    if env("GITHUB_TOKEN"):                   # connecting a product's repo and every pull request need it
        checks.append(("GitHub token", *http_ok("https://api.github.com/user", {
            "Authorization": f"Bearer {env('GITHUB_TOKEN')}", "User-Agent": USER_AGENT,
            "Accept": "application/vnd.github+json"})))
    else:
        checks.append(("GitHub token", False, "GITHUB_TOKEN not set"))
    return checks


def discord_checks(hq):
    """(checks, crew): the system bot must work; a crew member without a bot of its own is fine (None)."""
    from .discord_text import system_member, system_token
    env = os.environ.get
    system_key = system_member(hq.cfg)                  # chosen as Discord does: a member of the team, or none
    token = system_token(hq.cfg)
    system_name = f"{team.name(system_key)} (system)" if system_key else "System bot"
    checks = []
    if token:
        checks += system_bot_checks(system_name, token, env("DISCORD_GUILD_ID"))
        checks.append(id_check())
    else:
        checks.append((system_name, False, f"{team.token_env(system_key) if system_key else 'DISCORD_TOKEN'} not set"))
    crew = []
    for key in hq.cfg["team"]:
        if key == system_key:
            continue
        token = env(team.token_env(key))
        if not token:
            crew.append((team.label(hq.cfg, key), None,
                         f"no {team.token_env(key)} yet ({team.name(system_key or 'system')} posts for them)"))
            continue
        ok, why = http_ok(f"{DISCORD_API}/users/@me", {"Authorization": f"Bot {token}", "User-Agent": USER_AGENT})
        crew.append((team.label(hq.cfg, key), ok, why if not ok else "bot token works"))
    return checks, crew


def id_check():
    """The Discord IDs in .env are there and are numbers, as Discord's startup needs (values never shown)."""
    env = os.environ.get
    missing = [key for key in ("DISCORD_GUILD_ID", "DISCORD_PM_USER_ID") if not env(key)]
    malformed = [key for key in ("DISCORD_GUILD_ID", "DISCORD_PM_USER_ID") if env(key) and not is_discord_id(env(key))]
    co_owners = env("DISCORD_CO_OWNER_IDS", "").replace(",", " ").split()
    if any(not is_discord_id(owner) for owner in co_owners):
        malformed.append("DISCORD_CO_OWNER_IDS")
    problems = ([f"missing {', '.join(missing)}"] if missing else []) + (
        [f"{', '.join(malformed)} must be Discord IDs (numbers)"] if malformed else [])
    return ("Discord IDs", not problems, "; ".join(problems) or "set")


def service_check():
    def systemctl(verb):
        return _run(["systemctl", verb, "dmi"]).stdout.strip()
    active, enabled = systemctl("is-active"), systemctl("is-enabled")
    healthy = active == "active" and enabled == "enabled"
    return ("Service", healthy, "dmi.service running, starts at boot" if healthy
            else f"dmi.service {active or 'not installed'}, {enabled or 'not enabled'}")


def _run(command):
    """The command's result; a program that isn't there is a failed result too, so every check still prints."""
    try:
        return subprocess.run(command, capture_output=True, text=True, check=False)
    except OSError as e:
        return subprocess.CompletedProcess(command, 127, "", f"{command[0]}: {e.strerror or e}")


def run(hq):
    """Print every check; exit 1 when one fails."""
    checks = [(f"{tool} CLI", bool(shutil.which(tool)), shutil.which(tool) or "not on PATH")
              for tool in ("claude", "pi", "git")]
    checks += key_checks()
    discord, crew = discord_checks(hq)
    checks += discord + sandbox_checks(hq) + [service_check()]
    for name, ok, why in checks:
        print(f"  {'✅' if ok else '❌'} {name:<15} {why}")
    print("  crew bots:")
    for name, ok, why in crew:
        print(f"    {'⚪' if ok is None else '✅' if ok else '❌'} {name:<20} {why}")
    if not all(ok for _, ok, _ in checks) or any(ok is False for _, ok, _ in crew):
        raise SystemExit(1)
