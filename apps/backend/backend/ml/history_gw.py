"""Historical per-gameweek panels from the local football-data repo.

The match model trains on ``player_gameweeks.parquet`` panels. The project's
own fetcher only holds 2025-26 (flat archive) and the live season, so the
model has one season of history. The user's football-data repo
(``~/Coding/Football/data``, override with ``--football-root`` or
``FOOTBALL_DATA_ROOT``) carries ``fpl_gw/fpl_gameweeks.parquet``: official
FPL per-fixture stats for every registered player from 2016-17, keyed by the
permanent ``code`` and validated against FPL's season totals (see that
folder's README). This module turns chosen past seasons of it into the panel
schema (``gameweeks.CANONICAL_COLUMNS``) and writes
``data/derived/ml/player_gameweeks_hist.parquet``, a new file beside the
archive (which is never touched).

Mapping to the panel:

* one row per ``(code, season, gw)``: a double gameweek's two fixture rows
  are summed (``num_fixtures`` 2, opponent/venue null, as ``gameweeks``
  does); a blank gameweek has no row (the source only lists fixtures);
* ``started`` = ``starts`` >= 1 where FPL published ``starts`` (2022-23 on);
  earlier seasons have no start data, so they are only valid with
  ``--allow-no-starts`` (Stage 1 would learn from a missing label otherwise);
* ``team_id`` / ``opponent_team`` are season-local ids from the team names
  (sorted alphabetically within the season); every consumer keys team form
  by ``(season, team_id)``, so ids never need to match across seasons;
* stats FPL did not publish that season stay NaN (xG before 2022-23,
  defensive contributions before 2025-26).

Caveat recorded for the model: FPL added defensive-contribution points in
2025-26, so earlier ``total_points`` labels are scored under the old rules.

Run: ``python -m backend.ml.history_gw --seasons 2022-23 2023-24 2024-25``
"""

from __future__ import annotations

import argparse
import logging
import os
from pathlib import Path

import pandas as pd

from backend.ml import paths
from backend.ml.gameweeks import CANONICAL_COLUMNS, FLOAT_STATS, INT_STATS, build_dataframe

logger = logging.getLogger(__name__)

DEFAULT_FOOTBALL_ROOT = Path.home() / "Coding" / "Football" / "data"
SOURCE = Path("fpl_gw") / "fpl_gameweeks.parquet"
OUT_NAME = "player_gameweeks_hist.parquet"
# Seasons with FPL starts and xG; the default training extension.
DEFAULT_SEASONS = ("2022-23", "2023-24", "2024-25")
# Seasons the project already holds itself: never re-ingested from here.
OWN_SEASONS_FROM = "2025-26"
POSITIONS = {"GK": 1, "GKP": 1, "DEF": 2, "MID": 3, "FWD": 4}


class HistoryError(RuntimeError):
    """The source is missing or a requested season cannot be built."""


def football_root(cli_value: Path | None = None) -> Path:
    """The football-data repo root: CLI flag, else ``FOOTBALL_DATA_ROOT``, else the default."""
    if cli_value is not None:
        return Path(cli_value)
    env = os.environ.get("FOOTBALL_DATA_ROOT")
    return Path(env) if env else DEFAULT_FOOTBALL_ROOT


def _team_ids(season_rows: pd.DataFrame) -> dict[str, int]:
    """Season-local team ids: names sorted alphabetically, numbered from 1."""
    names = sorted(set(season_rows["team"].dropna()) | set(season_rows["opponent"].dropna()))
    return {name: i for i, name in enumerate(names, start=1)}


def season_panel(fixtures: pd.DataFrame, season: str, allow_no_starts: bool = False) -> pd.DataFrame:
    """One season of per-fixture source rows as panel rows (see module docstring)."""
    rows = fixtures[fixtures["season"] == season].copy()
    if rows.empty:
        raise HistoryError(f"no {season} rows in the source")
    has_starts = rows["starts"].notna().any()
    if not has_starts and not allow_no_starts:
        raise HistoryError(f"{season} has no FPL starts data; pass --allow-no-starts to ingest it")
    if has_starts:
        # FPL began publishing ``starts`` at 2022-23 GW16 and reports 0 (not
        # NaN) before it: a gameweek where nobody has a start is unpublished,
        # not "nobody started". Drop it rather than teach Stage 1 a false label.
        starts_by_gw = rows.groupby("gw")["starts"].sum(min_count=1)
        unpublished = sorted(int(gw) for gw, total in starts_by_gw.items() if not total > 0)
        if unpublished:
            logger.warning("%s: no starts published for GW%s; those gameweeks are left out",
                           season, unpublished)
            rows = rows[~rows["gw"].isin(unpublished)]
    ids = _team_ids(rows)
    rows["team_id"] = rows["team"].map(ids)
    rows["opponent_id"] = rows["opponent"].map(ids)
    key = ["code", "gw"]
    sums = {stat: "sum" for stat in [*INT_STATS, *FLOAT_STATS] if stat in rows.columns}
    grouped = rows.groupby(key, sort=True)
    out = grouped.agg(**{stat: (stat, lambda s: s.sum(min_count=1)) for stat in sums})
    out["num_fixtures"] = grouped.size()
    first = grouped.agg(season_element_id=("element", "first"), position=("position", "first"),
                        team_id=("team_id", "first"), opponent_team=("opponent_id", "first"),
                        opponent_name=("opponent", "first"), was_home=("was_home", "first"),
                        starts=("starts", lambda s: s.sum(min_count=1)))
    out = out.join(first).reset_index()
    double = out["num_fixtures"] > 1
    out[["opponent_team", "opponent_name", "was_home"]] = (
        out[["opponent_team", "opponent_name", "was_home"]].astype(object))
    out.loc[double, ["opponent_team", "opponent_name", "was_home"]] = None
    out["season"] = season
    out["element_type"] = out["position"].map(POSITIONS)
    out["played"] = out["minutes"].fillna(0) > 0
    out["started"] = (out["starts"].fillna(0) >= 1) if has_starts else pd.NA
    out = _with_blank_rows(out, sorted(int(gw) for gw in rows["gw"].unique()), has_starts)
    records = out.reindex(columns=CANONICAL_COLUMNS).to_dict("records")
    return build_dataframe(records)


