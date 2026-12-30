import asyncio
import random
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

import aiohttp
import discord
from redbot.core import Config, commands

from .helpers import (
    card_key,
    embed_fields,
    format_win,
    normalize_nation,
    parse_card_link,
    parse_success_token,
    retry_after_seconds,
    truncate,
)

NS_API_URL = "https://www.nationstates.net/cgi-bin/api.cgi"
# NationStates requires a descriptive User-Agent identifying the script/owner.
USER_AGENT = "Vibonia running Giveaways (GiveawayCog for Red-DiscordBot)"
MAX_GIVEAWAY_DAYS = 365


class GiveawayCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        # NOTE: identifier left as-is; changing it would orphan existing data.
        self.config = Config.get_conf(self, identifier=9006)
        self.config.register_guild(
            giveaway_channel=None,
            log_channel=None,
            scheduled_giveaways=[],
            nationname=None,
            password=None,
            giveaway_host_role=None,
        )
        self.config.register_user(wins=[])
        self.config.register_global(claimed_cards=[], active_giveaways=[])
        # Created lazily inside async context; aiohttp sessions must not be
        # created in __init__ (no running loop guaranteed there).
        self._session = None
        self.giveaway_tasks = {}   # message_id -> asyncio.Task
        self.giveaway_views = {}   # message_id -> GiveawayButtonView
        self.giveaway_cards = {}   # message_id -> "cardid_season"
        # Serialises claims so two concurrent $claimcards can't both send
        # the same card; serialises active/claimed list edits so concurrent
        # commands don't lose each other's updates.
        self._claim_lock = asyncio.Lock()
        self._state_lock = asyncio.Lock()

    # ------------------------------------------------------------------ util

    async def _get_session(self):
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=30)
            )
        return self._session

    def cog_unload(self):
        for task in list(self.giveaway_tasks.values()):
            task.cancel()
        self.giveaway_tasks.clear()
        self.giveaway_views.clear()
        self.giveaway_cards.clear()
        session, self._session = self._session, None
        if session is not None and not session.closed:
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                loop = getattr(self.bot, "loop", None)
            if loop is not None and not loop.is_closed():
                loop.create_task(session.close())

    async def log_error(self, ctx, error):
        error = truncate(error, 1500)
        try:
            if ctx.guild is not None:
                log_channel_id = await self.config.guild(ctx.guild).log_channel()
                log_channel = (
                    ctx.guild.get_channel(log_channel_id) if log_channel_id else None
                )
                if log_channel is not None:
                    await log_channel.send(f"Error occurred: {error}")
        except Exception:
            pass  # logging must never mask the original error
        try:
            await ctx.send(
                "An error occurred. Please reach out to <@207526562331885568> for help."
            )
        except Exception:
            pass

    def _user_config(self, user_id):
        # user_from_id works even if the winner has left the server.
        if hasattr(self.config, "user_from_id"):
            return self.config.user_from_id(int(user_id))
        return self.config.user(discord.Object(id=int(user_id)))

    async def _reserve_active(self, key):
        """Atomically add key to active_giveaways. False if already active."""
        async with self._state_lock:
            active = await self.config.active_giveaways()
            if key in active:
                return False
            active.append(key)
            await self.config.active_giveaways.set(active)
            return True

    async def _release_active(self, key):
        async with self._state_lock:
            active = await self.config.active_giveaways()
            if key in active:
                active.remove(key)
                await self.config.active_giveaways.set(active)

    async def _mark_claimed(self, key):
        """Record a card as claimed (sent) and no longer active."""
        async with self._state_lock:
            claimed = await self.config.claimed_cards()
            if key not in claimed:
                claimed.append(key)
                await self.config.claimed_cards.set(claimed)
            active = await self.config.active_giveaways()
            if key in active:
                active.remove(key)
                await self.config.active_giveaways.set(active)

    async def _is_host(self, ctx):
        """(ok, error_message) for the configured giveaway host role.

        Compares role IDs directly, so a deleted host role fails closed
        instead of letting everyone through.
        """
        host_role_id = await self.config.guild(ctx.guild).giveaway_host_role()
        if not host_role_id:
            return False, (
                "The Giveaway Host role has not been set yet. "
                "Please use `setgiveawayhostrole`."
            )
        if host_role_id in [r.id for r in ctx.author.roles]:
            return True, None
        host_role = ctx.guild.get_role(host_role_id)
        mention = host_role.mention if host_role else "the Giveaway Host role"
        return False, f"You do not have permission to do this. Required: {mention}"

    # ------------------------------------------------------------- lifecycle

    async def end_giveaway(self, message, view, end_time):
        key = card_key(view.card_data.get("cardid"), view.card_data.get("season"))
        try:
            await discord.utils.sleep_until(end_time)
            view.disable_all_items()
            try:
                await message.edit(embed=view.create_embed(final=True), view=view)
            except discord.HTTPException:
                pass  # message deleted etc.; still pick/record a winner
            entrant_ids = view.get_entrants()
            if entrant_ids:
                winner_id = random.choice(entrant_ids)
                wins = await self._user_config(winner_id).wins()
                wins.append({
                    "message_id": message.id,
                    "cardid": view.card_data["cardid"],
                    "season": view.card_data["season"],
                    "timestamp": int(datetime.now(timezone.utc).timestamp()),
                })
                await self._user_config(winner_id).wins.set(wins)
                # Card stays in active_giveaways (locked) until the winner
                # claims it or a host cancels, so it can't be re-given away
                # in the meantime. claimcards moves it to claimed_cards.
                try:
                    prefix = await self.bot.get_prefix(message)
                except Exception:
                    prefix = "$"
                prefix = prefix[0] if isinstance(prefix, list) and prefix else prefix
                try:
                    await message.reply(
                        f"Giveaway ended! Congratulations <@{winner_id}>, you won "
                        f"the card giveaway! Use `{prefix}claimcards <destination>` "
                        f"to tell Gob where to send your card."
                    )
                except discord.HTTPException:
                    pass
            else:
                await self._release_active(key)
                try:
                    await message.reply("Giveaway ended! No entrants.")
                except discord.HTTPException:
                    pass
        except asyncio.CancelledError:
            raise
        except Exception as e:
            print(f"Error in background giveaway task: {e}")
        finally:
            self.giveaway_tasks.pop(message.id, None)
            self.giveaway_views.pop(message.id, None)
            self.giveaway_cards.pop(message.id, None)

    # -------------------------------------------------------------- commands

    @commands.command()
    async def showgiveaways(self, ctx):
        """Show global claimed cards and active giveaways"""
        claimed = await self.config.claimed_cards()
        giveaways = await self.config.active_giveaways()
        embed = discord.Embed(title="Global Giveaway Info")
        budget = 6000 - len(embed.title)
        sections = (("Claimed Cards", claimed), ("Active Giveaways", giveaways))
        for index, (title, items) in enumerate(sections):
            # Split the remaining budget so a huge first list can't crowd
            # the second one out of the embed entirely.
            share = budget // (len(sections) - index)
            fields = embed_fields(
                title, list(items),
                max_fields=25 - len(embed.fields),
                char_budget=share,
            )
            if not fields:
                embed.add_field(name=title, value="None", inline=False)
                budget -= len(title) + len("None")
            for name, value in fields:
                embed.add_field(name=name, value=value, inline=False)
                budget -= len(name) + len(value)
        await ctx.send(embed=embed)

    async def get_all_locked_cards(self, guild: discord.Guild = None) -> set:
        """
        Returns a set of all card keys ('cardid_season') that are currently
        either claimed or involved in an active giveaway.
        Can be used externally by other cogs.
        """
        claimed = await self.config.claimed_cards()
        active = await self.config.active_giveaways()
        return set(claimed).union(set(active))

    @commands.command()
    async def showwins(self, ctx):
        """Show wins for all users, skipping anyone with no wins"""
        all_data = await self.config.all_users()
        embed = discord.Embed(title="All Users' Wins")
        budget = 6000 - len(embed.title) - 100  # room for the footer
        shown_users = 0
        total_users = 0

        for user_id, data in all_data.items():
            wins = (data or {}).get("wins") or []
            if not wins:
                continue
            total_users += 1
            if len(embed.fields) >= 25 or budget <= 0:
                continue
            try:
                uid = int(user_id)
            except (TypeError, ValueError):
                uid = None
            member = ctx.guild.get_member(uid) if (ctx.guild and uid) else None
            user = member or (self.bot.get_user(uid) if uid else None)
            name = user.display_name if user else f"User ID: {user_id}"
            fields = embed_fields(
                name, [format_win(w) for w in wins],
                max_fields=25 - len(embed.fields),
                char_budget=budget,
            )
            for fname, value in fields:
                embed.add_field(name=fname, value=value, inline=False)
                budget -= len(fname) + len(value)
            if fields:
                shown_users += 1

        if total_users == 0:
            embed.description = "No users with wins found."
        elif shown_users < total_users:
            embed.set_footer(
                text=f"Showing {shown_users} of {total_users} users with wins."
            )
        await ctx.send(embed=embed)

    # -------------------------------------------------------- NationStates

    async def send_gift_card(self, ctx, card_id, season, destination):
        """Helper to send a gift card via NS API. Returns (ok, message)."""
        password = await self.config.guild(ctx.guild).password()
        nationname = await self.config.guild(ctx.guild).nationname()
        if not password or not nationname:
            return False, "Nation name or password not set."
        nationname = normalize_nation(nationname)
        destination = normalize_nation(destination)
        if not destination:
            return False, "Destination nation is empty."

        session = await self._get_session()
        base = {
            "nation": nationname, "c": "giftcard", "cardid": str(card_id),
            "season": str(season), "to": destination,
        }
        try:
            async with session.post(
                NS_API_URL,
                data={**base, "mode": "prepare"},
                headers={"User-Agent": USER_AGENT, "X-Password": password},
            ) as resp:
                text = await resp.text()
                status = resp.status
                x_pin = resp.headers.get("X-Pin")
                retry = retry_after_seconds(resp.headers)
            if status == 429:
                wait = f" Try again in {retry}s." if retry else " Try again shortly."
                return False, f"NationStates rate-limited the request.{wait}"
            if status != 200:
                return False, f"Failed to prepare card (HTTP {status}): {truncate(text, 500)}"
            token = parse_success_token(text)
            if not token or not x_pin:
                return False, f"Failed to prepare card: {truncate(text, 500)}"

            async with session.post(
                NS_API_URL,
                data={**base, "mode": "execute", "token": token},
                headers={"User-Agent": USER_AGENT, "X-Pin": x_pin},
            ) as resp:
                text = await resp.text()
                status = resp.status
                retry = retry_after_seconds(resp.headers)
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            return False, f"Could not reach NationStates API: {e}"

        if status == 429:
            wait = f" Try again in {retry}s." if retry else " Try again shortly."
            return False, f"NationStates rate-limited the request.{wait}"
        # HTTP 200 alone is not success: NS returns error XML with 200s.
        if status != 200 or parse_success_token(text) is None:
            return False, f"Execution failed (HTTP {status}): {truncate(text, 500)}"
        return True, f"Successfully sent card {card_id} (S{season}) to {destination}."

    def parse_token(self, text):
        return parse_success_token(text)

    async def fetch_card_info(self, card_id, season):
        url = f"{NS_API_URL}?q=card+info;cardid={card_id};season={season}"
        session = await self._get_session()
        try:
            async with session.get(url, headers={"User-Agent": USER_AGENT}) as resp:
                if resp.status != 200:
                    return None
                data = await resp.text()
        except (aiohttp.ClientError, asyncio.TimeoutError):
            return None
        try:
            root = ET.fromstring(data)
        except ET.ParseError:
            return None
        card = {
            "cardid": root.findtext("CARDID"),
            "name": root.findtext("NAME"),
            "season": root.findtext("SEASON"),
            "category": root.findtext("CATEGORY"),
            "flag": root.findtext("FLAG"),
            "market_value": root.findtext("MARKET_VALUE"),
        }
        if not card["cardid"] or not card["name"] or not card["season"]:
            return None
        card["category"] = card["category"] or "Unknown"
        card["market_value"] = card["market_value"] or "Unknown"
        return card

    def parse_card_link(self, link):
        return parse_card_link(link)

    # ------------------------------------------------------------ claiming

    @commands.guild_only()
    @commands.command()
    async def claimcards(self, ctx, *, destination: str):
        # Hold the lock across read -> send -> bookkeeping so a second
        # concurrent invocation re-reads wins only after the first claim
        # has been removed, and can't send the same card twice.
        async with self._claim_lock:
            user_claims = await self.config.user(ctx.author).wins()
            if not user_claims:
                return await ctx.send("You have no unclaimed giveaways.")

            claim = user_claims[0]
            if not isinstance(claim, dict) or "cardid" not in claim or "season" not in claim:
                return await ctx.send(
                    "Your oldest win record looks corrupted; please ask a host for help."
                )
            card_id, season = claim["cardid"], claim["season"]
            success, message = await self.send_gift_card(ctx, card_id, season, destination)
            if not success:
                return await ctx.send(f"❌ Error sending {card_id}: {message}")

            await ctx.send(f"✅ {message}")
            try:
                user_claims.remove(claim)
                await self.config.user(ctx.author).wins.set(user_claims)
                await self._mark_claimed(card_key(card_id, season))
            except Exception:
                # Card is sent; don't invite a retry that would fail/confuse.
                return await ctx.send(
                    "Card sent, but updating the records failed — "
                    "please tell a giveaway host before claiming again."
                )
            await ctx.send(f"You have {len(user_claims)} cards left to claim.")

    # --------------------------------------------------------------- setup

    @commands.guild_only()
    @commands.is_owner()
    @commands.command()
    async def setnation(self, ctx, *, nationname: str):
        await self.config.guild(ctx.guild).nationname.set(nationname)
        await ctx.send(f"Nation name set to: {nationname}")

    @commands.guild_only()
    @commands.is_owner()
    @commands.command()
    async def setgiveawayhostrole(self, ctx, role: discord.Role):
        """Set the role required to start giveaways."""
        await self.config.guild(ctx.guild).giveaway_host_role.set(role.id)
        await ctx.send(f"Giveaway Host role set to {role.mention}.")

    @commands.is_owner()
    @commands.command()
    async def setpassword(self, ctx, guild_id: int, *, password: str):
        guild = self.bot.get_guild(guild_id)
        if guild is None:
            await ctx.send("Guild not found.")
            return
        await self.config.guild(guild).password.set(password)
        # Don't leave the password sitting in channel history. (In DMs the
        # bot can't delete the user's message; it's private there anyway.)
        deleted = False
        if ctx.guild is not None:
            try:
                await ctx.message.delete()
                deleted = True
            except (discord.HTTPException, AttributeError):
                pass
        note = "" if (deleted or ctx.guild is None) else (
            " I couldn't delete your command message — please delete it "
            "yourself so the password isn't left in channel history."
        )
        await ctx.send(f"Password has been set for **{guild.name}**.{note}")

    @commands.guild_only()
    @commands.admin_or_permissions(administrator=True)
    @commands.command()
    async def setgiveawaychannel2(self, ctx, channel: discord.TextChannel = None):
        """Set the channel where giveaways will be posted."""
        if channel is None:
            channel = ctx.channel
        if not isinstance(channel, (discord.TextChannel, discord.Thread)):
            return await ctx.send("Giveaways need a text channel.")
        await self.config.guild(ctx.guild).giveaway_channel.set(channel.id)
        await ctx.send(f"Giveaway channel set to {channel.mention}.")

    @commands.guild_only()
    @commands.admin_or_permissions(administrator=True)
    @commands.command()
    async def setlogchannel(self, ctx, channel: discord.TextChannel = None):
        """Set the channel giveaway errors are logged to."""
        if channel is None:
            channel = ctx.channel
        if not isinstance(channel, (discord.TextChannel, discord.Thread)):
            return await ctx.send("The log channel needs to be a text channel.")
        await self.config.guild(ctx.guild).log_channel.set(channel.id)
        await ctx.send(f"Log channel set to {channel.mention}.")

    # ------------------------------------------------------------ giveaway

    @commands.guild_only()
    @commands.command()
    async def startgiveaway2(self, ctx, length_in_days: int, card_link: str,
                             role: discord.Role = None):
        """Start a giveaway for a specific card and role."""
        try:
            if length_in_days <= 0:
                return await ctx.send("Giveaway length must be at least 1 day.")
            if length_in_days > MAX_GIVEAWAY_DAYS:
                return await ctx.send(
                    f"Giveaway length can't be more than {MAX_GIVEAWAY_DAYS} days."
                )

            ok, error = await self._is_host(ctx)
            if not ok:
                return await ctx.send(error)

            channel_id = await self.config.guild(ctx.guild).giveaway_channel()
            if not channel_id:
                return await ctx.send(
                    "Giveaway channel not set. Use `setgiveawaychannel2` first."
                )
            channel = ctx.guild.get_channel(channel_id)
            if channel is None or not hasattr(channel, "send"):
                return await ctx.send(
                    "The configured giveaway channel no longer exists. "
                    "Set a new one with `setgiveawaychannel2`."
                )
            me = ctx.guild.me
            if me is not None and hasattr(channel, "permissions_for"):
                perms = channel.permissions_for(me)
                if not (perms.send_messages and perms.embed_links):
                    return await ctx.send(
                        f"I can't post embeds in {channel.mention} "
                        "(need Send Messages + Embed Links)."
                    )

            card_id, season = self.parse_card_link(card_link)
            if not card_id or not season:
                return await ctx.send("Invalid card link format.")

            key = card_key(card_id, season)
            card_data = await self.fetch_card_info(card_id, season)
            if not card_data:
                return await ctx.send("Failed to fetch card info from NationStates API.")

            # Reserve before posting so a duplicate can't slip in between
            # the check and the bookkeeping; roll back if posting fails.
            if not await self._reserve_active(key):
                return await ctx.send(
                    "That card already has an active (or unclaimed) giveaway."
                )
            end_time = datetime.now(timezone.utc) + timedelta(days=length_in_days)
            view = GiveawayButtonView(
                role.id if role else None, card_data, card_link, role, end_time
            )
            try:
                message = await channel.send(embed=view.create_embed(), view=view)
            except Exception:
                await self._release_active(key)
                raise
            view.message = message
            self.giveaway_views[message.id] = view
            self.giveaway_cards[message.id] = key
            self.giveaway_tasks[message.id] = asyncio.create_task(
                self.end_giveaway(message, view, end_time)
            )
            await ctx.send(
                f"Giveaway started in {channel.mention} and will end "
                f"<t:{int(end_time.timestamp())}:R>."
            )
        except Exception as e:
            await self.log_error(ctx, str(e))

    @commands.guild_only()
    @commands.command()
    async def cancel_giveaway(self, ctx, cardid: int, season: int):
        """Cancel an active giveaway for a specific card ID and season."""
        is_admin = ctx.author.guild_permissions.administrator
        if not is_admin:
            ok, error = await self._is_host(ctx)
            if not ok:
                return await ctx.send(error)

        key = card_key(cardid, season)
        active = await self.config.active_giveaways()
        if key not in active:
            return await ctx.send("No active giveaway found for that card.")

        # Stop the running timer and disable the button, not just the config.
        for message_id, msg_key in list(self.giveaway_cards.items()):
            if msg_key != key:
                continue
            task = self.giveaway_tasks.pop(message_id, None)
            if task is not None:
                task.cancel()
            view = self.giveaway_views.pop(message_id, None)
            self.giveaway_cards.pop(message_id, None)
            if view is not None:
                view.disable_all_items()
                if view.message is not None:
                    try:
                        await view.message.edit(view=view)
                    except discord.HTTPException:
                        pass
                    try:
                        await view.message.reply("This giveaway was cancelled.")
                    except discord.HTTPException:
                        pass
        await self._release_active(key)
        await ctx.send(
            f"Giveaway for card ID {cardid} season {season} has been canceled."
        )

    @commands.guild_only()
    @commands.command()
    async def potsgiveaway(self, ctx, cardid: int, season: int, *, destination: str):
        """
        Manually gift a card to a specific nation.
        Usage: [prefix]potsgiveaway [cardid] [season] [nation_name]
        """
        ok, error = await self._is_host(ctx)
        if not ok:
            return await ctx.send(error)

        async with ctx.typing():
            success, message = await self.send_gift_card(ctx, cardid, season, destination)
        if success:
            await self._mark_claimed(card_key(cardid, season))
            await ctx.send(f"✅ {message}")
        else:
            await ctx.send(f"❌ {message}")

    # ----------------------------------------------------------------- fun

    @commands.command()
    async def rng(self, ctx, min_num: int = 1, max_num: int = 100):
        """Generate a fun and flashy random number between two values (default: 1–100)."""
        if min_num >= max_num:
            return await ctx.send("⚠️ Make sure your minimum is less than your maximum!")

        number = random.randint(min_num, max_num)
        spin_emojis = ["🎲", "🎰", "🔮", "🎯", "✨", "🎉", "🎇"]
        embed = discord.Embed(
            title="🎲 Random Number Generator 🎲",
            description=f"Rolling a number between **{min_num}** and **{max_num}**...",
            color=discord.Color.blurple(),
        )
        embed.set_footer(text="Good luck!")
        message = await ctx.send(embed=embed)
        try:
            for _ in range(5):
                embed.description = f"{random.choice(spin_emojis)} Rolling..."
                await message.edit(embed=embed)
                await asyncio.sleep(0.6)
            embed = discord.Embed(
                title="🎉 Your Number is In! 🎉",
                description=f"✨ **{number}** ✨",
                color=discord.Color.gold(),
            )
            embed.set_footer(text="Try your luck again anytime!")
            await message.edit(embed=embed)
        except discord.HTTPException:
            pass  # message deleted mid-roll; nothing useful left to do


