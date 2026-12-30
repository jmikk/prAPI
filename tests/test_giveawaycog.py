"""Tests for GiveawayCog: stub redbot, use real discord.py.

Run: python -m pytest tests/test_giveawaycog.py   (needs discord.py, aiohttp)
This does not replace loading the cog in a real Red instance.
"""
import asyncio
import copy
import sys
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


# --------------------------------------------------------------- redbot stub
def _decorator(*dargs, **dkwargs):
    if len(dargs) == 1 and callable(dargs[0]) and not dkwargs:
        return dargs[0]
    return lambda fn: fn


class _Value:
    def __init__(self, store, key, default=None):
        self.store, self.key, self.default = store, key, default

    async def __call__(self):
        return copy.deepcopy(self.store.get(self.key, copy.deepcopy(self.default)))

    async def set(self, v):
        self.store[self.key] = copy.deepcopy(v)


class _Scope:
    def __init__(self, store, defaults):
        self._store, self._defaults = store, defaults

    def __getattr__(self, name):
        return _Value(self._store, name, self._defaults.get(name))


class FakeConfig:
    @classmethod
    def get_conf(cls, *a, **k):
        return cls()

    def __init__(self):
        self.guild_defaults, self.user_defaults = {}, {}
        self.globals, self.guilds, self.users = {}, {}, {}

    def register_guild(self, **k):
        self.guild_defaults.update(k)

    def register_user(self, **k):
        self.user_defaults.update(k)

    def register_global(self, **k):
        for key, val in k.items():
            self.globals.setdefault(key, copy.deepcopy(val))

    def __getattr__(self, name):
        return _Value(self.globals, name)

    def guild(self, guild):
        return _Scope(self.guilds.setdefault(guild.id, {}), self.guild_defaults)

    def user(self, user):
        return self.user_from_id(user.id)

    def user_from_id(self, uid):
        return _Scope(self.users.setdefault(int(uid), {}), self.user_defaults)

    async def all_users(self):
        return copy.deepcopy(self.users)


def install_red_stubs():
    redbot = types.ModuleType("redbot")
    core = types.ModuleType("redbot.core")
    commands_mod = types.ModuleType("redbot.core.commands")

    class FakeCog:
        pass

    commands_mod.Cog = FakeCog
    for name in ("command", "guild_only", "is_owner", "admin_or_permissions",
                 "has_role", "group"):
        setattr(commands_mod, name, _decorator)
    core.commands, core.Config = commands_mod, FakeConfig
    sys.modules.update({
        "redbot": redbot, "redbot.core": core,
        "redbot.core.commands": commands_mod,
    })


install_red_stubs()

import discord  # noqa: E402
from GiveawayCog import helpers  # noqa: E402
from GiveawayCog.GiveawayCog import GiveawayButtonView, GiveawayCog  # noqa: E402


# ------------------------------------------------------------------- helpers
def test_parse_card_link_forms():
    assert helpers.parse_card_link(
        "https://www.nationstates.net/page=deck/card=123/season=2") == ("123", "2")
    assert helpers.parse_card_link(".../card=0123/season=02/") == ("123", "2")
    assert helpers.parse_card_link("...?cardid=5&season=3") == ("5", "3")
    assert helpers.parse_card_link("not a link") == (None, None)
    assert helpers.parse_card_link("card=abc/season=2") == (None, None)
    assert helpers.parse_card_link(None) == (None, None)
    assert helpers.parse_card_link("") == (None, None)


def test_embed_fields_respect_limits():
    lines = [f"card_{i}" for i in range(5000)]
    fields = helpers.embed_fields("Claimed", lines)
    assert 0 < len(fields) <= 25
    assert all(len(v) <= 1024 for _, v in fields)
    assert sum(len(n) + len(v) for n, v in fields) <= 6000
    assert "more" in fields[-1][1]
    assert helpers.embed_fields("X", []) == []
    # one huge line truncates instead of crashing
    fields = helpers.embed_fields("X", ["y" * 5000])
    assert len(fields[0][1]) <= 1024


def test_parse_success_and_retry():
    assert helpers.parse_success_token("<NATION><SUCCESS>tok</SUCCESS></NATION>") == "tok"
    assert helpers.parse_success_token("<ERROR>nope</ERROR>") is None
    assert helpers.parse_success_token("not xml") is None
    assert helpers.retry_after_seconds({"Retry-After": "12"}) == 12
    assert helpers.retry_after_seconds({"RateLimit-Reset": "7"}) == 7
    assert helpers.retry_after_seconds({}) is None
    assert helpers.normalize_nation("  My Great Nation ") == "my_great_nation"


