"""
utils/updateembeds.py
---------------------
Embed shown by /update when the target member has no Roblox verification.
Layout: orange side bar, small author line (member name + avatar),
"Update Roles" title, "not verified" description, and three "None" fields.
"""

import discord


def not_verified_embed(target: discord.abc.User) -> discord.Embed:
    embed = discord.Embed(
        title="Update Roles",
        description="This user is not verified on our ROBLOX database.",
        color=discord.Color(0xFFA500),
    )
    embed.set_author(name=target.name, icon_url=target.display_avatar.url)
    embed.add_field(name="Nickname", value="None", inline=False)
    embed.add_field(name="Roles Added", value="None", inline=False)
    embed.add_field(name="Roles Removed", value="None", inline=False)
    return embed