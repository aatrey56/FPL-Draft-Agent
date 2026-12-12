"""Minutes-based role cohorts — one definition shared by evaluation and the weekly tools.

``calibration`` measures the match model per cohort (M1), and ``waiver`` /
``myweek`` act on the same cohorts (a returner is never auto-dropped and is
flagged), so both read them from here.

For a decision about gameweek N, every player's minutes **per fixture** are
read over two windows. A double gameweek is halved, so 180 minutes does not
inflate the average. A blank gameweek (no fixture) is left out, because a 0
there comes from the schedule, not the player. So is a gameweek the panel
does not hold yet (the one still in play when the tools plan mid-GW). A
player with no panel row in a gameweek the panel holds counts as 0 minutes.

* established: GWs N-8..N-4 (``PRIOR_WINDOW``)
* recent: GWs N-3..N-1 (``RECENT_WINDOW``)

Cohorts:

* ``returner`` — averaged ``RETURNER_PRIOR_MINUTES``+ in the established
  window and played 0 in at least one recent GW: back from an injury, a ban
  or a rest. The 2026-12 audit found fit returners start ~0.69 of the time
  against ~0.45 predicted.
* ``nailed`` — ``NAILED_MINUTES``+ in every recent GW.
* ``other`` — everyone else.
* None (unclassified) — blanks or missing GWs leave fewer than
  ``MIN_PRIOR_GWS`` established GWs, or no recent one.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

# Windows in gameweeks before N: established N-8..N-4, recent N-3..N-1.
PRIOR_WINDOW = (8, 4)
RECENT_WINDOW = 3
MIN_PRIOR_GWS = 3
RETURNER_PRIOR_MINUTES = 60
NAILED_MINUTES = 60
RETURNER, NAILED, OTHER = "returner", "nailed", "other"
COHORTS = (RETURNER, NAILED, OTHER)


def window_gws(gw: int) -> tuple[list[int], list[int]]:
    """``(established, recent)`` gameweek lists for a decision about GW ``gw``.

    The established list is shorter than five early in the season (it never
    reaches below GW1).
    """
    first_back, last_back = PRIOR_WINDOW
    return (list(range(max(1, gw - first_back), gw - last_back + 1)),
            list(range(max(1, gw - RECENT_WINDOW), gw)))


def minutes_matrix(panel: pd.DataFrame, last_gw: int) -> pd.DataFrame:
    """code x gw (1..``last_gw``) minutes per fixture, for one season's panel.

    ``panel`` needs ``code``, ``gw`` and ``minutes`` (``num_fixtures``
    optional, default 1). A blank GW (``num_fixtures`` 0) is NaN, as is any
    GW absent from the panel altogether; a player missing from a GW the panel
    holds is 0.
    """
    columns = list(range(1, last_gw + 1))
    if panel.empty:
        return pd.DataFrame(columns=columns, dtype=float)
    minutes = pd.to_numeric(panel["minutes"], errors="coerce").astype(float).fillna(0.0)
    fixtures = (pd.to_numeric(panel["num_fixtures"], errors="coerce").astype(float).fillna(1.0)
                if "num_fixtures" in panel.columns else pd.Series(1.0, index=panel.index))
    frame = pd.DataFrame({"code": panel["code"].astype(int), "gw": panel["gw"].astype(int),
                          "per_fixture": minutes / fixtures.where(fixtures > 0)})
    # One row per (code, gw) in the panel; a blank keeps its NaN.
    matrix = frame.groupby(["code", "gw"])["per_fixture"].first().unstack("gw")
    has_row = frame.assign(one=True).groupby(["code", "gw"])["one"].first().unstack("gw")
    held = sorted(int(gw) for gw in frame["gw"].unique())
    matrix[held] = matrix[held].where(has_row[held].notna(), 0.0)
    return matrix.reindex(columns=columns)


def cohort(prior: np.ndarray, recent: np.ndarray) -> str | None:
    """Cohort from established and recent per-fixture minutes (NaN = not counted)."""
    prior, recent = prior[~np.isnan(prior)], recent[~np.isnan(recent)]
    if len(prior) < MIN_PRIOR_GWS or len(recent) == 0:
        return None
    if prior.mean() >= RETURNER_PRIOR_MINUTES and recent.min() == 0:
        return RETURNER
    if recent.min() >= NAILED_MINUTES:
        return NAILED
    return OTHER


def player_cohort(matrix: pd.DataFrame, code: int, gw: int) -> str | None:
    """``cohort`` of one player for GW ``gw`` from a ``minutes_matrix``.

    A player the matrix has never seen counts 0 in every GW it holds.
    """
    prior_gws, recent_gws = window_gws(gw)
    if code in matrix.index:
        history = matrix.loc[code]
    else:
        held = matrix.notna().any(axis=0)
        history = pd.Series(np.where(held, 0.0, np.nan), index=matrix.columns)

    def pick(gws: list[int]) -> np.ndarray:
        return np.array([history.get(g, np.nan) for g in gws], dtype=float)

    return cohort(pick(prior_gws), pick(recent_gws))


def returner_codes(season_panel: pd.DataFrame | None, gw: int | None) -> set[int]:
    """Codes of every ``returner`` for a decision about GW ``gw``.

    Empty without a panel or a gameweek (pre-season, season over).
    """
    if season_panel is None or season_panel.empty or gw is None:
        return set()
    matrix = minutes_matrix(season_panel, gw - 1)
    return {int(code) for code in matrix.index if player_cohort(matrix, code, gw) == RETURNER}
