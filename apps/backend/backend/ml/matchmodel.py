"""Two-stage, availability-gated expected-points model for one gameweek.

Contract: ``MATCH_MODEL_SPEC.md``. Predicts ``xP`` — a player's FPL points for
an upcoming gameweek — from the leakage-safe frame built by
``matchfeatures.build_match_frame``.

The structure follows the spec's central claim, which the baseline benchmark
confirmed: **playing time is the product, scoring is the margin.** Trailing
minutes out-ranks every points-based predictor in every position, so the model
is gated on availability rather than regressing points directly:

    xP = P(start) · E[points | started] + P(cameo) · E[points | cameo]

* **Stage 1 (``StartModel``)** answers *will they play*, from trailing start
  rate and minutes only — role, not quality — then multiplies by the live
  availability flag from bootstrap. It is deliberately a separate object with a
  narrow interface so a predicted-lineups feed (spec Tier-2) can replace it
  without Stage 2 changing.
* **Stage 2 (``PointsModel``)** answers *how many points if they do*, as a
  per-position ridge over player form and the fixture they walk into. Fitting
  per position is what makes the weighting position-specific: the same
  opponent column earns a different coefficient for a keeper than a forward.

Everything is closed-form ridge (reused from ``projection.Ridge``) — no seed,
no iteration, no new dependency, and the fitted coefficients are readable, so
``drivers`` can tell a tool *why* a player is rated.

Two modelling stances worth knowing:

* **Points are modelled per fixture, not per gameweek.** Training labels are
  divided by ``num_fixtures`` and predictions multiplied back, so a double
  gameweek is two fixtures' worth of xP and a blank is zero — rather than the
  model quietly learning an average number of fixtures.
* **Availability is a live-only signal.** The panel carries no historical
  injury flags, so the gate is inert during the backtest (factor 1.0) and only
  bites when serving against a current bootstrap. Backtest numbers therefore
  *understate* the gate's value; they do not depend on it.
"""

from __future__ import annotations

import argparse
import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

from backend.ml import gameweeks
from backend.ml import matcheval as me
from backend.ml.matchfeatures import build_match_frame, player_form_columns
from backend.ml.projection import Ridge
from backend.ml.waiver import availability_factor

logger = logging.getLogger(__name__)

POSITIONS = me.POSITIONS

# Ridge strength. Selected per position, because the positions differ by an
# order of magnitude in how much data they offer: ~18 startable keepers a
# gameweek against ~115 midfielders, over the same feature count.
RIDGE_ALPHA = 100.0
ALPHA_GRID = [1.0, 3.0, 10.0, 30.0, 100.0, 300.0, 1000.0]
# Alpha is chosen on gameweeks up to SELECTION_MAX_GW and the result is claimed
# on the ones after it. Selecting and reporting on the same gameweeks would
# make "beats the baseline" a statement about this season's noise.
SELECTION_MAX_GW = 24
# Chosen by `--backtest` on the selection window (see MODEL_ROADMAP.md). GKP
# lands on heavy shrinkage: with that little data, stage 2 adds noise and the
# honest keeper model is almost entirely "is he the number one".
SELECTED_ALPHAS = {1: 1000.0, 2: 300.0, 3: 100.0, 4: 100.0}
# Below this many training rows a position is left unfitted rather than fitted
# on noise; its rows fall back to a null prediction the caller can filter.
MIN_TRAIN_ROWS = 200
# Cameo scoring is nearly constant (an appearance point plus the rare return),
# so below this many cameo rows a mean beats a regression.
MIN_CAMEO_ROWS = 100
# First gameweek predicted by the walk-forward: earlier ones have too little
# trailing history for either stage to be fitted honestly.
MIN_TRAIN_GW = 5

# Panel columns known before kickoff — what ``upcoming_fixture_rows`` gives a
# stub when serving. Everything else in a panel row is an outcome.
PRE_KICKOFF_COLUMNS = ["code", "season", "gw", "element_type", "team_id",
                       "opponent_team", "opponent_name", "was_home", "num_fixtures"]
# Realized columns copied back onto evaluated stubs once they are scored.
OUTCOME_COLUMNS = ["played", "started", "minutes", "total_points"]

# Stage 1 — role only. Deliberately excludes points: the question is whether
# the manager picks them, not whether they are good.
MINUTES_FEATURES = [
    "startrate_l3", "startrate_l5", "startrate_std",
    "mins_l1", "mins_l3", "mins_l5", "mins_std",
    "games_std",
]

# Stage 2 — player form, shared across positions.
FORM_FEATURES = [
    "pts_l1", "pts_l3", "pts_l5", "pts_std", "pts_sd_std",
    "xgi_l3", "xgi_l5", "bps_l3", "bps_l5", "ict_l3",
    "mins_l3", "mins_l5", "startrate_l5",
]
# Stage 2 — the fixture. `opp_pts_allowed_pg` is position-aware already: it is
# the points that opponent has conceded per game to this player's position.
FIXTURE_FEATURES = [
    "was_home", "opp_scored_pg", "opp_conceded_pg", "opp_pts_allowed_pg",
    "team_scored_pg", "team_conceded_pg",
]
# Position-specific additions (spec §6): keepers and defenders are paid for
# what the opponent fails to do, attackers for what they do themselves.
POSITION_FEATURES = {
    1: ["saves_l3", "saves_l5"],
    2: ["dc_l3", "dc_l5", "xg_l3", "xa_l3"],
    3: ["xg_l3", "xa_l3", "dc_l3", "dc_l5"],
    4: ["xg_l3", "xg_l5", "xa_l3"],
}
# Events in the horizon view (``build_horizon_xp``): the gameweek being served
# and the two after it.
HORIZON_GWS = 3
HORIZON_COLUMNS = ["code", "season", "gw", "event", "element_type", "team_id",
                   "num_fixtures", "opponents", "p_start", "xp", "xp_started", "fitted",
                   "xp_h1", "xp_h3", "events_covered", "panel_max_gw"]
# Width of the floor/ceiling band, in trailing standard deviations of the
# player's gameweek points. One sigma — a plausible range, not a calibrated
# quantile (distributions are Phase C of the roadmap).
BAND_SIGMA = 1.0


def feature_columns(position: int) -> list[str]:
    """Stage-2 feature list for one position, order-stable and deduplicated."""
    seen: set[str] = set()
    ordered: list[str] = []
    for column in FORM_FEATURES + FIXTURE_FEATURES + POSITION_FEATURES.get(position, []):
        if column not in seen:
            seen.add(column)
            ordered.append(column)
    return ordered


def _flags(rows: pd.DataFrame, column: str) -> pd.Series:
    """A possibly-nullable boolean column as plain 0.0/1.0 floats."""
    return rows[column].astype("boolean").fillna(False).astype("float64")


def fixture_count(rows: pd.DataFrame) -> pd.Series:
    """``num_fixtures`` as a non-negative float; missing means a single fixture."""
    counts = pd.to_numeric(rows.get("num_fixtures"), errors="coerce")
    if counts is None:
        return pd.Series(1.0, index=rows.index)
    return counts.fillna(1.0).clip(lower=0.0).astype("float64")


def per_fixture_label(rows: pd.DataFrame) -> pd.Series:
    """Gameweek points spread over the fixtures that produced them.

    Clipped at one fixture: a row with a label but no recorded fixture is a
    data defect, and dividing by zero would poison the fit.
    """
    return rows["label_points"] / fixture_count(rows).clip(lower=1.0)


