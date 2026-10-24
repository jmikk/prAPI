import discord
from redbot.core import commands, Config
import aiohttp
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
import random
from discord.ext import tasks
import asyncio


class GiveawayCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.config = Config.get_conf(self, identifier=9006)
        self.config.register_guild(
            giveaway_channel=None,
            log_channel=None,
            scheduled_giveaways=[],
            nationname=None,
            password=None,
            giveaway_host_role=None,  # renamed from "hostrole" to match usage everywhere
        )
        self.config.register_user(wins=[])
        self.config.register_global(claimed_cards=[], active_giveaways=[])
        self.session = aiohttp.ClientSession()
        self.giveaway_tasks = {}
        # self.scheduler.start()

    def cog_unload(self):
        # Close the shared aiohttp session and cancel any running giveaway timers
        # to avoid leaking resources when the cog is reloaded/unloaded.
        self.bot.loop.create_task(self.session.close())
        for task in self.giveaway_tasks.values():
            task.cancel()

    async def log_error(self, ctx, error):
        log_channel_id = await self.config.guild(ctx.guild).log_channel()
        log_channel = ctx.guild.get_channel(log_channel_id) if log_channel_id else None
        if log_channel:
            await log_channel.send(f"Error occurred: {error}")
        await ctx.send("An error occurred. Please reach out to <@207526562331885568> for help.")

    async def end_giveaway(self, message, view, end_time):
        try:
            await discord.utils.sleep_until(end_time)
            await view.disable_all_items()
            await message.edit(view=view)
            entrants = view.get_entrants()
            if entrants:
                winner = random.choice(entrants)
                user_claims = await self.config.user(winner).wins()
                user_claims.append({
                    "message_id": message.id,
                    "cardid": view.card_data["cardid"],
                    "season": view.card_data["season"],
                    "timestamp": int(datetime.now(timezone.utc).timestamp())
                })
                await self.config.user(winner).wins.set(user_claims)
                prefix = await self.bot.get_prefix(message)
                prefix = prefix[0] if isinstance(prefix, list) else prefix
                await message.reply(
                    f"Giveaway ended! Congratulations {winner.mention}, you won the card giveaway! "
                    f"Use `{prefix}claimcards <destination>` to tell Gob where to send your card."
                )
            else:
                await message.reply("Giveaway ended! No entrants.")
        except Exception as e:
            print(f"Error in background giveaway task: {e}")
        finally:
            self.giveaway_tasks.pop(message.id, None)

    @commands.command()
    async def showgiveaways(self, ctx):
        """Show global claimed cards and active giveaways"""
        claimed = await self.config.claimed_cards()
        giveaways = await self.config.active_giveaways()
        embed = discord.Embed(title="Global Giveaway Info")
        embed.add_field(name="Claimed Cards", value=str(claimed) or "None", inline=False)
        embed.add_field(name="Active Giveaways", value=str(giveaways) or "None", inline=False)
        await ctx.send(embed=embed)

    async def get_all_locked_cards(self, guild: discord.Guild = None) -> set:
        """
        Returns a set of all card keys ('cardid_season') that are currently
        either claimed or involved in an active giveaway.
        Can be used externally by other cogs.
        """
        claimed = await self.config.claimed_cards()
        active = await self.config.active_giveaways()

        # Combine both lists into a set to ensure uniqueness and fast lookup
        locked_cards = set(claimed).union(set(active))
        return locked_cards

    @commands.command()
    async def showwins(self, ctx):
        """Show wins for all users, skipping anyone with no wins"""
        all_data = await self.config.all_users()
        embed = discord.Embed(title="All Users' Wins")

        count = 0  # Count how many valid users we found

        for user_id, data in all_data.items():
            wins = data.get("wins", [])
            if not wins:  # Skip if wins is None, empty list, etc.
                continue

            user = ctx.guild.get_member(user_id)
            name = user.display_name if user else f"User ID: {user_id}"
            embed.add_field(name=name, value=str(wins), inline=False)
            count += 1

        if count == 0:
            embed.description = "No users with wins found."

        await ctx.send(embed=embed)

    async def send_gift_card(self, ctx, card_id, season, destination):
        """Helper to send a gift card via NS API."""
        useragent = "Vibonia running Giveaways"
        password = await self.config.guild(ctx.guild).password()
        nationname = await self.config.guild(ctx.guild).nationname()

        if not password or not nationname:
            return False, "Nation name or password not set."

        # Prepare
        prepare_data = {
            "nation": nationname, "c": "giftcard", "cardid": card_id,
            "season": season, "to": destination, "mode": "prepare"
        }
        prepare_headers = {"User-Agent": useragent, "X-Password": password}

        async with self.session.post("https://www.nationstates.net/cgi-bin/api.cgi", data=prepare_data, headers=prepare_headers) as resp:
            text = await resp.text()
            token = self.parse_token(text)
            x_pin = resp.headers.get("X-Pin")

        if not token or not x_pin:
            return False, f"Failed to prepare card: {text}"

        # Execute
        execute_data = {
            "nation": nationname, "c": "giftcard", "cardid": card_id,
            "season": season, "to": destination, "mode": "execute", "token": token
        }
        execute_headers = {"User-Agent": useragent, "X-Pin": x_pin}

        async with self.session.post("https://www.nationstates.net/cgi-bin/api.cgi", data=execute_data, headers=execute_headers) as resp:
            if resp.status == 200:
                return True, f"Successfully sent card {card_id} (S{season}) to {destination}."
            return False, f"Execution failed: {await resp.text()}"

    @commands.command()
    async def claimcards(self, ctx, *, destination: str):
        user_claims = await self.config.user(ctx.author).wins()
        if not user_claims:
            return await ctx.send("You have no unclaimed giveaways.")

        claim = user_claims[0]
        card_id = claim["cardid"]
        season = claim["season"]
        success, message = await self.send_gift_card(ctx, card_id, season, destination)
        if not success:
            return await ctx.send(f"❌ Error sending {card_id}: {message}")

        await ctx.send(f"✅ {message}")

        # Remove the specific claim we just sent (not an arbitrary popped item)
        # and save the remaining list, not a single dict.
        user_claims.remove(claim)
        await self.config.user(ctx.author).wins.set(user_claims)
        await ctx.send(f"You have {len(user_claims)} cards left to claim.")

        card_key = f"{card_id}_{season}"
        active = await self.config.active_giveaways()
        if card_key in active:
            active.remove(card_key)
            await self.config.active_giveaways.set(active)

    @commands.is_owner()
    @commands.command()
    async def setnation(self, ctx, *, nationname: str):
        await self.config.guild(ctx.guild).nationname.set(nationname)
        await ctx.send(f"Nation name set to: {nationname}")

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
        await ctx.send(f"Password has been set for **{guild.name}**.")

    def parse_token(self, text):
        try:
            root = ET.fromstring(text)
            return root.findtext("SUCCESS")
        except ET.ParseError:
            return None

    @commands.command()
    @commands.admin_or_permissions(administrator=True)
    async def setgiveawaychannel2(self, ctx, channel: discord.TextChannel = None):
        """Set the channel where giveaways will be posted."""
        if not channel:
            channel = ctx.channel  # Default to the channel the command was run in

        await self.config.guild(ctx.guild).giveaway_channel.set(channel.id)
        await ctx.send(f"Giveaway channel set to {channel.mention}.")

    @commands.command()
    async def startgiveaway2(self, ctx, length_in_days: int, card_link: str, role: discord.Role = None):
        """Start a giveaway for a specific card and role."""
        try:
            host_role_id = await self.config.guild(ctx.guild).giveaway_host_role()

            if not host_role_id:
                return await ctx.send("Please set a giveaway host role with setgiveawayhostrole")
            if host_role_id not in [r.id for r in ctx.author.roles]:
                host_role = ctx.guild.get_role(host_role_id)
                mention = host_role.mention if host_role else "the Giveaway Host role"
                return await ctx.send(f"You do not have permission to start giveaways. Required: {mention}")

            channel_id = await self.config.guild(ctx.guild).giveaway_channel()
            if not channel_id:
                return await ctx.send("Giveaway channel not set. Use `setgiveawaychannel2` first.")

            card_id, season = self.parse_card_link(card_link)
            if not card_id or not season:
                return await ctx.send("Invalid card link format.")

            card_data = await self.fetch_card_info(card_id, season)
            if not card_data:
                return await ctx.send("Failed to fetch card info from NationStates API.")

            # Use timezone-aware UTC time and drop the arbitrary -5 hours offset
            end_time = datetime.now(timezone.utc) + timedelta(days=length_in_days)
            channel = ctx.guild.get_channel(channel_id)
            role_id = role.id if role else None

            view = GiveawayButtonView(role_id, card_data, card_link, role, end_time)
            message = await channel.send(embed=view.create_embed(), view=view)
            view.message = message

            task = self.bot.loop.create_task(self.end_giveaway(message, view, end_time))
            self.giveaway_tasks[message.id] = task

            await ctx.send(f"Giveaway started in {channel.mention} and will end <t:{int(end_time.timestamp())}:R>.")
            card_key = f"{card_id}_{season}"

            active = await self.config.active_giveaways()
            active.append(card_key)
            await self.config.active_giveaways.set(active)

        except Exception as e:
            await self.log_error(ctx, str(e))
            raise e  # Temporarily remove or keep this raise to see traceback errors in your console terminal!

    def parse_card_link(self, link):
        try:
            parts = link.split("card=")[1].split("/")
            card_id = parts[0]
            season = parts[1].replace("season=", "")
            return card_id, season
        except (IndexError, ValueError):
            return None, None

    async def fetch_card_info(self, card_id, season):
        url = f"https://www.nationstates.net/cgi-bin/api.cgi?q=card+info;cardid={card_id};season={season}"
        headers = {"User-Agent": "9007"}
        # Reuse the cog's shared session instead of opening a new one per call.
        async with self.session.get(url, headers=headers) as response:
            if response.status != 200:
                return None
            data = await response.text()
            root = ET.fromstring(data)
            return {
                "cardid": root.findtext("CARDID"),
                "name": root.findtext("NAME"),
                "season": root.findtext("SEASON"),
                "category": root.findtext("CATEGORY"),
                "flag": root.findtext("FLAG"),
                "market_value": root.findtext("MARKET_VALUE")
            }

    @commands.command()
    @commands.has_role(1430606048682704896)
    async def cancel_giveaway(self, ctx, cardid: int, season: int):
        """Cancel an active giveaway for a specific card ID and season."""
        card_key = f"{cardid}_{season}"
        active = await self.config.active_giveaways()
        if card_key in active:
            active.remove(card_key)
            await self.config.active_giveaways.set(active)
            await ctx.send(f"Giveaway for card ID {cardid} season {season} has been canceled.")
        else:
            await ctx.send("No active giveaway found for that card.")

    @commands.command()
    async def rng(self, ctx, min_num: int = 1, max_num: int = 100):
        """Generate a fun and flashy random number between two values (default: 1–100)."""

        if min_num >= max_num:
            return await ctx.send("⚠️ Make sure your minimum is less than your maximum!")

        number = random.randint(min_num, max_num)

        # Emojis to make it flashy
        spin_emojis = ["🎲", "🎰", "🔮", "🎯", "✨", "🎉", "🎇"]

        embed = discord.Embed(
            title="🎲 Random Number Generator 🎲",
            description=f"Rolling a number between **{min_num}** and **{max_num}**...",
            color=discord.Color.blurple()
        )
        embed.set_footer(text="Good luck!")
        message = await ctx.send(embed=embed)

        # Simulate a rolling effect
        for i in range(5):
            embed.description = f"{random.choice(spin_emojis)} Rolling..."
            await message.edit(embed=embed)
            await asyncio.sleep(0.6)

        # Reveal the result
        embed = discord.Embed(
            title="🎉 Your Number is In! 🎉",
            description=f"✨ **{number}** ✨",
            color=discord.Color.gold()
        )
        embed.set_footer(text="Try your luck again anytime!")
        await message.edit(embed=embed)

    @commands.command()
    async def potsgiveaway(self, ctx, cardid: int, season: int, *, destination: str):
        """
        Manually gift a card to a specific nation.
        Usage: [prefix]potsgiveaway [cardid] [season] [nation_name]
        """
        # 1. Check for the configured host role
        host_role_id = await self.config.guild(ctx.guild).giveaway_host_role()

        if not host_role_id:
            return await ctx.send("The Giveaway Host role has not been set yet. Please use `setgiveawayhostrole`.")

        # 2. Validate user has the role
        role = ctx.guild.get_role(host_role_id)

        if role and role not in ctx.author.roles:
            return await ctx.send(f"You do not have permission to use this. Required role: {role.mention}")

        async with ctx.typing():
            success, message = await self.send_gift_card(ctx, cardid, season, destination)
            if success:
                await ctx.send(f"✅ {message}")
            else:
                await ctx.send(f"❌ {message}")


