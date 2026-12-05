"""
config/settings.py
-------------------
Central branding and styling configuration for the Royal Guard bot.
"""

import os

BOT_NAME = "Royal Guard"
BOT_TAG = "Canadian Army Verification System"
BOT_VERSION = "arrow © 2026. All Rights Reserved."

BOT_ICON_URL = os.getenv(
    "BOT_ICON_URL",
    "https://i.imgur.com/ILUPJLN.png"
)

EMBED_COLOR = 0x87CEEB
SUCCESS_COLOR = 0x206694
ERROR_COLOR = 0x800000
WARNING_COLOR = 0xFFD700
INFO_COLOR = 0x3498DB

# Footer text under every embed. Empty = no footer. To bring it back, set it to BOT_VERSION.
FOOTER_TEXT = ""
FOOTER_ICON = BOT_ICON_URL

AUTHOR_TEXT = "Royal Guard"
AUTHOR_ICON = BOT_ICON_URL

VERIFICATION_PANEL_TITLE = "BRITISH ARMY VERIFICATION SYSTEM V2"
VERIFICATION_PANEL_DESCRIPTION = (
    "Press the **Verify / Reverify** button to verify or reverify your ROBLOX account."
)

TICKET_PANEL_TITLE = "ROYAL GUARD SUPPORT"
TICKET_PANEL_DESCRIPTION = (
    "Select a category below to open a ticket with the appropriate team.\n\n"
    "Please only open a ticket for genuine matters. Abuse of the ticket system "
    "may result in disciplinary action."
)

REPORT_TICKET_OPTIONS = [
    ("Report High Rank", "report_high_rank", "🎖️"),
    ("Report Exploiter", "report_exploiter", "🛑"),
    ("Report Corruption", "report_corruption", "⚖️"),
    ("Report Abuser", "report_abuser", "🚫"),
    ("Report Rule Breaker", "report_rulebreaker", "📋"),
]

OTHER_TICKET_OPTIONS = [
    ("Report Bug / Glitch", "report_bug", "🐛"),
    ("Report Exploit Script", "report_exploit_script", "💻"),
    ("Developer Application", "dev_application", "🧑‍💻"),
    ("Alliance Application", "alliance_application", "🤝"),
]

OWNER_LEVEL = 999999
UPDATEALL_MIN_LEVEL = 10

COMMAND_PREFIX = "!"