@dataclass
class StartModel:
    """Stage 1 — ``P(start)`` and ``P(appear)``, gated on live availability.

    Two ridge heads share the trailing-role features: one regresses ``started``,
    one ``played``. Outputs are clipped to [0, 1] and ordered so appearing is
    never less likely than starting; the gap is the cameo probability.

    Swap point for spec Tier-2: a predicted-lineups feed implements the same
    ``predict`` signature and Stage 2 is untouched.
    """

    alpha: float = RIDGE_ALPHA
    start_: Ridge | None = None
    appear_: Ridge | None = None

    def fit(self, rows: pd.DataFrame) -> "StartModel":
        self.start_ = Ridge(alpha=self.alpha, columns=list(MINUTES_FEATURES)).fit(
            rows, _flags(rows, "started"))
        self.appear_ = Ridge(alpha=self.alpha, columns=list(MINUTES_FEATURES)).fit(
            rows, _flags(rows, "played"))
        return self

    def predict(self, rows: pd.DataFrame,
                availability: pd.Series | None = None) -> pd.DataFrame:
        """Per-row ``p_start``/``p_appear``/``p_cameo``, availability applied."""
        p_start = np.clip(self.start_.predict(rows), 0.0, 1.0)
        p_appear = np.maximum(np.clip(self.appear_.predict(rows), 0.0, 1.0), p_start)
        if availability is not None:
            factor = np.clip(
                pd.to_numeric(availability, errors="coerce").fillna(1.0).to_numpy(float),
                0.0, 1.0)
            p_start, p_appear = p_start * factor, p_appear * factor
        return pd.DataFrame(
            {"p_start": p_start, "p_appear": p_appear, "p_cameo": p_appear - p_start},
            index=rows.index)


@dataclass
class PointsModel:
    """Stage 2 — points for a single fixture, conditional on how a player featured.

    Separate fits for starters and cameos: a substitute's scoring is a
    different process (an appearance point and little else), and pooling them
    drags every starter's estimate toward the bench.
    """

    columns: list[str]
    alpha: float = RIDGE_ALPHA
    min_train_rows: int = MIN_TRAIN_ROWS
    min_cameo_rows: int = MIN_CAMEO_ROWS
    started_: Ridge | None = None
    cameo_: Ridge | None = None
    cameo_mean_: float = 0.0

    def fit(self, rows: pd.DataFrame) -> "PointsModel":
        started = rows[_flags(rows, "started") > 0]
        if len(started) >= self.min_train_rows:
            self.started_ = Ridge(alpha=self.alpha, columns=list(self.columns)).fit(
                started, per_fixture_label(started))
        cameo = rows[(_flags(rows, "played") > 0) & (_flags(rows, "started") == 0)]
        cameo_label = per_fixture_label(cameo)
        self.cameo_mean_ = float(cameo_label.mean()) if len(cameo) else 0.0
        if len(cameo) >= self.min_cameo_rows:
            self.cameo_ = Ridge(alpha=self.alpha, columns=list(self.columns)).fit(
                cameo, cameo_label)
        return self

    @property
    def fitted(self) -> bool:
        return self.started_ is not None

    def expected(self, rows: pd.DataFrame) -> tuple[np.ndarray, np.ndarray]:
        """``(E[points | started], E[points | cameo])`` per fixture, floored at zero.

        Negative expected points are possible arithmetic but not a useful
        prediction — a fixture cannot cost a manager less than a blank.
        """
        started = np.clip(self.started_.predict(rows), 0.0, None)
        if self.cameo_ is not None:
            cameo = np.clip(self.cameo_.predict(rows), 0.0, None)
        else:
            cameo = np.full(len(rows), max(self.cameo_mean_, 0.0))
        return started, cameo

    def drivers(self, rows: pd.DataFrame, top: int = 3) -> pd.Series:
        """Top contributing features to ``E[points | started]``, per row."""
        contributions = self.started_.contributions(rows)
        ordered = contributions.abs().to_numpy().argsort(axis=1)[:, ::-1][:, :top]
        names = np.array(contributions.columns)
        return pd.Series(
            [", ".join(names[row]) for row in ordered], index=rows.index)


@dataclass
class MatchModel:
    """Per-position pair of stages, fitted on completed gameweeks only.

    ``alpha`` is either one ridge strength for every position or a mapping from
    ``element_type`` to its own (missing positions fall back to
    ``RIDGE_ALPHA``).
    """

    alpha: float | dict[int, float] = field(
        default_factory=lambda: dict(SELECTED_ALPHAS))
    min_train_rows: int = MIN_TRAIN_ROWS
    min_cameo_rows: int = MIN_CAMEO_ROWS
    start_: dict[int, StartModel] = field(default_factory=dict)
    points_: dict[int, PointsModel] = field(default_factory=dict)
    spread_: dict[int, float] = field(default_factory=dict)

    def alpha_for(self, position: int) -> float:
        if isinstance(self.alpha, dict):
            return float(self.alpha.get(position, RIDGE_ALPHA))
        return float(self.alpha)

    def fit(self, frame: pd.DataFrame) -> "MatchModel":
        """Fit both stages per position on rows with history and a known label."""
        train = frame[frame["has_history"].astype("boolean").fillna(False)
                      & frame["label_points"].notna()]
        for position in POSITIONS:
            rows = train[train["element_type"] == position]
            if len(rows) < self.min_train_rows:
                logger.debug("position %s: %d rows, not fitted", position, len(rows))
                continue
            alpha = self.alpha_for(position)
            self.start_[position] = StartModel(alpha=alpha).fit(rows)
            points = PointsModel(feature_columns(position), alpha,
                                 self.min_train_rows, self.min_cameo_rows).fit(rows)
            if points.fitted:
                self.points_[position] = points
            # Fallback dispersion for players with no trailing variance of
            # their own (their first gameweeks): what this position typically
            # swings by.
            self.spread_[position] = float(
                pd.to_numeric(rows["pts_sd_std"], errors="coerce").median() or 0.0)
        return self

    @property
    def positions(self) -> list[int]:
        return sorted(set(self.start_) & set(self.points_))

    def predict(self, rows: pd.DataFrame,
                availability: pd.Series | None = None) -> pd.DataFrame:
        """Per-fixture expected points and its components, indexed like ``rows``.

        Rows in a position the model could not fit come back as NaN rather than
        a fabricated zero, so callers can tell "no opinion" from "predicted
        blank".
        """
        columns = ["p_start", "p_appear", "p_cameo", "xp_started", "xp_cameo",
                   "xp_fixture", "xp_spread", "drivers"]
        out = pd.DataFrame(np.nan, index=rows.index, columns=columns)
        out["drivers"] = pd.Series(pd.NA, index=rows.index, dtype="object")
        for position in self.positions:
            mask = rows["element_type"] == position
            subset = rows[mask]
            if subset.empty:
                continue
            gate = None if availability is None else availability[mask]
            chances = self.start_[position].predict(subset, gate)
            points = self.points_[position]
            started, cameo = points.expected(subset)
            out.loc[mask, chances.columns] = chances
            out.loc[mask, "xp_started"] = started
            out.loc[mask, "xp_cameo"] = cameo
            out.loc[mask, "xp_fixture"] = (
                chances["p_start"].to_numpy() * started
                + chances["p_cameo"].to_numpy() * cameo)
            spread = pd.to_numeric(subset["pts_sd_std"], errors="coerce")
            out.loc[mask, "xp_spread"] = spread.fillna(self.spread_.get(position, 0.0))
            out.loc[mask, "drivers"] = points.drivers(subset)
        return out