class GiveawayButtonView(discord.ui.View):
    def __init__(self, role_id, card_data, card_link, role, end_time):
        super().__init__(timeout=None)
        self.entrant_ids = set()
        self.role_id = role_id
        self.card_data = card_data or {}
        self.card_link = card_link
        self.role = role
        self.end_time = end_time
        self.message = None

    @discord.ui.button(
        label="Enter Giveaway",
        style=discord.ButtonStyle.green,
        custom_id="giveawaycog:enter",
    )
    async def enter(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.role_id:
            role_ids = [r.id for r in getattr(interaction.user, "roles", []) or []]
            if self.role_id not in role_ids:
                await interaction.response.send_message(
                    "You don't have the required role to enter.", ephemeral=True
                )
                return
        if interaction.user.id in self.entrant_ids:
            await interaction.response.send_message(
                "You're already entered in this giveaway!", ephemeral=True
            )
            return
        self.entrant_ids.add(interaction.user.id)
        await interaction.response.send_message(
            "You've entered the giveaway!", ephemeral=True
        )
        # Live entrant count: edit the giveaway message on each entry.
        # Fine for small servers; a failed edit (deleted message, rate
        # limit) must not undo the entry.
        if self.message is not None:
            try:
                await self.message.edit(embed=self.create_embed(), view=self)
            except discord.HTTPException:
                pass

    def get_entrants(self):
        """Entrant user IDs (IDs, not Member objects, so leaving the server
        or a stale cache can't break winner selection)."""
        return list(self.entrant_ids)

    def disable_all_items(self):
        for item in self.children:
            item.disabled = True
        self.stop()

    def build_card_thumbnail_url(self, name, season, cardid):
        if not name or not season or not cardid:
            return None
        formatted_name = quote(str(name).lower().replace(" ", "_"), safe="_-")
        return (
            f"https://www.nationstates.net/images/cards/s{season}"
            f"/uploads/{formatted_name}__{cardid}"
        )

    def create_embed(self, final=False):
        name = self.card_data.get("name") or "Unknown card"
        category = (self.card_data.get("category") or "Unknown").title()
        season = self.card_data.get("season") or "?"
        embed = discord.Embed(
            title=truncate(f"Giveaway: {name} ({category} Season:{season})", 256),
            description=f"A {category} card is up for grabs!",
            url=self.card_link,
            color=discord.Color.gold(),
        )
        eligible_role = self.role.mention if self.role else "Everyone"
        embed.add_field(
            name="Market Value",
            value=str(self.card_data.get("market_value") or "Unknown"),
            inline=True,
        )
        embed.add_field(name="Eligible Role", value=eligible_role, inline=True)
        embed.add_field(
            name="Ends", value=f"<t:{int(self.end_time.timestamp())}:R>", inline=False
        )
        embed.add_field(
            name="Entrants",
            value=str(len(self.entrant_ids)),
            inline=False,
        )
        embed.set_footer(text="Click the button to enter!")
        thumbnail_url = self.build_card_thumbnail_url(
            self.card_data.get("name"),
            self.card_data.get("season"),
            self.card_data.get("cardid"),
        )
        if thumbnail_url:
            embed.set_thumbnail(url=thumbnail_url)
        return embed
