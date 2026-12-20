from dataclasses import dataclass


@dataclass(frozen=True)
class SkipOptions:
    filler: bool = False
    mixed: bool = False
    recap: bool = False

    @property
    def any(self) -> bool:
        return self.filler or self.mixed or self.recap


def skip_options(user: dict | None) -> SkipOptions:
    preferences = user or {}
    return SkipOptions(
        filler=bool(preferences.get("skip_filler_episodes")),
        mixed=bool(preferences.get("skip_mixed_episodes")),
        recap=bool(preferences.get("skip_recap_episodes")),
    )


def effective_skip_options(user: dict | None) -> SkipOptions:
    """The hide switches that shape the episode list the user's app shows.

    In catalog-only mode another addon lists the episodes, so AniSync's switches hide nothing there.
    """
    if (user or {}).get("catalog_only"):
        return SkipOptions(filler=False, mixed=False, recap=False)
    return skip_options(user)


def is_hidden(options: SkipOptions, afl_type: str | None, flags: dict | None) -> bool | None:
    flags = flags or {}
    filler = flags.get("filler") if afl_type is None else afl_type == "filler"
    recap = flags.get("recap")
    if (options.mixed and afl_type == "mixed") or (options.filler and filler is True) or (options.recap and recap is True):
        return True
    if (options.filler and filler is None) or (options.recap and recap is None):
        return None
    return False
