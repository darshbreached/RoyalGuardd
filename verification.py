"""
cogs/verification.py
---------------------
Roblox OAuth2 verification system.

/forceverify lets staff manually link a Discord user to a Roblox account,
bypassing the OAuth flow entirely - for cases where a member's browser/
network can't complete verification normally. Gated at admin level 50.
Logged to the same per-guild verification webhook as normal verifications,
clearly flagged as a manual override.

/unverify (admin level 50) removes a member's Roblox link, takes back their
verified roles (setup -> Verified Roles) and any timezone role, and gives back
the Non-Verified role if one is configured. Roles that come from rankbinds are
NOT touched. Logged to the same verification webhook.

The panel posted by /panel verification uses VerificationView below:
"Verify via ROBLOX Login" (switched off - flip OAUTH_LOGIN_ENABLED to bring it
back), "Verify via ROBLOX Ticket" (hands off to
cogs/ticketverify.py; already-verified members get the same "Is this your ROBLOX
account?" Yes/No as the Login button, and No opens a ticket to re-verify),
"Verify via Discord Connection", "Verify via ROBLOX Game" and "Update Roles".
Panels that were posted BEFORE a change keep their old buttons until
/panel verification is run again.

"Verify via Discord Connection": shows the same "Begin Verification" message as
the Login flow. The member opens the link, logs in with Discord (identify +
connections scopes) and the website (website/routes/discordconnect.py) saves
the Roblox account linked in Discord. The website also queues a document in the
`pending_role_sync` collection; the loop in the Verification cog below picks it
up every few seconds and syncs the member's roles. No Done button.

"Verify via ROBLOX Game": the member types their Roblox username in a popup
("What is your ROBLOX username?"), confirms "Is this your ROBLOX account?"
(Yes/No), then gets the game link + a Done button. They join the game on that
account, confirm "IS THIS YOU?" there, are kicked with a message, then press
Done here. The pending game request is only created after they press Yes.
The button is only enabled when ROBLOX_VERIFY_GAME_URL is set (Railway env var
on the bot services). The game talks to website/routes/gameverify.py.

Every "sync roles" action (the Update Roles buttons and /forceverify) also
assigns a timezone role based on the country/region captured during
verification - see utils/timezones.py for the country->label mapping and
its accuracy limitations. Assignment is by exact role NAME match
(e.g. a role literally named "EST"), same convention as verified_roles/
extra_roles - if the guild hasn't created that role, it's silently skipped.
"""

import asyncio
import os
import re
import time
import aiohttp
import discord
from discord import app_commands
from discord.ext import commands, tasks
import secrets
from urllib.parse import quote
from pymongo import MongoClient

from database.mongodb import db
from utils import embeds
from utils.permissions import require_level
from utils import roblox
from utils.timezones import get_timezone_label, all_timezone_labels
from cogs.update import sync_member_roles
from utils.roblox import RobloxAPIError
from config import settings

WEBSITE_BASE_URL = os.getenv("WEBSITE_BASE_URL", "https://your-railway-app.up.railway.app")

GAME_URL = os.getenv("ROBLOX_VERIFY_GAME_URL", "").strip()

OAUTH_LOGIN_ENABLED = False  # True turns "Verify via ROBLOX Login" back on
GAME_VERIFY_ENABLED = bool(GAME_URL)  # on automatically once ROBLOX_VERIFY_GAME_URL is set
print(f"[VERIFICATION] game url set: {bool(GAME_URL)}")

_ALL_TZ_LABELS = all_timezone_labels()

# ---------------------------------------------------------------------- #
# pending_role_sync (written by website/routes/discordconnect.py)
# ---------------------------------------------------------------------- #

_sync_client = None


def _pending_sync_col():
    global _sync_client
    if _sync_client is None:
        uri = getattr(settings, "MONGODB_URI", None) or os.getenv("MONGODB_URI")
        _sync_client = MongoClient(uri)
    name = getattr(settings, "MONGODB_DB_NAME", None) or os.getenv("MONGODB_DB_NAME", "royalguard")
    return _sync_client[name]["pending_role_sync"]


