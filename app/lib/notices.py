"""Short messages shown during installation and account transitions."""

RESTART_SIGN_IN = "Restart sign-in on the new AniSync site."
LEGACY_BROWSER_WRITE = "Open the new AniSync site and try again."

SIGN_IN_TITLE = "Sign in to configure AniSync"
SIGN_IN_ADDON_CONTINUES = "Your addon keeps working from this install link."
SIGN_IN_PREVIOUS_TRACKER = "Connect the tracker you used before."
SIGN_IN_TO_LINK = "Sign in first to connect another tracker."
TRACKER_ACCOUNT_CONFLICT = "This tracker sign-in does not match these settings."
LOGIN_NOT_CONNECTED = (
    "This {login} isn't connected to this AniSync account. "
    "Choose the {login} you connected, or sign in another way."
)
SIGNIN_CHOICE_EXPIRED = "That choice expired. Sign in again."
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

REINSTALL_SUMMARY = (
    "Action needed: your AniSync addon is outdated and will stop working {when}. "
    "Reinstall it from the configuration page."
)
REINSTALL_TITLE = "Reinstall AniSync"
REINSTALL_CUTOFF_SUMMARY = "Your AniSync addon has stopped working. Reinstall it from the configuration page."
_REINSTALL_AFTER = (
    "Open the configuration page and install AniSync again. Your configuration and trackers stay the same.\n\n"
    "This notice disappears as soon as you reinstall. If the old AniSync is still listed in your addons, remove it."
)
REINSTALL_DETAIL = "Your current addon is outdated and will stop working {when}. " + _REINSTALL_AFTER
REINSTALL_CUTOFF_DETAIL = "Your current addon has stopped working. " + _REINSTALL_AFTER
REINSTALL_SETTINGS = "Configure AniSync"
DOMAIN_TITLE = "AniSync 2.0 is here"
DOMAIN_SUMMARY = "AniSync 2.0 is here. Reinstall from {host} to get the new features."
DOMAIN_DETAIL = (
    "AniSync 2.0 is here, at its new home {host}. Reinstall from there to get the new features: "
    "a watched threshold, Kitsu tracking, new recommendation rows and catalog sources, and better show pages. "
    "Your configuration and trackers stay the same.\n\n"
    "This notice disappears as soon as you install from {host}. If the old AniSync is still listed in your addons, remove it."
)
REINSTALL_CATEGORY = "AniSync"


def stop_working_when(cutoff) -> str:
    """'on 30 January 2027' once a cut-off date is set, else 'soon'."""
    if not cutoff:
        return "soon"
    return f"on {cutoff.day} {cutoff.strftime('%B %Y')}"