# --------------------------------------------------------------------- fakes
def make_cog():
    bot = MagicMock()
    bot.get_user.return_value = None
    bot.get_prefix = AsyncMock(return_value=["$"])
    return GiveawayCog(bot)


class FakeRole:
    def __init__(self, id):
        self.id, self.mention = id, f"<@&{id}>"


class FakeMember:
    def __init__(self, id, roles=(), admin=False):
        self.id, self.roles = id, list(roles)
        self.display_name, self.mention = f"User{id}", f"<@{id}>"
        self.guild_permissions = MagicMock(administrator=admin)


class FakeGuild:
    def __init__(self, id=1, roles=None, channels=None, members=None):
        self.id, self.name = id, "Test Guild"
        self._roles = roles or {}
        self._channels = channels or {}
        self._members = members or {}
        self.me = FakeMember(999)

    def get_role(self, rid):
        return self._roles.get(rid)

    def get_channel(self, cid):
        return self._channels.get(cid)

    def get_member(self, uid):
        return self._members.get(uid)


class FakeCtx:
    def __init__(self, guild=None, author=None, channel=None):
        self.guild = guild
        self.author = author or FakeMember(42)
        self.channel = channel or MagicMock()
        self.sent = []
        self.message = MagicMock()
        self.message.delete = AsyncMock()

    async def send(self, content=None, embed=None):
        self.sent.append((content, embed))
        return MagicMock()

    def typing(self):
        class _T:
            async def __aenter__(self_):
                return None

            async def __aexit__(self_, *a):
                return None
        return _T()


def run(coro):
    return asyncio.run(coro)


async def seed_guild(cog, guild, **values):
    for k, v in values.items():
        await getattr(cog.config.guild(guild), k).set(v)


# ------------------------------------------------------------------- embeds
def test_showgiveaways_empty_and_huge():
    cog = make_cog()
    ctx = FakeCtx(guild=None)  # DM-safe
    run(cog.showgiveaways(ctx))
    embed = ctx.sent[0][1]
    assert [f.value for f in embed.fields] == ["None", "None"]  # not "[]"

    run(cog.config.claimed_cards.set([f"{i}_1" for i in range(3000)]))
    run(cog.config.active_giveaways.set([f"{i}_2" for i in range(3000)]))
    ctx = FakeCtx(guild=None)
    run(cog.showgiveaways(ctx))
    embed = ctx.sent[0][1]
    assert len(embed.fields) <= 25
    assert all(len(f.value) <= 1024 for f in embed.fields)
    assert len(embed) <= 6000


def test_showwins_dm_and_many_users():
    cog = make_cog()
    for uid in range(100):
        cog.config.users[uid] = {"wins": [
            {"cardid": str(uid), "season": "1"} for _ in range(20)]}
    cog.config.users[1000] = {"wins": []}
    ctx = FakeCtx(guild=None)  # used to crash on ctx.guild.get_member
    run(cog.showwins(ctx))
    embed = ctx.sent[0][1]
    assert len(embed.fields) <= 25
    assert all(len(f.value) <= 1024 for f in embed.fields)
    assert len(embed) <= 6000
    assert embed.footer.text  # truncation is disclosed


# --------------------------------------------------------------------- view
def test_view_entrants_are_ids_and_live_count_edit():
    view = GiveawayButtonView(
        None, {"name": "Test", "category": None, "season": "1",
               "cardid": "5", "market_value": None},
        "https://example.invalid", None,
        datetime.now(timezone.utc) + timedelta(days=1))
    view.message = MagicMock()
    view.message.edit = AsyncMock()
    embed = view.create_embed()  # None category/market value must not crash
    assert "Unknown" in embed.title

    interaction = MagicMock()
    interaction.user = FakeMember(7)
    interaction.response.send_message = AsyncMock()
    button = view.children[0]
    assert button.custom_id == "giveawaycog:enter"
    run(button.callback(interaction))
    run(button.callback(interaction))  # duplicate entry
    assert view.get_entrants() == [7]
    # Live count: exactly one edit (the real entry, not the duplicate),
    # and its embed shows the updated entrant count.
    view.message.edit.assert_called_once()
    edited_embed = view.message.edit.call_args.kwargs["embed"]
    entrants_field = [f for f in edited_embed.fields if f.name == "Entrants"][0]
    assert entrants_field.value == "1"
    assert "already entered" in interaction.response.send_message.call_args[0][0]