def _band(xp: pd.Series, spread: pd.Series, p_start: pd.Series,
          fixtures: pd.Series) -> tuple[pd.Series, pd.Series]:
    """Floor/ceiling around ``xp``.

    Scaled by ``p_start`` (a benched player's range collapses toward zero) and
    by ``sqrt(fixtures)`` (independent fixtures add variance, not deviation).
    The floor is clipped at zero: FPL points for a gameweek cannot go negative
    in aggregate for a player who might not feature at all.
    """
    width = BAND_SIGMA * spread * p_start * np.sqrt(fixtures.clip(lower=0.0))
    return (xp - width).clip(lower=0.0), xp + width


def score_panel(model: MatchModel, rows: pd.DataFrame,
                availability: pd.Series | None = None) -> pd.DataFrame:
    """Score gameweek-level panel rows: per-fixture xP scaled by ``num_fixtures``.

    Used by the backtest, where each row is one player-gameweek carrying its own
    fixture count (a blank is zero, a double is two fixtures' worth).
    """
    out = model.predict(rows, availability)
    fixtures = fixture_count(rows)
    out["num_fixtures"] = fixtures
    out["xp"] = out["xp_fixture"] * fixtures
    out["xp_floor"], out["xp_ceiling"] = _band(
        out["xp"], out["xp_spread"], out["p_start"], fixtures)
    return out


def score_fixtures(model: MatchModel, rows: pd.DataFrame,
                   availability: pd.Series | None = None) -> pd.DataFrame:
    """Score one-row-per-fixture input and sum to one row per player.

    Used for serving, where a double gameweek is two rows with *different*
    opponents — each scored against its own fixture, then added.

    ``xp_started`` / ``xp_cameo`` are the Stage-2 conditionals (points given a
    start / given a substitute appearance) summed over the gameweek's
    fixtures, like ``xp``, so a consumer can re-weight them with its own start
    probability (``waiver.apply_role_overrides``). In a double each fixture
    contributes its own conditional (different opponent and venue), not the
    first fixture's twice.
    """
    scored = model.predict(rows, availability)
    scored = pd.concat([rows.reset_index(drop=True), scored.reset_index(drop=True)], axis=1)
    grouped = scored.groupby("code", sort=True)
    summed = grouped.agg(
        xp=("xp_fixture", "sum"),
        num_fixtures=("xp_fixture", "size"),
        p_start=("p_start", "max"),
        p_appear=("p_appear", "max"),
        xp_spread=("xp_spread", "first"),
        xp_started=("xp_started", "sum"),
        xp_cameo=("xp_cameo", "sum"),
        element_type=("element_type", "first"),
        team_id=("team_id", "first"),
        drivers=("drivers", "first"),
    ).reset_index()
    def _opponents(group: pd.DataFrame) -> str:
        """Readable fixture list, e.g. "vSUN, @LIV" — names when we have them."""
        names = (group["opponent_name"].fillna(group["opponent_team"])
                 if "opponent_name" in group else group["opponent_team"])
        return ", ".join(f"{'v' if home else '@'}{opponent}"
                         for home, opponent in zip(group["was_home"], names))

    summed["opponents"] = grouped.apply(_opponents, include_groups=False).to_numpy()
    summed["xp_floor"], summed["xp_ceiling"] = _band(
        summed["xp"], summed["xp_spread"], summed["p_start"], summed["num_fixtures"])
    return summed


def walk_forward(frame: pd.DataFrame, min_gw: int = MIN_TRAIN_GW,
                 alpha: float | dict[int, float] | None = None,
                 min_train_rows: int = MIN_TRAIN_ROWS) -> pd.DataFrame:
    """Refit on gameweeks 1..t, predict t+1, for every t — within each season.

    Returns ``frame``'s predicted rows with the model's columns attached. The
    features were already built to see only prior gameweeks; this loop adds the
    matching guarantee for the *labels*, so nothing the model learned from was
    unknown at the deadline it is being scored on.
    """
    alpha = dict(SELECTED_ALPHAS) if alpha is None else alpha
    predictions = []
    for season, season_frame in frame.groupby("season", sort=True):
        gameweeks = sorted(int(gw) for gw in season_frame["gw"].dropna().unique())
        for target_gw in [gw for gw in gameweeks if gw > min_gw]:
            train = season_frame[season_frame["gw"] < target_gw]
            target = season_frame[season_frame["gw"] == target_gw]
            if target.empty:
                continue
            model = MatchModel(alpha=alpha, min_train_rows=min_train_rows).fit(train)
            if not model.positions:
                continue
            scored = score_panel(model, target)
            predictions.append(pd.concat([target, scored], axis=1))
        logger.info("walk-forward: season %s, %d gameweeks predicted",
                    season, max(0, len([g for g in gameweeks if g > min_gw])))
    if not predictions:
        return pd.DataFrame(columns=list(frame.columns) + ["xp"])
    return pd.concat(predictions, ignore_index=True)


def compare(scored: pd.DataFrame, pool: str,
            fraction: float = me.TOP_FRACTION) -> pd.DataFrame:
    """Score the model against every naive baseline, per position, one pool."""
    rows = []
    predictors = {"model_xp": "xp", **me.BASELINES}
    for code, name in POSITIONS.items():
        subset = scored[scored["element_type"] == code]
        if subset.empty:
            continue
        for label, column in predictors.items():
            if column not in subset.columns:
                continue
            rows.append({
                "pool": pool, "position": name, "predictor": label,
                **me.score_predictor(subset, column, label, fraction,
                                     point_scale=True if label == "model_xp" else None),
            })
    return pd.DataFrame(rows)


def start_calibration(scored: pd.DataFrame) -> pd.DataFrame:
    """Stage 1 backtest: does ``p_start`` predict actually starting?

    Reports the Brier score (lower is better; 0.25 is a coin flip) and, in
    deciles of predicted probability, the observed start rate — the honest test
    of a probability, as distinct from a ranking.
    """
    usable = scored.dropna(subset=["p_start"]).copy()
    usable["actual"] = _flags(usable, "started")
    rows = []
    for code, name in POSITIONS.items():
        subset = usable[usable["element_type"] == code]
        if subset.empty:
            continue
        rows.append({
            "position": name,
            "brier": float(((subset["p_start"] - subset["actual"]) ** 2).mean()),
            "predicted_rate": float(subset["p_start"].mean()),
            "actual_rate": float(subset["actual"].mean()),
            "n": int(len(subset)),
        })
    return pd.DataFrame(rows)