def _claim_pending_sync(guild_ids):
    """Atomically claims one fresh pending sync for a guild this bot is in."""
    return _pending_sync_col().find_one_and_update(
        {
            "status": "pending",
            "guild_id": {"$in": guild_ids},
            "created_at": {"$gt": time.time() - 600},
        },
        {"$set": {"status": "processing", "claimed_at": time.time()}},
    )


def _finish_pending_sync(doc_id, status):
    _pending_sync_col().update_one({"_id": doc_id}, {"$set": {"status": status, "finished_at": time.time()}})


async def _apply_timezone_role(guild: discord.Guild, member: discord.Member, verification: dict) -> str:
    """Adds the matching timezone role by name and removes any other
    timezone-label role the member currently holds. Returns the label that
    was applied, or None if no country data / no matching role exists."""
    country_code = verification.get("verification_country_code")
    region = verification.get("verification_region")
    label = get_timezone_label(country_code, region)

    # Strip any other timezone-label role first, regardless of whether a
    # new one will be applied - handles someone re-verifying from a
    # different country.
    to_remove = [r for r in member.roles if r.name in _ALL_TZ_LABELS and r.name != label]
    if to_remove:
        try:
            await member.remove_roles(*to_remove, reason="Timezone role changed on re-verification")
        except Exception:
            pass

    if not label:
        return None

    target_role = discord.utils.get(guild.roles, name=label)
    if not target_role:
        return None  # guild hasn't created this timezone role - skip silently

    if target_role not in member.roles:
        try:
            await member.add_roles(target_role, reason="Timezone role from verification country/region")
        except Exception:
            return None

    return label


def _begin_verification_embed_and_view(oauth_url: str) -> tuple[discord.Embed, discord.ui.View]:
    embed = embeds.info_embed(
        settings.VERIFICATION_PANEL_TITLE,
        "Click on the button below to begin verification process\n\n"
        "**Please DO NOT share this link with anyone**\n\n"
        "This link expires in **2 minutes** or once the verification process begins."
    )

    view = discord.ui.View(timeout=120)
    link_button = discord.ui.Button(
        label="Begin Verification",
        style=discord.ButtonStyle.link,
        url=oauth_url,
    )
    view.add_item(link_button)

    return embed, view


async def _post_force_verify_log(guild: discord.Guild, target: discord.Member, roblox_id: str, roblox_username: str, staff: discord.Member):
    import requests

    guild_config = await db.get_guild_config(guild.id)
    webhook_url = guild_config.get("verification_webhook_url") or os.getenv("DISCORD_VERIFICATION_WEBHOOK")
    if not webhook_url:
        return

    profile_url = f"https://www.roblox.com/users/{roblox_id}/profile"
    description = (
        f"Discord: {target.mention} | `{target.id}`\n"
        f"ROBLOX: {roblox_username} | {profile_url}\n"
        f"Method: **Manual Override (/forceverify)**\n\n"
        f"⚠️ Manually verified by {staff.mention} (`{staff.id}`) — bypassed OAuth, no IP/account-age checks were run."
    )

    embed = {"title": "Verification Logs", "description": description, "color": 0x9B59B6}

    try:
        requests.post(webhook_url, json={"embeds": [embed]}, timeout=5)
    except Exception:
        pass


async def _post_unverify_log(guild: discord.Guild, target: discord.Member, record: dict, staff: discord.Member):
    guild_config = await db.get_guild_config(guild.id) or {}
    webhook_url = guild_config.get("verification_webhook_url") or os.getenv("DISCORD_VERIFICATION_WEBHOOK")
    if not webhook_url:
        return

    description = (
        f"Discord: {target.mention} | `{target.id}`\n"
        f"ROBLOX: {record.get('roblox_username')} | `{record.get('roblox_id')}`\n"
        f"Method: **Unverified (/unverify)**\n\n"
        f"Unverified by {staff.mention} (`{staff.id}`)."
    )
    embed = {"title": "Verification Logs", "description": description, "color": 0xE74C3C}

    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=5)) as session:
            await session.post(webhook_url, json={"embeds": [embed]})
    except Exception:
        pass