# -------------------------------------------------------------- permissions
def test_potsgiveaway_deleted_host_role_fails_closed():
    cog = make_cog()
    guild = FakeGuild(roles={})  # host role was deleted
    run(seed_guild(cog, guild, giveaway_host_role=555,
                   nationname="n", password="p"))
    ctx = FakeCtx(guild=guild, author=FakeMember(42, roles=[]))
    cog.send_gift_card = AsyncMock(return_value=(True, "sent"))
    run(cog.potsgiveaway(ctx, 1, 1, destination="somewhere"))
    cog.send_gift_card.assert_not_called()
    assert "permission" in ctx.sent[0][0]


def test_cancel_giveaway_cancels_task_and_disables_view():
    async def scenario():
        cog = make_cog()
        guild = FakeGuild()
        run_seed = seed_guild(cog, guild, giveaway_host_role=555)
        await run_seed
        await cog.config.active_giveaways.set(["10_2"])
        view = GiveawayButtonView(
            None, {"cardid": "10", "season": "2"}, "x", None,
            datetime.now(timezone.utc) + timedelta(days=1))
        view.message = MagicMock()
        view.message.edit = AsyncMock()
        view.message.reply = AsyncMock()
        task = asyncio.create_task(asyncio.sleep(3600))
        cog.giveaway_tasks[123] = task
        cog.giveaway_views[123] = view
        cog.giveaway_cards[123] = "10_2"
        ctx = FakeCtx(guild=guild, author=FakeMember(42, roles=[FakeRole(555)]))
        await cog.cancel_giveaway(ctx, 10, 2)
        await asyncio.sleep(0)
        assert task.cancelled()
        assert view.children[0].disabled
        assert await cog.config.active_giveaways() == []
        assert "canceled" in ctx.sent[0][0]
    run(scenario())


def test_setpassword_deletes_command_message():
    cog = make_cog()
    guild = FakeGuild(id=77)
    cog.bot.get_guild.return_value = guild
    ctx = FakeCtx(guild=guild)
    run(cog.setpassword(ctx, 77, password="hunter2"))
    ctx.message.delete.assert_awaited_once()
    assert "hunter2" not in ctx.sent[0][0]


# ------------------------------------------------------------ startgiveaway
def test_startgiveaway_rejects_bad_length_duplicate_and_dead_channel():
    cog = make_cog()
    channel = MagicMock(spec=discord.TextChannel)
    channel.mention = "<#9>"
    perms = MagicMock(send_messages=True, embed_links=True)
    channel.permissions_for.return_value = perms
    guild = FakeGuild(roles={555: FakeRole(555)}, channels={9: channel})
    author = FakeMember(42, roles=[FakeRole(555)])
    run(seed_guild(cog, guild, giveaway_host_role=555, giveaway_channel=9))
    cog.fetch_card_info = AsyncMock(return_value={
        "cardid": "10", "name": "X", "season": "2",
        "category": "common", "market_value": "1"})
    link = "https://www.nationstates.net/page=deck/card=10/season=2"

    ctx = FakeCtx(guild=guild, author=author)
    run(cog.startgiveaway2(ctx, 0, link))
    assert "at least 1 day" in ctx.sent[0][0]

    run(cog.config.active_giveaways.set(["10_2"]))
    ctx = FakeCtx(guild=guild, author=author)
    run(cog.startgiveaway2(ctx, 1, link))
    assert "already has an active" in ctx.sent[0][0]

    run(cog.config.active_giveaways.set([]))
    run(seed_guild(cog, guild, giveaway_channel=404))  # deleted channel
    ctx = FakeCtx(guild=guild, author=author)
    run(cog.startgiveaway2(ctx, 1, link))
    assert "no longer exists" in ctx.sent[0][0]


def test_fetch_card_info_bad_xml_and_missing_fields():
    cog = make_cog()

    class Resp:
        status = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return None

        async def text(self):
            return "<html>not xml"

    cog._session = MagicMock()
    cog._session.closed = False
    cog._session.get.return_value = Resp()
    assert run(cog.fetch_card_info("1", "1")) is None


# -------------------------------------------------------------- gift sending
class FakeResp:
    def __init__(self, status, text, headers=None):
        self.status, self._text, self.headers = status, text, headers or {}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return None

    async def text(self):
        return self._text


class FakeSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def post(self, url, data=None, headers=None):
        self.calls.append((data, headers))
        return self.responses.pop(0)


def gift_cog(responses):
    cog = make_cog()
    guild = FakeGuild()
    run(seed_guild(cog, guild, nationname="My Nation", password="pw"))
    session = FakeSession(responses)
    cog._get_session = AsyncMock(return_value=session)
    return cog, FakeCtx(guild=guild), session


def test_send_gift_card_happy_path():
    cog, ctx, session = gift_cog([
        FakeResp(200, "<NATION><SUCCESS>tok</SUCCESS></NATION>", {"X-Pin": "pin"}),
        FakeResp(200, "<NATION><SUCCESS>done</SUCCESS></NATION>"),
    ])
    ok, msg = run(cog.send_gift_card(ctx, "10", "2", "Some Nation"))
    assert ok and "some_nation" in msg
    assert session.calls[0][0]["nation"] == "my_nation"
    assert "GiveawayCog" in session.calls[0][1]["User-Agent"]


def test_send_gift_card_prepare_failure_and_rate_limit():
    cog, ctx, _ = gift_cog([FakeResp(403, "<ERROR>bad password</ERROR>")])
    ok, msg = run(cog.send_gift_card(ctx, "10", "2", "x"))
    assert not ok and "403" in msg

    cog, ctx, _ = gift_cog([FakeResp(429, "", {"Retry-After": "30"})])
    ok, msg = run(cog.send_gift_card(ctx, "10", "2", "x"))
    assert not ok and "30s" in msg


def test_send_gift_card_execute_200_with_error_body_is_failure():
    cog, ctx, _ = gift_cog([
        FakeResp(200, "<NATION><SUCCESS>tok</SUCCESS></NATION>", {"X-Pin": "pin"}),
        FakeResp(200, "<ERROR>You do not own that card</ERROR>"),
    ])
    ok, msg = run(cog.send_gift_card(ctx, "10", "2", "x"))
    assert not ok


# ------------------------------------------------------------------- claim
def test_claim_populates_claimed_and_clears_active():
    cog = make_cog()
    guild = FakeGuild()
    cog.config.users[42] = {"wins": [{"cardid": "10", "season": "2"}]}
    run(cog.config.active_giveaways.set(["10_2"]))
    cog.send_gift_card = AsyncMock(return_value=(True, "sent"))
    ctx = FakeCtx(guild=guild, author=FakeMember(42))
    run(cog.claimcards(ctx, destination="dest"))
    assert run(cog.config.claimed_cards()) == ["10_2"]
    assert run(cog.config.active_giveaways()) == []
    assert run(cog.get_all_locked_cards()) == {"10_2"}


def test_concurrent_claims_send_once():
    async def scenario():
        cog = make_cog()
        guild = FakeGuild()
        cog.config.users[42] = {"wins": [{"cardid": "10", "season": "2"}]}
        sends = 0

        async def slow_send(ctx, card_id, season, destination):
            nonlocal sends
            sends += 1
            await asyncio.sleep(0.05)
            return True, "sent"

        cog.send_gift_card = slow_send
        ctx1 = FakeCtx(guild=guild, author=FakeMember(42))
        ctx2 = FakeCtx(guild=guild, author=FakeMember(42))
        await asyncio.gather(
            cog.claimcards(ctx1, destination="a"),
            cog.claimcards(ctx2, destination="b"),
        )
        assert sends == 1
    run(scenario())


def test_end_giveaway_no_entrants_releases_active():
    async def scenario():
        cog = make_cog()
        await cog.config.active_giveaways.set(["10_2"])
        view = GiveawayButtonView(
            None, {"cardid": "10", "season": "2", "name": "X",
                   "category": "common", "market_value": "1"},
            "x", None, datetime.now(timezone.utc))
        message = MagicMock()
        message.id = 123
        message.edit = AsyncMock()
        message.reply = AsyncMock()
        await cog.end_giveaway(
            message, view, datetime.now(timezone.utc) - timedelta(seconds=1))
        assert await cog.config.active_giveaways() == []
        assert "No entrants" in message.reply.call_args[0][0]
    run(scenario())


def test_session_lazy_and_unload_safe():
    cog = make_cog()
    assert cog._session is None  # not created in __init__
    cog.cog_unload()  # no session, no tasks: must not raise

    async def scenario():
        session = await cog._get_session()
        assert not session.closed
        cog.cog_unload()
        await asyncio.sleep(0.05)
        assert session.closed
    run(scenario())