def upcoming_fixture_rows(bootstrap: dict, gw: int, season: str) -> pd.DataFrame:
    """One stub row per (player, fixture) for an upcoming gameweek.

    The draft bootstrap carries a rolling window of future fixtures keyed by
    event. Each player gets a row per fixture their team plays that gameweek —
    zero rows for a blank, two for a double — with only the facts known before
    kickoff (opponent, venue). Outcome columns are left absent so that, once
    appended to the panel, ``build_match_frame`` computes their trailing
    features from completed gameweeks alone.
    """
    fixtures = (bootstrap.get("fixtures") or {}).get(str(gw)) or []
    teams = {int(t["id"]): t.get("short_name") or t.get("name")
             for t in bootstrap.get("teams") or []}
    per_team: dict[int, list[tuple[int, bool]]] = {}
    for fixture in fixtures:
        home, away = fixture.get("team_h"), fixture.get("team_a")
        if home is None or away is None:
            continue
        per_team.setdefault(int(home), []).append((int(away), True))
        per_team.setdefault(int(away), []).append((int(home), False))
    rows = []
    for element in bootstrap.get("elements") or []:
        team = element.get("team")
        if team is None:
            continue
        for opponent, was_home in per_team.get(int(team), []):
            rows.append({
                "code": int(element["code"]),
                "season": season,
                "gw": int(gw),
                "element_type": int(element["element_type"]),
                "team_id": int(team),
                "opponent_team": opponent,
                "opponent_name": teams.get(opponent),
                "was_home": was_home,
                "num_fixtures": len(per_team.get(int(team), [])),
                "played": False,
            })
    return pd.DataFrame(rows)


def availability_series(bootstrap: dict, codes: pd.Series) -> pd.Series:
    """Live availability factor per player code, aligned to ``codes``."""
    by_code = {int(e["code"]): availability_factor(e)
               for e in bootstrap.get("elements") or []}
    return codes.map(by_code).astype("float64").fillna(1.0)


def stub_frame(history: pd.DataFrame, stubs: pd.DataFrame, season: str,
               gw: int) -> tuple[pd.DataFrame, pd.DataFrame]:
    """``(train, target)`` for one gameweek, built the way serving builds them.

    ``stubs`` are outcome-free rows for gameweek ``gw`` of ``season`` (from the
    bootstrap when serving, from the panel when evaluating); appending them to
    ``history`` *before* building features is what keeps serving and training
    consistent: the same shift-and-roll code path produces both, so a feature
    can never mean one thing in the backtest and another on Sunday morning.
    ``train`` is every labelled row, ``target`` the stub rows with features.

    A double is two stub rows for one player in one gameweek, and player form
    is built by shifting and rolling over a player's rows — so the second stub
    would see the first's missing outcome as its "last gameweek" (``mins_l1``
    NaN, one observation short in every window). Player form is therefore
    computed from one stub per (player, gameweek) and attached to each of its
    fixtures; only the fixture columns (opponent, venue, opponent strength)
    differ between a double's rows.
    """
    key = ["code", "season", "gw"]
    single = stubs.drop_duplicates(key)
    frame = build_match_frame(pd.concat([history, single], ignore_index=True))
    in_gw = (frame["season"] == season) & (frame["gw"] == gw)
    train, target = frame[frame["label_points"].notna()], frame[in_gw]
    if len(single) == len(stubs):
        return train, target
    form = [*player_form_columns(), "is_startable", "has_history"]
    fixtures = build_match_frame(pd.concat([history, stubs], ignore_index=True))
    fixtures = fixtures[(fixtures["season"] == season) & (fixtures["gw"] == gw)]
    target = fixtures.drop(columns=form).merge(target[key + form], on=key, how="left")
    return train, target[fixtures.columns]


def completed_before(panel: pd.DataFrame, season: str, gw: int) -> pd.DataFrame:
    """``panel`` without ``season`` rows at or after ``gw``: the as-of cutoff.

    A builder serving gameweek ``gw`` must not see that gameweek's own outcomes
    (or any later one's): they would be trained on, and a completed ``gw`` row
    would sit among the targets. Callers normally pass a panel that already
    stops before ``gw``; when one does not (a refreshed panel, a hand-run CLI),
    the offending rows are dropped with a WARNING rather than silently leaked.
    """
    late = (panel["season"] == season) & (panel["gw"] >= int(gw))
    if late.any():
        logger.warning("panel holds %d %s row(s) at gw >= %d (gw %s); dropped so the "
                       "gw %d forecast uses only earlier gameweeks", int(late.sum()), season,
                       gw, ", ".join(str(g) for g in sorted(panel.loc[late, "gw"].unique())), gw)
        return panel[~late]
    return panel


def _fit_for_gw(panel: pd.DataFrame, bootstrap: dict, gw: int, season: str,
                alpha: float | dict[int, float] | None,
                min_train_rows: int) -> tuple[MatchModel, pd.DataFrame]:
    """``(model, target)`` for serving gameweek ``gw``: the model fitted on
    every completed row, and that gameweek's fixture stubs with their features.

    Shared by ``build_gw_xp`` and ``build_horizon_xp`` so the first horizon
    event is the next-gameweek forecast by construction, not by coincidence.
    Raises ValueError when the bootstrap has no fixtures for ``gw`` or no
    position has enough rows to fit.
    """
    stubs = upcoming_fixture_rows(bootstrap, gw, season)
    if stubs.empty:
        raise ValueError(f"no fixtures for gameweek {gw} in the bootstrap")
    train, target = stub_frame(panel, stubs, season, gw)
    model = MatchModel(alpha=alpha or dict(SELECTED_ALPHAS),
                       min_train_rows=min_train_rows).fit(train)
    if not model.positions:
        raise ValueError("no position had enough training rows to fit")
    return model, target


def build_gw_xp(panel: pd.DataFrame, bootstrap: dict, gw: int, season: str,
                alpha: float | dict[int, float] | None = None,
                min_train_rows: int = MIN_TRAIN_ROWS) -> pd.DataFrame:
    """Fit on everything completed and score the upcoming gameweek.

    Features come from ``stub_frame``, the path ``served_walk_forward`` also
    evaluates through. Rows of ``season`` at or after ``gw`` are dropped first
    (``completed_before``), as ``build_horizon_xp`` does, so the two stay equal.
    """
    panel = completed_before(panel, season, gw)
    model, target = _fit_for_gw(panel, bootstrap, gw, season, alpha, min_train_rows)
    availability = availability_series(bootstrap, target["code"])
    scored = score_fixtures(model, target, availability)
    scored["season"], scored["gw"] = season, gw
    scored["panel_max_gw"] = panel_max_gw(panel, season)
    return scored.sort_values("xp", ascending=False).reset_index(drop=True)


def horizon_gameweeks(first_gw: int, n_events: int = HORIZON_GWS) -> list[int]:
    """The consecutive events of a horizon starting at ``first_gw``."""
    return list(range(int(first_gw), int(first_gw) + n_events))


def _horizon_players(bootstrap: dict) -> pd.DataFrame:
    """One identity row per bootstrap element that has a club: the horizon's
    player grid (a blank needs a row, and a blank has no fixture stub)."""
    rows = [{"code": int(e["code"]), "element_type": int(e["element_type"]),
             "team_id": int(e["team"])}
            for e in bootstrap.get("elements") or [] if e.get("team") is not None]
    return pd.DataFrame(rows, columns=["code", "element_type", "team_id"]).drop_duplicates("code")


