"""Short messages shown during installation and account transitions."""

RESTART_SIGN_IN = "Restart sign-in on the new AniSync site."
LEGACY_BROWSER_WRITE = "Open the new AniSync site and try again."

SIGN_IN_TITLE = "Sign in to configure AniSync"
SIGN_IN_ADDON_CONTINUES = "Your addon keeps working from this install link."
SIGN_IN_PREVIOUS_TRACKER = "Connect the tracker you used before."
SIGN_IN_TO_LINK = "Sign in first to connect another tracker."
TRACKER_ACCOUNT_CONFLICT = "This tracker sign-in does not match these settings."
GUEST_SETTINGS_NOTICE = "Connect a tracker to sign in to your settings."
GUEST_SIGN_OUT_FIRST = "Sign out before opening these guest settings."

RESET_INSTALL_LINK = "Reset my install link"
RESET_CONFIRMATION = "The old link stops working right away. Reinstall with the new link if your client is not updated."
RESET_COMPLETE = "Your install link has been reset."
RESET_LIMIT = "You can reset your install link three times per hour."
RESET_FAILED = "Could not reset your install link. Try again."
RESET_REOPEN = "Open settings again to reset your install link."
INSTALL_DELIVERY_LABELS = {
    "pending": "Update pending. Reload settings to check again.",
    "updated": "Updated",
    "not_connected": "Not connected",
    "needs_reinstall": "Reinstall needed",
    "failed": "Update failed. Reinstall with the new link.",
}

REINSTALL_SUMMARY = "Action needed: your AniSync addon is outdated. Reinstall it from the configuration page."
REINSTALL_TITLE = "Reinstall AniSync"
REINSTALL_CUTOFF_SUMMARY = "Your AniSync addon has stopped working. Reinstall it from the configuration page."
_REINSTALL_AFTER = (
    "Open the configuration page and install AniSync again. Your configuration and trackers stay the same.\n\n"
    "This notice disappears as soon as you reinstall. If the old AniSync is still listed in your addons, remove it."
)
REINSTALL_DETAIL = "Your current addon is outdated and will stop working soon. " + _REINSTALL_AFTER
REINSTALL_CUTOFF_DETAIL = "Your current addon has stopped working. " + _REINSTALL_AFTER
REINSTALL_SETTINGS = "Configure AniSync"
DOMAIN_TITLE = "AniSync has moved"
DOMAIN_SUMMARY = "AniSync has moved to {host}. Reinstall it from the new site."
DOMAIN_DETAIL = (
    "AniSync has moved to {host}. Open the configuration page and install AniSync from the new site. "
    "Your configuration and trackers stay the same.\n\n"
    "This notice disappears as soon as you install from {host}. If the old AniSync is still listed in your addons, remove it."
)
REINSTALL_CATEGORY = "AniSync"
