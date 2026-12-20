"""`dmi doctor`: what it says about the system bot's Discord setup."""

from hq import doctor


def test_the_system_bot_needs_its_intent_and_permissions(monkeypatch):
    answers = {"/applications/@me": ({"id": "1", "name": "Michael", "flags": 1 << 19}, None),
               "/users/@me/guilds": ([{"id": "42", "permissions": str(1 << 4)}], None)}
    monkeypatch.setattr(doctor, "discord_get", lambda path, token: answers[path])
    checks = {name.strip(): (ok, why) for name, ok, why in doctor.system_bot_checks("Michael", "token", "42")}
    assert checks["Michael"][0] and checks["intent"][0]
    assert not checks["permissions"][0] and "Send Messages" in checks["permissions"][1]
    answers["/users/@me/guilds"] = ([{"id": "42", "permissions": str(doctor.ADMINISTRATOR)}], None)
    checks = {name.strip(): ok for name, ok, _ in doctor.system_bot_checks("Michael", "token", "42")}
    assert checks["permissions"]                               # an administrator has them all
    answers["/users/@me/guilds"] = ([], None)
    assert "invite it with" in doctor.system_bot_checks("Michael", "token", "42")[-1][2]


def test_a_rejected_token_stops_the_discord_checks(monkeypatch):
    monkeypatch.setattr(doctor, "discord_get", lambda path, token: (None, "HTTP 401"))
    assert doctor.system_bot_checks("Michael", "token", "42") == [("Michael", False, "token rejected (HTTP 401)")]


def test_a_failed_server_lookup_isnt_mistaken_for_a_missing_invite(monkeypatch):
    answers = {"/applications/@me": ({"id": "1", "name": "Michael", "flags": 1 << 18}, None),
               "/users/@me/guilds": (None, "HTTP 429")}
    monkeypatch.setattr(doctor, "discord_get", lambda path, token: answers[path])
    assert "couldn't check its servers (HTTP 429)" in doctor.system_bot_checks("Michael", "token", "42")[-1][2]


def test_a_missing_program_is_a_failed_check_not_a_crash():
    assert doctor._run(["no-such-program-dmi"]).returncode == 127


def test_discord_ids_must_be_numbers(monkeypatch):
    monkeypatch.setenv("DISCORD_GUILD_ID", "42")
    monkeypatch.setenv("DISCORD_PM_USER_ID", "your-user-id")
    monkeypatch.setenv("DISCORD_CO_OWNER_IDS", "7, 8")
    _, ok, why = doctor.id_check()
    assert not ok and "DISCORD_PM_USER_ID must be" in why and "your-user-id" not in why
    monkeypatch.setenv("DISCORD_PM_USER_ID", "43")
    assert doctor.id_check()[1]


def test_an_id_int_cant_read_fails_and_a_bad_guild_id_skips_the_invite(monkeypatch):
    monkeypatch.setenv("DISCORD_GUILD_ID", "42")
    monkeypatch.setenv("DISCORD_PM_USER_ID", "43")
    monkeypatch.setenv("DISCORD_CO_OWNER_IDS", "\u00b2")              # isdigit() says yes, int() says no
    assert not doctor.id_check()[1]
    monkeypatch.setattr(doctor, "discord_get", lambda path, token: ({"id": "1", "name": "Michael"}, None))
    last = doctor.system_bot_checks("Michael", "token", "your-server-id")[-1]
    assert not last[1] and "your-server-id" not in last[2]