def _with_blank_rows(out: pd.DataFrame, season_gws: list[int], has_starts: bool) -> pd.DataFrame:
    """Add a zero-fixture row for every blank gameweek inside a player's span.

    The native panel (``gameweeks.parse_gw_live``) has a row for every
    registered player every gameweek; a blank is ``num_fixtures`` 0 with zero
    stats. Form features roll over rows, so a missing blank row would shift
    every window (a player's ``mins_l1`` after a blank would be his last
    game's, not 0). The source lists only fixtures, so a gameweek of the
    season with no row between a player's first and last row is a blank for
    his club. It is filled the native way: stats 0, or NaN where the season
    never published that stat; team from his previous row. Gameweeks left out
    of the season (no starts published) are not filled.
    """
    stats = [stat for stat in [*INT_STATS, *FLOAT_STATS] if stat in out.columns]
    published = {stat: out[stat].notna().any() for stat in stats}
    blanks = []
    for code, player in out.groupby("code", sort=False):
        have = set(player["gw"].astype(int))
        first, last = min(have), max(have)
        ordered = player.sort_values("gw")
        for gw in (g for g in season_gws if first < g < last and g not in have):
            before = ordered[ordered["gw"] < gw].iloc[-1]
            row = {"code": code, "gw": gw, "season": before["season"],
                   "season_element_id": before["season_element_id"],
                   "element_type": before["element_type"], "team_id": before["team_id"],
                   "opponent_team": None, "opponent_name": None, "was_home": None,
                   "num_fixtures": 0, "played": False,
                   "started": False if has_starts else pd.NA}
            row.update({stat: 0 if published[stat] else None for stat in stats})
            blanks.append(row)
    if not blanks:
        return out
    return pd.concat([out, pd.DataFrame(blanks)], ignore_index=True).sort_values(
        ["code", "gw"]).reset_index(drop=True)


def build_history(fixtures: pd.DataFrame, seasons: list[str],
                  allow_no_starts: bool = False) -> pd.DataFrame:
    """Panels for ``seasons``, concatenated; refuses seasons the project holds itself."""
    own = [s for s in seasons if s >= OWN_SEASONS_FROM]
    if own:
        raise HistoryError(f"{own} come from the project's own fetcher, not this source")
    frames = [season_panel(fixtures, season, allow_no_starts) for season in seasons]
    return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame(columns=CANONICAL_COLUMNS)


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    parser = argparse.ArgumentParser(description="Historical per-GW panels from fpl_gw")
    parser.add_argument("--seasons", nargs="+", default=list(DEFAULT_SEASONS))
    parser.add_argument("--football-root", type=Path, default=None,
                        help=f"football-data repo (default $FOOTBALL_DATA_ROOT or {DEFAULT_FOOTBALL_ROOT})")
    parser.add_argument("--data-root", type=Path, default=None,
                        help="the data/ directory (default: <repo>/data)")
    parser.add_argument("--allow-no-starts", action="store_true",
                        help="also ingest seasons without FPL starts (pre-2022-23)")
    args = parser.parse_args(argv)
    source = football_root(args.football_root) / SOURCE
    if not source.exists():
        print(f"history_gw: missing {source}")
        return 1
    try:
        panel = build_history(pd.read_parquet(source), args.seasons, args.allow_no_starts)
    except HistoryError as error:
        print(f"history_gw: {error}")
        return 1
    out = paths.archive_derived(args.data_root) / "ml" / OUT_NAME
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(".parquet.tmp")
    panel.to_parquet(tmp, index=False)
    tmp.replace(out)
    summary = panel.groupby("season").agg(rows=("code", "size"), gws=("gw", "nunique"),
                                         players=("code", "nunique"))
    print(summary.to_string())
    logger.info("wrote %d rows -> %s", len(panel), out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