def build_horizon_xp(panel: pd.DataFrame, bootstrap: dict, season: str,
                     gws: list[int] | None = None,
                     alpha: float | dict[int, float] | None = None,
                     min_train_rows: int = MIN_TRAIN_ROWS) -> pd.DataFrame:
    """Expected points per event over the next few gameweeks — a schedule view.

    ``gws`` are the events to score, the first being the gameweek ``N`` being
    served (default: ``horizon_gameweeks(next_gameweek(bootstrap))``, i.e.
    N, N+1, N+2). One model is fitted, exactly as ``build_gw_xp`` fits it for
    ``N``; every event is then scored with **feature-freeze**:

    * player form and the carried team form (``team_*_pg``) are the as-of-``N``
      values — nobody knows GW ``N``'s outcomes yet, so form cannot be rolled
      forward. Mechanically, a later event's fixture stubs are relabelled to
      gameweek ``N`` before ``stub_frame`` builds their features.
    * the fixture columns (``opponent_team``, ``was_home``, ``num_fixtures``
      and the opponent's ``opp_*_pg``, also as of ``N``) are that event's own.

    So the events differ only by who is played and where: this ignores form
    drift over the horizon by design. The bootstrap's availability factor is
    applied unchanged to every event (a doubt for ``N`` is assumed to persist;
    a departed "u" player is 0 throughout) — conservative, and documented in
    MATCH_MODEL_SPEC.md.

    Returns one row per (code, event) for every bootstrap player with a club
    and every *covered* event (one the bootstrap holds fixtures for): ``xp``,
    ``p_start``, ``xp_started``, ``opponents``, ``num_fixtures``. A blank is a
    row with ``num_fixtures`` 0 and ``xp`` 0.0; a double is one row whose
    ``xp`` sums both fixtures. Each row also carries the per-code summary
    ``xp_h1`` (the first event — equal to ``build_gw_xp``'s ``xp`` bit for
    bit), ``xp_h3`` (the sum over the covered events) and ``events_covered``
    (how many of ``gws`` the bootstrap covered; fewer than requested logs a
    WARNING and ``xp_h3`` sums what there is). ``fitted`` is False for a
    position the panel was too thin to fit: its ``xp`` 0.0 is "no opinion",
    as in ``build_gw_xp``. ``gw`` is ``N`` on every row and ``panel_max_gw``
    the freshness stamp, so ``waiver.read_gw_xp`` validates the file like an
    ``xp_gw{N}`` one.

    Rows of ``season`` at or after ``N`` are dropped first (with a WARNING,
    see ``completed_before``): a panel refreshed past the deadline must not
    train on, or featurise from, outcomes the forecast is meant to predict.

    Raises ValueError when the first event has no fixtures or nothing fits.
    """
    gws = horizon_gameweeks(next_gameweek(bootstrap)) if gws is None else [int(g) for g in gws]
    if not gws:
        raise ValueError("no gameweeks to score")
    first = gws[0]
    panel = completed_before(panel, season, first)
    model, first_target = _fit_for_gw(panel, bootstrap, first, season, alpha, min_train_rows)
    players = _horizon_players(bootstrap)
    # Every feature is computed within a season (matchfeatures groups by it),
    # so the later events' stubs need only this season's rows behind them —
    # the same values as the full panel gives, without rebuilding the archive.
    current = panel[panel["season"] == season]
    per_event, missing = [], []
    for event in gws:
        if event == first:
            target = first_target
        else:
            stubs = upcoming_fixture_rows(bootstrap, event, season)
            if stubs.empty:
                missing.append(event)
                continue
            # Feature-freeze: the event's fixtures, featurised as of gameweek N.
            _, target = stub_frame(current, stubs.assign(gw=first), season, first)
        scored = score_fixtures(model, target, availability_series(bootstrap, target["code"]))
        rows = players.merge(
            scored[["code", "num_fixtures", "opponents", "p_start", "xp", "xp_started"]],
            on="code", how="left")
        blank = rows["num_fixtures"].isna()
        rows["num_fixtures"] = rows["num_fixtures"].fillna(0).astype("int64")
        rows["opponents"] = rows["opponents"].fillna("")
        rows.loc[blank, ["xp", "xp_started"]] = 0.0
        rows["event"] = event
        per_event.append(rows)
    if missing:
        logger.warning("horizon from gw %d: the bootstrap has no fixtures for gw %s — "
                       "%d of %d events covered, xp_h3 sums those", first,
                       ", ".join(str(g) for g in missing), len(per_event), len(gws))
    # Summed in event order with plain float adds, so a blank contributes an
    # exact 0.0 and xp_h3 is reproducible from the per-event rows.
    first_xp = per_event[0].set_index("code")["xp"]
    total = first_xp.copy()
    for rows in per_event[1:]:
        total = total + rows.set_index("code")["xp"]
    out = pd.concat(per_event, ignore_index=True)
    out["xp_h1"] = out["code"].map(first_xp)
    out["xp_h3"] = out["code"].map(total)
    out["events_covered"] = len(per_event)
    out["fitted"] = out["element_type"].isin(model.positions)
    out["season"], out["gw"] = season, first
    out["panel_max_gw"] = panel_max_gw(panel, season)
    out = out.sort_values(["xp_h3", "code", "event"], ascending=[False, True, True])
    return out[HORIZON_COLUMNS].reset_index(drop=True)


def horizon_table(horizon: pd.DataFrame) -> pd.DataFrame:
    """A ``build_horizon_xp`` frame as one row per player: ``xp_h1``, ``xp_h3``
    and one ``gw{event}`` column per covered event holding
    ``"<opponents> <xp>"`` ("-" for a blank). For printing and spot checks."""
    cells = horizon.assign(cell=[
        f"{opponents} {xp:.2f}" if fixtures else "-"
        for opponents, xp, fixtures in zip(horizon["opponents"], horizon["xp"],
                                           horizon["num_fixtures"])])
    wide = cells.pivot(index="code", columns="event", values="cell")
    wide.columns = [f"gw{int(event)}" for event in wide.columns]
    summary = horizon.drop_duplicates("code").set_index("code")[
        ["element_type", "xp_h1", "xp_h3", "events_covered"]]
    return (summary.join(wide).reset_index()
            .sort_values(["xp_h3", "code"], ascending=[False, True]).reset_index(drop=True))


def panel_stub_rows(rows: pd.DataFrame) -> pd.DataFrame:
    """Completed panel rows reduced to what was known before kickoff.

    The panel-side twin of ``upcoming_fixture_rows``: the same pre-kickoff
    columns, ``played`` forced False, every outcome dropped — so a stub built
    from a finished gameweek yields exactly the features serving would have
    built for it.
    """
    present = [column for column in PRE_KICKOFF_COLUMNS if column in rows.columns]
    return rows[present].assign(played=False).reset_index(drop=True)


def _attach_outcomes(scored: pd.DataFrame, actual: pd.DataFrame) -> pd.DataFrame:
    """Copy the realized outcome columns of ``actual`` onto scored stub rows, by code."""
    if actual["code"].duplicated().any():
        raise ValueError("panel has more than one row per (code, season, gw)")
    outcomes = actual.set_index("code")
    out = scored.copy()
    for column in OUTCOME_COLUMNS:
        if column in outcomes.columns:
            out[column] = out["code"].map(outcomes[column])
    out["label_points"] = out["total_points"]
    return out


def season_start(season: str) -> int:
    """Start year of a season label such as ``"2026-27"`` — its chronological key."""
    try:
        return int(str(season).split("-", 1)[0])
    except ValueError as exc:
        raise ValueError(f"season {season!r} is not of the form YYYY-YY") from exc