class GiveawayButtonView(discord.ui.View):
    def __init__(self, role_id, card_data, card_link, role, end_time):
        super().__init__(timeout=None)
        self.entrants = set()
        self.role_id = role_id
        self.card_data = card_data
        self.card_link = card_link
        self.role = role
        self.end_time = end_time
        self.message = None

    @discord.ui.button(label="Enter Giveaway", style=discord.ButtonStyle.green)
    async def enter(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.role_id and self.role_id not in [role.id for role in interaction.user.roles]:
            await interaction.response.send_message("You don't have the required role to enter.", ephemeral=True)
            return
        self.entrants.add(interaction.user)
        await interaction.response.send_message("You've entered the giveaway!", ephemeral=True)
        if self.message:
            await self.message.edit(embed=self.create_embed(), view=self)

    def get_entrants(self):
        return list(self.entrants)

    async def disable_all_items(self):
        for item in self.children:
            item.disabled = True
        self.stop()

    def build_card_thumbnail_url(self, name: str, season: str, cardid: str) -> str:
        formatted_name = name.lower().replace(" ", "_")
        return f"https://www.nationstates.net/images/cards/s{season}/uploads/{formatted_name}__{cardid}"

    def create_embed(self):
        embed = discord.Embed(
            title=f"Giveaway: {self.card_data['name']} ({self.card_data['category'].title()} Season:{self.card_data['season']})",
            description=f"A {self.card_data['category'].title()} card is up for grabs!",
            url=self.card_link,
            color=discord.Color.gold()
        )
        eligible_role = self.role.mention if self.role else "Everyone"
        embed.add_field(name="Market Value", value=f"{self.card_data['market_value']}", inline=True)
        embed.add_field(name="Eligible Role", value=eligible_role, inline=True)
        embed.add_field(name="Ends", value=f"<t:{int(self.end_time.timestamp())}:R>", inline=False)
        embed.add_field(name="Entrants", value=str(len(self.entrants)), inline=False)
        embed.set_footer(text="Click the button to enter!")
        thumbnail_url = self.build_card_thumbnail_url(self.card_data["name"], self.card_data["season"], self.card_data["cardid"])
        embed.set_thumbnail(url=thumbnail_url)
        return embed
