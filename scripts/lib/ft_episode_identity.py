"""Pure season/episode identity shared by publishing and availability checks."""
from lib.ft_naming import ep_of, season_of


def episode_key(name, dir_hint=""):
    ep = ep_of(name)
    return None if ep is None else (season_of(name, dir_hint), int(ep))


def episode_present(target_season, ep, pairs, explicit_seasons=None):
    """Match legacy unseasoned names only in a season-unambiguous directory.

    Callers should include all known raw/published/cloud seasons in
    ``explicit_seasons`` where possible, even when only one episode is tested.
    """
    pairs = set(pairs)
    seasons = ({s for s, _e in pairs if s is not None} if explicit_seasons is None
               else {s for s in explicit_seasons if s is not None})
    if target_season is not None and (target_season, ep) in pairs:
        return True
    if (None, ep) in pairs:
        return len(seasons) <= 1 if target_season is None else not (seasons - {target_season})
    return target_season is None and len(seasons) <= 1 and any(e == ep for _s, e in pairs)