def served_walk_forward(panel: pd.DataFrame, season: str, eval_gws: list[int],
                        alpha: float | dict[int, float] | None = None,
                        min_train_rows: int = MIN_TRAIN_ROWS) -> pd.DataFrame:
    """Score finished gameweeks of ``season`` exactly as they would have been served.

    For each target gameweek ``N``: history = every row of the seasons that
    *started before* ``season`` (later ones did not exist at that deadline)
    plus ``season``'s rows with ``gw < N``; the panel's gameweek-``N`` rows are
    stripped to outcome-free stubs (``panel_stub_rows``) and featurised through
    ``stub_frame`` — the path ``build_gw_xp`` serves through — so serving
    parity holds by construction. Outcomes are attached only after features
    and predictions exist.

    Known divergence — double and blank gameweeks. Serving
    (``score_fixtures``) scores each real fixture of a double against its own
    opponent and sums. The panel records no opponent for a double-gameweek row
    (a known ingest gap, see MODEL_ROADMAP.md), so there are no per-fixture
    stubs to build: such a row is scored once with imputed opponent features
    and multiplied by ``num_fixtures`` (``score_panel``). A blank row
    (``num_fixtures == 0``) scores 0, where serving has no row at all.
    Single-fixture gameweeks are unaffected.

    Takes the raw ``panel``, not a built frame: the frame is rebuilt per
    target gameweek, as serving does. Returns the scored rows with features,
    model columns and realized outcomes, in the shape ``walk_forward`` returns.
    """
    alpha = dict(SELECTED_ALPHAS) if alpha is None else alpha
    start = season_start(season)
    others = panel[panel["season"].map(season_start) < start]
    current = panel[panel["season"] == season]
    predictions = []
    for target_gw in sorted(set(eval_gws)):
        actual = current[current["gw"] == target_gw]
        if actual.empty:
            continue
        history = pd.concat([others, current[current["gw"] < target_gw]],
                            ignore_index=True)
        train, target = stub_frame(history, panel_stub_rows(actual), season, target_gw)
        model = MatchModel(alpha=alpha, min_train_rows=min_train_rows).fit(train)
        if not model.positions:
            continue
        target = target.reset_index(drop=True)
        scored = score_panel(model, target).drop(columns="num_fixtures")
        predictions.append(_attach_outcomes(pd.concat([target, scored], axis=1), actual))
    logger.info("served walk-forward: season %s, %d gameweeks predicted",
                season, len(predictions))
    if not predictions:
        return pd.DataFrame(columns=list(panel.columns) + ["xp"])
    return pd.concat(predictions, ignore_index=True)


def panel_max_gw(panel: pd.DataFrame, season: str) -> int:
    """Last gameweek of ``season`` present in the training panel (0 = none).

    The panel holds finished gameweeks only, so this is the last finished GW
    the model saw. ``build_gw_xp`` stamps it on every row as ``panel_max_gw``
    and ``waiver.read_gw_xp`` rejects an ``xp_gw{N}`` file unless it equals
    the last finished gameweek (``gameweeks.finished_gameweeks``: the bootstrap
    flag, or every fixture ended; N-1 between gameweeks, N-2 while
    N-1 is in play) — an xP file trained on an unrefreshed panel is stale
    even if its ``gw`` matches.
    """
    in_season = panel.loc[panel["season"] == season, "gw"]
    return int(in_season.max()) if not in_season.empty else 0


def next_gameweek(bootstrap: dict, now: datetime | None = None) -> int:
    """The gameweek to forecast.

    Order: (1) ``events.current`` if it is unfinished and its deadline is still
    in the future (not started, e.g. before the GW1 deadline); (2) ``events.next``;
    (3) the first unfinished event with a future deadline. Mid-GW (past deadline, unfinished) therefore
    yields current+1. Assumption, unverified against a real pre-GW1 draft
    bootstrap: before the first deadline the API may report current=1 with
    next=2, which rule (1) corrects. Accepts the draft shape (``events`` =
    {"current", "next", "data"}) or a plain list. ``now`` is injectable for
    tests. Raises ValueError when none apply (season over, or only locked events).
    """
    now = now or datetime.now(timezone.utc)
    events = bootstrap.get("events") or []
    current = nxt = None
    is_list_shape = not isinstance(events, dict)
    if isinstance(events, dict):
        current, nxt = events.get("current"), events.get("next")
        events = events.get("data") or []
    if current is not None:
        event = next((e for e in events if int(e["id"]) == int(current)), None)
        deadline = _parse_deadline(event.get("deadline_time")) if event else None
        if event and not event.get("finished") and deadline and deadline > now:
            return int(current)
    if nxt is not None:
        return int(nxt)
    unfinished = [e for e in events if not e.get("finished")]
    if not unfinished:
        raise ValueError("no next gameweek in the bootstrap (season over?)")
    if is_list_shape:
        # Plain-list shape has no current/next: prefer the is_next flag, then the
        # first unfinished event that has not yet passed its deadline.
        flagged = [int(e["id"]) for e in unfinished if e.get("is_next")]
        if flagged:
            return min(flagged)
        upcoming = [int(e["id"]) for e in unfinished
                    if (d := _parse_deadline(e.get("deadline_time"))) and d > now]
        if upcoming:
            return min(upcoming)
    # Final fallback: an unfinished event past its deadline is locked, not actionable.
    actionable = [int(e["id"]) for e in unfinished
                  if (d := _parse_deadline(e.get("deadline_time"))) and d > now]
    if not actionable:
        raise ValueError("no actionable next gameweek in the bootstrap")
    return min(actionable)


def _parse_deadline(value: str | None) -> datetime | None:
    """Parse an ISO deadline like 2026-10-10T10:00:00Z; None if absent/invalid."""
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _gw_arg(value: str) -> str:
    """argparse type for --gw: a positive integer or the literal 'next'."""
    if value == "next":
        return value
    try:
        if int(value) > 0:
            return value
    except ValueError:
        pass
    raise argparse.ArgumentTypeError(f"--gw must be a positive integer or 'next', got {value!r}")


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[3].parent


def _eligible(scored: pd.DataFrame, startable_only: bool = True) -> pd.DataFrame:
    """Predicted rows that can be scored fairly: history, and optionally startable."""
    out = scored[scored["has_history"].astype("boolean").fillna(False)]
    if startable_only:
        out = out[out["is_startable"].astype("boolean").fillna(False)]
    return out


def backtest(frame: pd.DataFrame, min_gw: int = MIN_TRAIN_GW,
             grid: list[float] | None = None,
             selection_max_gw: int = SELECTION_MAX_GW,
             fraction: float = me.TOP_FRACTION,
             min_train_rows: int = MIN_TRAIN_ROWS) -> tuple[dict, pd.DataFrame, pd.DataFrame]:
    """Choose the ridge strength on early gameweeks, then score the later ones.

    Returns ``(selected_alphas, selection_table, heldout_rows)``. The split is
    the point: tuning on the same gameweeks the result is quoted on would turn
    "beats the baseline" into a statement about one season's noise. Each
    position's held-out predictions come from the run at *its own* selected
    alpha, so the reported model is exactly the one this module ships.
    """
    grid = list(grid or ALPHA_GRID)
    by_code = {name: code for code, name in POSITIONS.items()}
    runs = {alpha: walk_forward(frame, min_gw=min_gw, alpha=alpha,
                                min_train_rows=min_train_rows) for alpha in grid}

    selection = []
    for alpha, scored in runs.items():
        window = _eligible(scored)
        window = window[window["gw"] <= selection_max_gw]
        report = compare(window, "selection", fraction)
        for _, row in report[report["predictor"] == "model_xp"].iterrows():
            selection.append({"alpha": alpha, "position": row["position"],
                              "spearman": row["spearman"]})
    selection_table = pd.DataFrame(selection)
    best = selection_table.loc[selection_table.groupby("position")["spearman"].idxmax()]
    selected = {by_code[row["position"]]: float(row["alpha"]) for _, row in best.iterrows()}

    heldout = pd.concat(
        [runs[alpha][(runs[alpha]["gw"] > selection_max_gw)
                     & (runs[alpha]["element_type"] == code)]
         for code, alpha in selected.items()],
        ignore_index=True)
    return selected, selection_table, heldout