class AlreadyVerifiedUpdateView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=180)

    @discord.ui.button(label="Update Roles", style=discord.ButtonStyle.success)
    async def update_roles(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)

        verification = await db.get_verification(interaction.user.id)
        if not verification:
            return await interaction.followup.send(
                embed=embeds.error_embed("Not Verified", "You need to verify your Roblox account first."),
                ephemeral=True,
            )

        try:
            added, removed, _ = await sync_member_roles(interaction.guild, interaction.user, int(verification["roblox_id"]))
        except RobloxAPIError:
            return await interaction.followup.send(
                embed=embeds.error_embed(
                    "Roblox Temporarily Unavailable",
                    "Roblox's API didn't respond correctly just now, so no roles were changed. Please try again in a minute."
                ),
                ephemeral=True,
            )

        tz_label = await _apply_timezone_role(interaction.guild, interaction.user, verification)

        desc = "Your roles are now up to date."
        if added:
            desc += f"\n**Added:** {', '.join(added)}"
        if removed:
            desc += f"\n**Removed:** {', '.join(removed)}"
        if tz_label:
            desc += f"\n**Timezone:** {tz_label}"

        await interaction.followup.send(embed=embeds.success_embed("Roles Updated", desc), ephemeral=True)


class GameDoneView(discord.ui.View):
    """Shown with the game link. Done = 'I confirmed in the game, finish verifying me.'"""

    def __init__(self, roblox_id: int, roblox_username: str):
        super().__init__(timeout=600)
        self.roblox_id = roblox_id
        self.roblox_username = roblox_username

    @discord.ui.button(label="Done", style=discord.ButtonStyle.success)
    async def done(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)

        verification = await db.get_verification(interaction.user.id)
        if not verification or str(verification.get("roblox_id")) != str(self.roblox_id):
            return await interaction.followup.send(
                embed=embeds.warning_embed(
                    "Not Verified Yet",
                    "I haven't seen you confirm in the game yet.\n\n"
                    "Join the game on **" + self.roblox_username + "**, press **YES** when it asks "
                    "\"Is this you?\", then press **Done** again."
                ),
                ephemeral=True,
            )

        try:
            added, removed, _ = await sync_member_roles(interaction.guild, interaction.user, int(verification["roblox_id"]))
        except RobloxAPIError:
            return await interaction.followup.send(
                embed=embeds.error_embed(
                    "Roblox Temporarily Unavailable",
                    "You're verified, but Roblox's API didn't respond just now so no roles were changed. "
                    "Press **Update Roles** on the panel in a minute."
                ),
                ephemeral=True,
            )

        desc = f"You are now verified as **{self.roblox_username}**."
        if added:
            desc += f"\n**Added:** {', '.join(added)}"
        if removed:
            desc += f"\n**Removed:** {', '.join(removed)}"

        await interaction.followup.send(embed=embeds.success_embed("Verified", desc), ephemeral=True)
        try:
            await interaction.edit_original_response(view=None)
        except Exception:
            pass
        self.stop()


def _game_prompt_embed(user: discord.abc.User) -> discord.Embed:
    """The 'Please join this game to complete verification' message."""
    embed = embeds.info_embed(
        settings.VERIFICATION_PANEL_TITLE,
        "Please join this game to complete verification.\n\n"
        f"{GAME_URL}\n\n"
        "Click on the button below once you have successfully verified in the game."
    )
    embed.set_author(name=user.name, icon_url=user.display_avatar.url)
    return embed


