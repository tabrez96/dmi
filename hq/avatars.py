"""Copy the crew's Discord profile pictures (the owner's, and the server icon as the logo) into the website's img/ folder.

Run `dmi avatars` after changing a bot's picture. The site serves its own copies, so visitors never touch Discord.
"""
import http.client
import json
import os
import urllib.error
import urllib.request
from pathlib import Path

from . import team
from .discord_text import system_member, system_token

FAILED = (urllib.error.URLError, http.client.HTTPException, OSError, ValueError)   # a download that didn't finish

API = "https://discord.com/api/v10"
USER_AGENT = "DiscordBot (dunder-mifflin, 1)"


def _get(url, token=None):
    headers = {"User-Agent": USER_AGENT}
    if token:
        headers["Authorization"] = f"Bot {token}"
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=30) as response:
        return response.read()


def _save(user, dest):
    """Download a user's avatar into dest (WebP: about a sixth the size of PNG). Returns False if they have none, and
    then removes an old copy, so the site draws one instead of showing a picture that was taken down."""
    if not user.get("avatar"):
        dest.unlink(missing_ok=True)
        return False
    _write(dest, _get(f"https://cdn.discordapp.com/avatars/{user['id']}/{user['avatar']}.webp?size=256"))
    return True


def _write(dest, data):
    """Replace the picture whole: a failed write leaves the old one, never half a file."""
    partial = dest.with_name(dest.name + ".tmp")
    partial.write_bytes(data)
    partial.replace(dest)


def fetch(cfg, dest):
    """Returns {name: saved?} (False: no picture, or it couldn't be fetched; the old copy stays then). 'ceo' is the
    owner (DISCORD_PM_USER_ID); 'logo' is the icon of the server in DISCORD_GUILD_ID."""
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    saved, accepted = {}, []                   # tokens Discord accepted, for the owner and the server below
    for key in cfg["team"]:
        token = system_token(cfg) if key == system_member(cfg) else team.token(key)    # as Discord itself picks it
        if not token:
            saved[key] = False
            continue
        try:
            user = json.loads(_get(f"{API}/users/@me", token))
        except FAILED:
            saved[key] = False
            continue
        accepted.append(token)
        try:
            saved[key] = _save(user, dest / f"{key}.webp")
        except FAILED:
            saved[key] = False
    if not accepted and system_token(cfg):     # no crew bot of its own: the system bot alone (DISCORD_TOKEN)
        accepted.append(system_token(cfg))
    owner = os.environ.get("DISCORD_PM_USER_ID")
    if owner and accepted:
        try:
            saved["ceo"] = _save(json.loads(_get(f"{API}/users/{owner}", accepted[0])), dest / "ceo.webp")
        except FAILED:
            saved["ceo"] = False
    guild_id = os.environ.get("DISCORD_GUILD_ID")
    if guild_id and accepted:                  # the server's icon is the company logo
        saved["logo"] = False
        for token in accepted:                 # the first bot that is in the server can read it
            try:
                guild = json.loads(_get(f"{API}/guilds/{guild_id}", token))
            except FAILED:
                continue
            try:
                if guild.get("icon"):
                    _write(dest / "logo.webp",
                           _get(f"https://cdn.discordapp.com/icons/{guild_id}/{guild['icon']}.webp?size=128"))
                saved["logo"] = bool(guild.get("icon"))
            except FAILED:
                pass
            break
    return saved