def summarise(scored: pd.DataFrame, fraction: float = me.TOP_FRACTION) -> pd.DataFrame:
    """Model against the best naive baseline, per position, on one row each."""
    return best_baseline(compare(scored, "startable", fraction))


def best_baseline(report: pd.DataFrame) -> pd.DataFrame:
    """Model against the best naive baseline per position, from a ``compare`` report."""
    model = report[report["predictor"] == "model_xp"].set_index("position")
    others = report[report["predictor"] != "model_xp"]
    best = others.loc[others.groupby("position")["spearman"].idxmax()].set_index("position")
    return pd.DataFrame({
        "model": model["spearman"],
        "baseline": best["spearman"],
        "baseline_name": best["predictor"],
        "delta": model["spearman"] - best["spearman"],
        "model_top_frac": model["top_frac"],
        "baseline_top_frac": best["top_frac"],
        "model_mae": model["mae"],
        "gws": model["gws"],
    })


def _print_backtest(frame: pd.DataFrame, min_gw: int, fraction: float,
                    selection_max_gw: int) -> pd.DataFrame:
    selected, selection_table, heldout = backtest(
        frame, min_gw=min_gw, selection_max_gw=selection_max_gw, fraction=fraction)

    print(f"\n== ridge alpha selection (GW {min_gw + 1}-{selection_max_gw}) ==")
    print(selection_table.pivot(index="alpha", columns="position",
                                values="spearman").round(4).to_string())
    print("selected: " + ", ".join(
        f"{POSITIONS[code]}={alpha:g}" for code, alpha in sorted(selected.items())))

    startable = _eligible(heldout)
    print(f"\n== HELD OUT (GW>{selection_max_gw}), startable pool: "
          "mean per-gameweek Spearman ==")
    print(compare(startable, "startable", fraction)
          .pivot(index="predictor", columns="position", values="spearman")
          .round(3).to_string())

    print(f"\n== HELD OUT (GW>{selection_max_gw}): model vs best baseline ==")
    print(summarise(startable, fraction).round(3).to_string())

    print("\n== HELD OUT: full panel pool (context, not the decision set) ==")
    print(summarise(_eligible(heldout, startable_only=False), fraction).round(3).to_string())

    print("\n== HELD OUT: stage 1 P(start) calibration (startable pool) ==")
    print(start_calibration(startable).round(3).to_string(index=False))

    result = compare(startable, "startable", fraction)
    result["window"] = f"heldout_gw{selection_max_gw + 1}+"
    return result