class GameConfirmView(discord.ui.View):
    """Shown after the username popup: 'Is this your ROBLOX account?'
    Yes -> create the pending game request and show the game link + Done.
    No  -> the username popup again."""

    def __init__(self, roblox_id: int, roblox_username: str):
        super().__init__(timeout=180)
        self.roblox_id = roblox_id
        self.roblox_username = roblox_username

    @discord.ui.button(label="Yes", style=discord.ButtonStyle.success)
    async def confirm_yes(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()

        # Discord usernames only contain a-z 0-9 _ . so this is safe inside the state key.
        discord_name = re.sub(r"[^a-z0-9_.]", "", interaction.user.name.lower()) or "user"
        await db.create_oauth_state(
            f"gamereq:{self.roblox_id}:{discord_name}:{int(time.time())}",
            interaction.user.id,
            interaction.guild.id,
        )

        await interaction.edit_original_response(
            embed=_game_prompt_embed(interaction.user),
            view=GameDoneView(self.roblox_id, self.roblox_username),
        )

    @discord.ui.button(label="No", style=discord.ButtonStyle.danger)
    async def confirm_no(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(GameUsernameModal())


class GameUsernameModal(discord.ui.Modal):
    def __init__(self):
        super().__init__(title=str(settings.VERIFICATION_PANEL_TITLE)[:45])
        self.username = discord.ui.TextInput(
            label="What is your ROBLOX username?",
            placeholder="Only enter your ROBLOX username, eg; Roblox",
            min_length=3,
            max_length=20,
            required=True,
        )
        self.add_item(self.username)

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        name = self.username.value.strip()

        try:
            roblox_user = await roblox.get_user_by_username(name)
        except Exception:
            roblox_user = None

        if not roblox_user or not roblox_user.get("id"):
            return await interaction.followup.send(
                embed=embeds.error_embed(
                    "Roblox User Not Found",
                    f"Could not find a Roblox account named `{name}`. Check the spelling and try again."
                ),
                ephemeral=True,
            )

        roblox_id = int(roblox_user["id"])
        roblox_username = roblox_user.get("name") or name
        profile_url = f"https://www.roblox.com/users/{roblox_id}/profile"

        embed = embeds.info_embed(
            settings.VERIFICATION_PANEL_TITLE,
            f"Is this your ROBLOX account?\n\n"
            f"ROBLOX Username: [{roblox_username}]({profile_url})\n"
            f"ROBLOX Profile: {profile_url}"
        )
        embed.set_author(name=interaction.user.name, icon_url=interaction.user.display_avatar.url)
        await interaction.followup.send(embed=embed, view=GameConfirmView(roblox_id, roblox_username), ephemeral=True)


class ConfirmGameAccountView(discord.ui.View):
    """Shown when an already-verified member presses "Verify via ROBLOX Game".
    Yes -> Update Roles. No -> the username popup, to link a different account."""

    def __init__(self):
        super().__init__(timeout=180)

    @discord.ui.button(label="Yes", style=discord.ButtonStyle.success)
    async def confirm_yes(self, interaction: discord.Interaction, button: discord.ui.Button):
        embed = embeds.warning_embed(
            settings.VERIFICATION_PANEL_TITLE,
            "You are already verified. If you wish to retrieve new roles or update yourself, "
            "please use the button below."
        )
        await interaction.response.edit_message(embed=embed, view=AlreadyVerifiedUpdateView())

    @discord.ui.button(label="No", style=discord.ButtonStyle.danger)
    async def confirm_no(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(GameUsernameModal())


async def _start_connect_flow(interaction: discord.Interaction, edit: bool = False):
    """Creates the pending state and shows the same 'Begin Verification' message as the Login flow."""
    state = f"dcconn:{secrets.token_urlsafe(16)}:{int(time.time())}"
    await db.create_oauth_state(state, interaction.user.id, interaction.guild.id)
    url = f"{WEBSITE_BASE_URL}/connect-verify?state={quote(state, safe='')}"

    embed, view = _begin_verification_embed_and_view(url)
    if edit:
        await interaction.response.edit_message(embed=embed, view=view)
    else:
        await interaction.response.send_message(embed=embed, view=view, ephemeral=True)


class ConfirmConnectAccountView(discord.ui.View):
    """Shown when an already-verified member presses "Verify via Discord Connection".
    Yes -> Update Roles. No -> start the connection flow to link a different account."""

    def __init__(self):
        super().__init__(timeout=180)

    @discord.ui.button(label="Yes", style=discord.ButtonStyle.success)
    async def confirm_yes(self, interaction: discord.Interaction, button: discord.ui.Button):
        embed = embeds.warning_embed(
            settings.VERIFICATION_PANEL_TITLE,
            "You are already verified. If you wish to retrieve new roles or update yourself, "
            "please use the button below."
        )
        await interaction.response.edit_message(embed=embed, view=AlreadyVerifiedUpdateView())

    @discord.ui.button(label="No", style=discord.ButtonStyle.danger)
    async def confirm_no(self, interaction: discord.Interaction, button: discord.ui.Button):
        await _start_connect_flow(interaction, edit=True)


class ConfirmAccountView(discord.ui.View):
    def __init__(self, roblox_username: str, roblox_id: str):
        super().__init__(timeout=180)
        self.roblox_username = roblox_username
        self.roblox_id = roblox_id

    @discord.ui.button(label="Yes", style=discord.ButtonStyle.success)
    async def confirm_yes(self, interaction: discord.Interaction, button: discord.ui.Button):
        embed = embeds.warning_embed(
            settings.VERIFICATION_PANEL_TITLE,
            "You are already verified. If you wish to retrieve new roles or update yourself, "
            "please use the button below."
        )
        await interaction.response.edit_message(embed=embed, view=AlreadyVerifiedUpdateView())

    @discord.ui.button(label="No", style=discord.ButtonStyle.danger)
    async def confirm_no(self, interaction: discord.Interaction, button: discord.ui.Button):
        state = secrets.token_urlsafe(24)
        await db.create_oauth_state(state, interaction.user.id, interaction.guild.id)
        oauth_url = f"{WEBSITE_BASE_URL}/authorize?state={state}"

        embed, view = _begin_verification_embed_and_view(oauth_url)
        await interaction.response.edit_message(embed=embed, view=view)


class ConfirmTicketAccountView(discord.ui.View):
    """Shown when an already-verified member presses "Verify via ROBLOX Ticket".
    Yes -> Update Roles. No -> opens a verification ticket to link a different account."""

    def __init__(self):
        super().__init__(timeout=180)

    @discord.ui.button(label="Yes", style=discord.ButtonStyle.success)
    async def confirm_yes(self, interaction: discord.Interaction, button: discord.ui.Button):
        embed = embeds.warning_embed(
            settings.VERIFICATION_PANEL_TITLE,
            "You are already verified. If you wish to retrieve new roles or update yourself, "
            "please use the button below."
        )
        await interaction.response.edit_message(embed=embed, view=AlreadyVerifiedUpdateView())

    @discord.ui.button(label="No", style=discord.ButtonStyle.danger)
    async def confirm_no(self, interaction: discord.Interaction, button: discord.ui.Button):
        cog = interaction.client.get_cog("TicketVerify")
        if cog is None:
            return await interaction.response.send_message(
                embed=embeds.error_embed("Unavailable", "Ticket verification isn't available right now. Use ROBLOX Login instead."),
                ephemeral=True,
            )
        await cog.start_ticket(interaction, reverify=True)


class VerificationView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Verify via ROBLOX Login", style=discord.ButtonStyle.success,
                        custom_id="royalguard:verify_login", row=0, disabled=not OAUTH_LOGIN_ENABLED)
    async def verify_login(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not OAUTH_LOGIN_ENABLED:
            # Also covers panels posted before this was switched off.
            return await interaction.response.send_message(
                embed=embeds.warning_embed(
                    "Unavailable",
                    "Verification through ROBLOX Login is switched off. Use **Verify via ROBLOX Ticket** instead."
                ),
                ephemeral=True,
            )

        verification = await db.get_verification(interaction.user.id)

        if verification:
            roblox_id = verification["roblox_id"]
            roblox_username = verification["roblox_username"]
            profile_url = f"https://www.roblox.com/users/{roblox_id}/profile"

            embed = embeds.info_embed(
                settings.VERIFICATION_PANEL_TITLE,
                f"Is this your ROBLOX account?\n\n"
                f"ROBLOX Username: [{roblox_username}]({profile_url})\n"
                f"ROBLOX Profile: {profile_url}"
            )
            view = ConfirmAccountView(roblox_username, roblox_id)
            return await interaction.response.send_message(embed=embed, view=view, ephemeral=True)

        state = secrets.token_urlsafe(24)
        await db.create_oauth_state(state, interaction.user.id, interaction.guild.id)
        oauth_url = f"{WEBSITE_BASE_URL}/authorize?state={state}"

        embed, view = _begin_verification_embed_and_view(oauth_url)
        await interaction.response.send_message(embed=embed, view=view, ephemeral=True)

    @discord.ui.button(label="Verify via ROBLOX Ticket", style=discord.ButtonStyle.success,
                        custom_id="royalguard:verify_ticket", row=0)
    async def verify_ticket(self, interaction: discord.Interaction, button: discord.ui.Button):
        cog = interaction.client.get_cog("TicketVerify")
        if cog is None:
            return await interaction.response.send_message(
                embed=embeds.error_embed("Unavailable", "Ticket verification isn't available right now. Use ROBLOX Login instead."),
                ephemeral=True,
            )

        verification = await db.get_verification(interaction.user.id)
        if verification:
            roblox_id = verification["roblox_id"]
            roblox_username = verification["roblox_username"]
            profile_url = f"https://www.roblox.com/users/{roblox_id}/profile"

            embed = embeds.info_embed(
                settings.VERIFICATION_PANEL_TITLE,
                f"Is this your ROBLOX account?\n\n"
                f"ROBLOX Username: [{roblox_username}]({profile_url})\n"
                f"ROBLOX Profile: {profile_url}"
            )
            return await interaction.response.send_message(embed=embed, view=ConfirmTicketAccountView(), ephemeral=True)

        await cog.start_ticket(interaction)

    @discord.ui.button(label="Verify via Discord Connection", style=discord.ButtonStyle.success,
                        custom_id="royalguard:verify_connect", row=0)
    async def verify_connect(self, interaction: discord.Interaction, button: discord.ui.Button):
        verification = await db.get_verification(interaction.user.id)
        if verification:
            roblox_id = verification["roblox_id"]
            roblox_username = verification["roblox_username"]
            profile_url = f"https://www.roblox.com/users/{roblox_id}/profile"

            embed = embeds.info_embed(
                settings.VERIFICATION_PANEL_TITLE,
                f"Is this your ROBLOX account?\n\n"
                f"ROBLOX Username: [{roblox_username}]({profile_url})\n"
                f"ROBLOX Profile: {profile_url}"
            )
            return await interaction.response.send_message(embed=embed, view=ConfirmConnectAccountView(), ephemeral=True)

        await _start_connect_flow(interaction)

    @discord.ui.button(label="Verify via ROBLOX Game", style=discord.ButtonStyle.success,
                        custom_id="royalguard:verify_game", row=1, disabled=not GAME_VERIFY_ENABLED)
    async def verify_game(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not GAME_VERIFY_ENABLED:
            # Also covers panels posted before the game was set up.
            return await interaction.response.send_message(
                embed=embeds.warning_embed(
                    "Unavailable",
                    "Verification through the ROBLOX game isn't set up yet. Use **Verify via ROBLOX Ticket** instead."
                ),
                ephemeral=True,
            )

        verification = await db.get_verification(interaction.user.id)
        if verification:
            roblox_id = verification["roblox_id"]
            roblox_username = verification["roblox_username"]
            profile_url = f"https://www.roblox.com/users/{roblox_id}/profile"

            embed = embeds.info_embed(
                settings.VERIFICATION_PANEL_TITLE,
                f"Is this your ROBLOX account?\n\n"
                f"ROBLOX Username: [{roblox_username}]({profile_url})\n"
                f"ROBLOX Profile: {profile_url}"
            )
            return await interaction.response.send_message(embed=embed, view=ConfirmGameAccountView(), ephemeral=True)

        await interaction.response.send_modal(GameUsernameModal())

    @discord.ui.button(label="Update Roles", style=discord.ButtonStyle.success,
                        custom_id="royalguard:update_roles", row=1)
    async def update_roles(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)

        verification = await db.get_verification(interaction.user.id)
        if not verification:
            return await interaction.followup.send(
                embed=embeds.error_embed("Not Verified", "You need to verify your Roblox account first."),
                ephemeral=True,
            )

        try:
            added, removed, _ = await sync_member_roles(interaction.guild, interaction.user, int(verification["roblox_id"]))
        except RobloxAPIError:
            return await interaction.followup.send(
                embed=embeds.error_embed(
                    "Roblox Temporarily Unavailable",
                    "Roblox's API didn't respond correctly just now, so no roles were changed. Please try again in a minute."
                ),
                ephemeral=True,
            )

        tz_label = await _apply_timezone_role(interaction.guild, interaction.user, verification)

        desc = "Your roles are now up to date."
        if added:
            desc += f"\n**Added:** {', '.join(added)}"
        if removed:
            desc += f"\n**Removed:** {', '.join(removed)}"
        if tz_label:
            desc += f"\n**Timezone:** {tz_label}"

        await interaction.followup.send(embed=embeds.success_embed("Roles Updated", desc), ephemeral=True)


class Verification(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    async def cog_load(self):
        self.connect_sync_loop.start()

    def cog_unload(self):
        self.connect_sync_loop.cancel()

    @tasks.loop(seconds=3)
    async def connect_sync_loop(self):
        """Gives roles to members who just finished 'Verify via Discord Connection' on the website."""
        guild_ids = [g.id for g in self.bot.guilds]
        if not guild_ids:
            return
        for _ in range(5):
            try:
                doc = await asyncio.to_thread(_claim_pending_sync, guild_ids)
            except Exception as e:
                print(f"[CONNECT-SYNC] claim failed: {e}")
                return
            if not doc:
                return
            await self._sync_pending(doc)

    @connect_sync_loop.before_loop
    async def _before_connect_sync_loop(self):
        await self.bot.wait_until_ready()

    async def _sync_pending(self, doc: dict):
        status = "done"
        try:
            guild = self.bot.get_guild(int(doc["guild_id"]))
            if guild is None:
                raise RuntimeError("guild not found")

            member_id = int(doc["discord_id"])
            member = guild.get_member(member_id)
            if member is None:
                member = await guild.fetch_member(member_id)

            verification = await db.get_verification(member.id)
            if not verification:
                raise RuntimeError("no verification record")

            await sync_member_roles(guild, member, int(verification["roblox_id"]))
        except Exception as e:
            status = "failed"
            print(f"[CONNECT-SYNC] role sync failed for {doc.get('discord_id')}: {e}")

        try:
            await asyncio.to_thread(_finish_pending_sync, doc["_id"], status)
        except Exception as e:
            print(f"[CONNECT-SYNC] could not mark sync {status}: {e}")

    @app_commands.command(name="verify", description="Check or start your Roblox verification.")
    async def verify(self, interaction: discord.Interaction):
        verification = await db.get_verification(interaction.user.id)
        if verification:
            roblox_id = verification["roblox_id"]
            roblox_username = verification["roblox_username"]
            profile_url = f"https://www.roblox.com/users/{roblox_id}/profile"

            embed = embeds.info_embed(
                settings.VERIFICATION_PANEL_TITLE,
                f"Is this your ROBLOX account?\n\n"
                f"ROBLOX Username: [{roblox_username}]({profile_url})\n"
                f"ROBLOX Profile: {profile_url}"
            )
            view = ConfirmAccountView(roblox_username, roblox_id)
            return await interaction.response.send_message(embed=embed, view=view, ephemeral=True)

        state = secrets.token_urlsafe(24)
        await db.create_oauth_state(state, interaction.user.id, interaction.guild.id)
        oauth_url = f"{WEBSITE_BASE_URL}/authorize?state={state}"

        embed, view = _begin_verification_embed_and_view(oauth_url)
        await interaction.response.send_message(embed=embed, view=view, ephemeral=True)

    @app_commands.command(name="forceverify", description="Manually link a member to a Roblox account, bypassing OAuth.")
    @app_commands.describe(
        user="The Discord member to verify",
        roblox_username_or_id="Their Roblox username or numeric user ID",
        sync_roles="Immediately sync their roles after linking (default: yes)",
    )
    @require_level(50)
    async def forceverify(
        self,
        interaction: discord.Interaction,
        user: discord.Member,
        roblox_username_or_id: str,
        sync_roles: bool = True,
    ):
        await interaction.response.defer()

        roblox_username_or_id = roblox_username_or_id.strip()

        if roblox_username_or_id.isdigit():
            roblox_user = await roblox.get_user_by_id(int(roblox_username_or_id))
        else:
            roblox_user = await roblox.get_user_by_username(roblox_username_or_id)

        if not roblox_user:
            return await interaction.followup.send(
                embed=embeds.error_embed("Roblox User Not Found", f"Could not find a Roblox account matching `{roblox_username_or_id}`.")
            )

        roblox_id = roblox_user.get("id")
        roblox_username = roblox_user.get("name")

        await db.set_verification(user.id, roblox_id, roblox_username)

        await _post_force_verify_log(interaction.guild, user, str(roblox_id), roblox_username, interaction.user)

        result_desc = f"{user.mention} has been manually linked to **{roblox_username}** (`{roblox_id}`)."

        if sync_roles:
            try:
                added, removed, _ = await sync_member_roles(interaction.guild, user, roblox_id)
                if added:
                    result_desc += f"\n**Added:** {', '.join(added)}"
                if removed:
                    result_desc += f"\n**Removed:** {', '.join(removed)}"
            except RobloxAPIError:
                result_desc += "\n\n⚠️ Linked successfully, but role sync failed (Roblox API temporarily unavailable). Run /update on them later."

            # Note: forceverify bypasses OAuth entirely, so there's no
            # verification_country_code stored for this user - the
            # timezone role can't be applied here since we have no
            # location data at all for a manually-linked account.

        await interaction.followup.send(embed=embeds.success_embed("Force Verified", result_desc))

    @app_commands.command(name="unverify", description="Remove a member's Roblox link and their verified roles.")
    @app_commands.describe(user="The Discord member to unverify")
    @require_level(50)
    async def unverify(self, interaction: discord.Interaction, user: discord.Member):
        await interaction.response.defer()

        if user.bot:
            return await interaction.followup.send(embed=embeds.error_embed("Can't Do That", "Bots can't be verified."))

        record = await db.get_verification(user.id)
        if not record:
            return await interaction.followup.send(embed=embeds.error_embed("Not Verified", f"{user.mention} isn't verified."))

        await db.remove_verification(user.id)

        guild_config = await db.get_guild_config(interaction.guild.id) or {}
        reason = f"Unverified by {interaction.user}"
        role_problem = False

        # Verified roles (setup -> Verified Roles, by name) and timezone roles come off.
        raw = guild_config.get("verified_roles") or []
        names = raw.split(",") if isinstance(raw, str) else raw
        names = {str(n).strip() for n in names if str(n).strip()}
        to_remove = [r for r in user.roles if r.name in names or r.name in _ALL_TZ_LABELS]
        if to_remove:
            try:
                await user.remove_roles(*to_remove, reason=reason)
            except discord.HTTPException:
                role_problem = True

        # The Non-Verified role (setup -> Non-Verified Role) goes back on.
        gave_non_verified = False
        try:
            nv_id = guild_config.get("non_verified_role_id")
            nv_role = interaction.guild.get_role(int(nv_id)) if nv_id else None
        except (TypeError, ValueError):
            nv_role = None
        if nv_role and nv_role not in user.roles:
            try:
                await user.add_roles(nv_role, reason=reason)
                gave_non_verified = True
            except discord.HTTPException:
                role_problem = True

        await _post_unverify_log(interaction.guild, user, record, interaction.user)

        desc = f"{user.mention} is no longer linked to **{record.get('roblox_username')}** (`{record.get('roblox_id')}`)."
        if to_remove and not role_problem:
            desc += f"\n**Removed:** {', '.join(r.name for r in to_remove)}"
        if gave_non_verified:
            desc += f"\n**Added:** {nv_role.name}"
        desc += "\n\nRoles that come from rankbinds were not touched."
        if role_problem:
            desc += "\n\n⚠️ Some roles couldn't be changed. Make sure my role is above them in the role list."

        await interaction.followup.send(embed=embeds.success_embed("Unverified", desc))


async def setup(bot: commands.Bot):
    await bot.add_cog(Verification(bot))