def live_eval(panel: pd.DataFrame, season: str, eval_gws: list[int],
              fraction: float = me.TOP_FRACTION,
              min_train_rows: int = MIN_TRAIN_ROWS) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Score a live season the way it is served (``served_walk_forward``).

    Returns ``(report, calibration)``: one report row per (pool, position,
    predictor) for the startable and full pools, and the Stage-1 calibration on
    the startable pool. Alphas are the shipped ``SELECTED_ALPHAS`` — nothing is
    tuned on these gameweeks. ``matcheval.MIN_EVAL_GW`` (a 2025-26 default) is
    replaced by the first evaluated gameweek.
    """
    scored = served_walk_forward(panel, season, eval_gws, alpha=dict(SELECTED_ALPHAS),
                                 min_train_rows=min_train_rows)
    if scored.empty:
        raise ValueError(f"no gameweeks of {season} among {eval_gws} could be scored")
    first = min(eval_gws)
    startable = me.eligible(scored, startable_only=True, min_gw=first)
    everyone = me.eligible(scored, startable_only=False, min_gw=first)
    report = pd.concat([compare(startable, "startable", fraction),
                        compare(everyone, "all", fraction)], ignore_index=True)
    report["window"] = f"{season}_gw{first}-{max(eval_gws)}"
    return report, start_calibration(startable)


def _gw_range(value: str) -> list[int]:
    """argparse type for --eval-gws: ``2-5``, ``3`` or ``2,4,5``."""
    try:
        if "-" in value:
            low, high = value.split("-", 1)
            gws = list(range(int(low), int(high) + 1))
        else:
            gws = [int(part) for part in value.split(",")]
    except ValueError:
        gws = []
    if not gws or min(gws) < 1:
        raise argparse.ArgumentTypeError(
            f"--eval-gws must look like 2-5, 3 or 2,4,5; got {value!r}")
    return gws


def _print_live_eval(report: pd.DataFrame, calibration: pd.DataFrame,
                     season: str, eval_gws: list[int]) -> None:
    print(f"\n== LIVE CHECK {season} GW{min(eval_gws)}-{max(eval_gws)}: as-of "
          "walk-forward, trained on archive + earlier GWs of the season ==")
    if 2 in eval_gws:
        print("caveat: GW2 form = 1 gameweek")
    print(f"caveat: every metric is the mean over at most {len(eval_gws)} "
          "gameweeks (see gws), so noise is large")
    for pool, title in (("startable", "startable pool"), ("all", "full pool")):
        view = report[report["pool"] == pool]
        print(f"\n-- {title}: mean per-gameweek Spearman --")
        print(view.pivot(index="predictor", columns="position", values="spearman")
              .round(3).to_string())
        print(f"gws per row: {sorted(view['gws'].unique().tolist())}")
        print(f"-- {title}: model vs best baseline --")
        print(best_baseline(view).round(3).to_string())
    print("\n-- stage 1 P(start) (startable pool): Brier, predicted vs actual rate --")
    print(calibration.round(3).to_string(index=False))


def _out_path(out: Path | None, default: Path) -> Path:
    """``--out`` resolved: absent → ``default``; an existing directory → the
    default file name inside it; anything else is the file to write.

    The directory must already exist: argparse's ``Path`` drops a trailing
    slash, so ``--out newdir/`` for a missing ``newdir`` writes a file named
    ``newdir``."""
    if out is None:
        return default
    return out / default.name if out.is_dir() else out


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    root = _repo_root()
    parser = argparse.ArgumentParser(
        description="Match expected-points model: walk-forward backtest and per-GW xP")
    parser.add_argument("--panel", type=Path, nargs="+",
                        default=[root / "data/derived/ml/player_gameweeks.parquet"],
                        help="one or more panels; several are concatenated so a new "
                             "season can be scored with the archive behind it")
    parser.add_argument("--alpha", type=float, default=None,
                        help="one ridge strength for every position "
                             "(default: the per-position SELECTED_ALPHAS)")
    parser.add_argument("--min-gw", type=int, default=MIN_TRAIN_GW)
    parser.add_argument("--top-fraction", type=float, default=me.TOP_FRACTION)
    parser.add_argument("--backtest", action="store_true",
                        help="run the walk-forward evaluation and print the report")
    parser.add_argument("--selection-max-gw", type=int, default=SELECTION_MAX_GW,
                        help="last gameweek used to select alpha; later ones are held out")
    parser.add_argument("--eval-season", type=str, default=None,
                        help="score this live season as-of (trained on the other "
                             "panels + its own earlier GWs); needs --eval-gws")
    parser.add_argument("--eval-gws", type=_gw_range, default=None,
                        help="gameweeks to score with --eval-season, e.g. 2-5")
    parser.add_argument("--gw", type=_gw_arg, default=None,
                        help="build xp_gw{N}.parquet for this upcoming gameweek; "
                             "'next' picks the first unfinished one from the bootstrap")
    parser.add_argument("--horizon", action="store_true",
                        help="with --gw: build xp_horizon_gw{N}.parquet (gameweeks N..N+"
                             f"{HORIZON_GWS - 1}, features frozen at N) instead of xp_gw{{N}}")
    parser.add_argument("--season", type=str, default=None,
                        help="season for --gw, e.g. 2026-27 (also picks the data root)")
    parser.add_argument("--bootstrap", type=Path, default=None)
    parser.add_argument("--out", type=Path, default=None,
                        help="output file, or a directory to write the default "
                             "file name into")
    args = parser.parse_args(argv)

    # A missing or empty panel (new season, no finished GW yet) is skipped, not concatenated.
    panels = []
    for path in args.panel:
        if not path.exists():
            logger.warning("panel %s not found; skipping", path)
            continue
        frame = pd.read_parquet(path)
        if not frame.empty:
            panels.append(frame)
    if not panels:
        parser.error("no usable --panel (all missing or empty); nothing to train on")
    panel = pd.concat(panels, ignore_index=True)

    if args.backtest:
        frame = build_match_frame(panel)
        result = _print_backtest(frame, args.min_gw, args.top_fraction,
                                 args.selection_max_gw)
        out = _out_path(args.out, root / "data/derived/ml/match_model_backtest.csv")
        out.parent.mkdir(parents=True, exist_ok=True)
        result.to_csv(out, index=False)
        logger.info("wrote %s", out)
        return 0

    if args.eval_season is not None:
        if args.eval_gws is None:
            parser.error("--eval-season requires --eval-gws")
        if args.eval_season not in set(panel["season"]):
            parser.error(f"season {args.eval_season} not in the supplied panels")
        report, calibration = live_eval(
            panel, args.eval_season, args.eval_gws, args.top_fraction)
        _print_live_eval(report, calibration, args.eval_season, args.eval_gws)
        span = f"gw{min(args.eval_gws)}-{max(args.eval_gws)}"
        out = _out_path(args.out, root / f"data/derived/{args.eval_season}/ml"
                        / f"match_model_eval_{span}.csv")
        out.parent.mkdir(parents=True, exist_ok=True)
        report[["pool", "position", "predictor", "spearman", "top_frac", "mae",
                "gws", "window"]].to_csv(out, index=False)
        logger.info("wrote %s", out)
        return 0

    if args.gw is None:
        parser.error("choose one of --backtest, --eval-season or --gw")

    season = args.season
    if season is None:
        parser.error("--gw requires --season")
    bootstrap_path = args.bootstrap or (
        root / f"data/raw/{season}/bootstrap/bootstrap-static.json")
    bootstrap = json.loads(Path(bootstrap_path).read_text(encoding="utf-8"))
    gw = next_gameweek(bootstrap) if args.gw == "next" else int(args.gw)
    # raw/<season>/bootstrap/bootstrap-static.json -> raw/<season>/gw
    provisional = panel_provisional_gws(panel, season, bootstrap,
                                        Path(bootstrap_path).parent.parent / "gw")
    alpha = args.alpha or dict(SELECTED_ALPHAS)
    ml_dir = root / f"data/derived/{season}/ml"
    if args.horizon:
        horizon = build_horizon_xp(panel, bootstrap, season, horizon_gameweeks(gw), alpha=alpha)
        out = _out_path(args.out, ml_dir / f"xp_horizon_gw{gw}.parquet")
        out.parent.mkdir(parents=True, exist_ok=True)
        write_xp(horizon, out, provisional_gws=provisional)
        events = sorted(int(e) for e in horizon["event"].unique())
        logger.info("wrote %s (%d players, events %s)", out, horizon["code"].nunique(), events)
        print(horizon_table(horizon).head(20).round(2).to_string(index=False))
        return 0
    scored = build_gw_xp(panel, bootstrap, gw, season, alpha=alpha)
    out = _out_path(args.out, ml_dir / f"xp_gw{gw}.parquet")
    out.parent.mkdir(parents=True, exist_ok=True)
    write_xp(scored, out, provisional_gws=provisional)
    logger.info("wrote %s (%d players)", out, len(scored))
    print(scored.head(20)[
        ["code", "element_type", "opponents", "p_start", "xp", "xp_floor",
         "xp_ceiling", "drivers"]].round(2).to_string(index=False))
    return 0


GENERATED_AT_KEY = b"generated_at"
PROVISIONAL_KEY = b"panel_provisional_gws"


def write_xp(scored: pd.DataFrame, out: Path, generated_at: datetime | None = None,
             provisional_gws: list[int] | None = None) -> None:
    """Write an xP parquet stamped with its UTC build time in the schema metadata.

    ``generated_at`` (default: now) is stored as an ISO-8601 string under
    ``GENERATED_AT_KEY`` so the track record can tell a pre-deadline forecast
    from a later rebuild without trusting the file's mtime (copies and syncs
    reset it). ``provisional_gws`` — the panel GWs whose stats were still
    provisional (``gameweeks.provisional_gameweeks``) — goes under
    ``PROVISIONAL_KEY`` as a JSON list, so readers can reject the file once
    FPL confirms them (``waiver.read_gw_xp``). Columns are unchanged.
    """
    stamp = (generated_at or datetime.now(timezone.utc)).astimezone(timezone.utc)
    table = pa.Table.from_pandas(scored, preserve_index=False)
    metadata = dict(table.schema.metadata or {})
    metadata[GENERATED_AT_KEY] = stamp.isoformat().encode("utf-8")
    metadata[PROVISIONAL_KEY] = json.dumps(sorted(provisional_gws or [])).encode("utf-8")
    pq.write_table(table.replace_schema_metadata(metadata), out)


def read_provisional_stamp(path: Path) -> list[int]:
    """The provisional GWs an xP file was trained on; [] when unstamped or unreadable."""
    try:
        raw = (pq.read_schema(path).metadata or {}).get(PROVISIONAL_KEY)
        gws = json.loads(raw.decode("utf-8")) if raw else []
    except (OSError, ValueError):
        return []
    return [int(gw) for gw in gws] if isinstance(gws, list) else []


def panel_provisional_gws(panel: pd.DataFrame, season: str, bootstrap: dict,
                          gw_root: Path) -> list[int]:
    """Provisional GWs (``gameweeks.provisional_gameweeks``) the season's panel holds."""
    held = set(panel.loc[panel["season"] == season, "gw"].astype(int))
    return [gw for gw in gameweeks.provisional_gameweeks(bootstrap, gw_root) if gw in held]


if __name__ == "__main__":
    raise SystemExit(main())
