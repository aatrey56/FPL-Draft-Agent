"""Calibration of the served match-model forecasts — metrics M1-M3.

``trackrecord`` asks "does the model rank players well?". This module asks
"are its probabilities and point estimates right for the cohorts the weekly
decisions hinge on?". It scores every served ``xp_gw{N}.parquet`` against the
season panel's realised minutes and points:

* **M1 — returner calibration.** Predicted start chance and xP against the
  actual start rate and points, per cohort. ``returner``: averaged at least
  ``RETURNER_PRIOR_MINUTES`` over GWs N-8..N-4 and played 0 minutes in at least
  one of GWs N-3..N-1 (back from injury, a ban or a rest). ``nailed``: 60+
  minutes in each of N-3..N-1. ``other``: everyone else. Reported for all
  outfielders and for the ``in_squad`` subset — players named in the matchday
  squad (``gw/<N>/squads.json`` XI + bench), which removes the "still injured"
  noise and isolates model error. Minutes are per fixture (a double GW is
  halved) and blank GWs are left out of both windows. "Started" is FPL's
  ``starts`` stat. The 2026-12 audit found fit returners start ~0.68 of the
  time against ~0.44 predicted.
* **M2 — points-per-start shrinkage.** Among player-GWs that started (60+
  minutes) with at least ``MIN_PRIOR_STARTS`` earlier 60+ minute games this
  season, from GW8 on: the model's ``xp_started`` against the player's own mean points per
  start, by Spearman and MAE, plus the blend weight on history that minimises
  MAE. A best weight near 0 means the model's shrinkage is right; near 1, the
  model under-uses a player's own history. Here a "start" is 60+ minutes, not
  FPL's ``starts`` stat. The MAE curve is flat near 0 (GW8-14: 2.4204 at 0.0
  against 2.4199 at 0.1), so read 0.0 and 0.1 alike as "shrinkage is fine".
* **M3 — ceiling calibration.** ``xp_ceiling`` is ``xp`` plus one trailing
  standard deviation scaled by ``p_start`` (``matchmodel._band``), not a
  calibrated quantile. Reported: the share of player-GWs that beat their
  ceiling (one sigma of a normal is ~16%) and, per xP quintile, the mean
  ceiling against the realised 90th-percentile points.

Which forecasts count: a file is used when its ``gw`` column is exactly N and
its ``panel_max_gw`` is below N — trained only on gameweeks finished before N,
so it carries no outcome of N. That is a leakage rule, not the track record's
"written before the deadline" rule: a file the autopilot wrote a few minutes
after the deadline is still an outcome-free forecast. ``trackrecord`` is
stricter (written before the deadline, else replayed), so the two reports can
differ on such a week (GW7 and GW10 of 2026-27). Files without
``panel_max_gw`` (built before it was stamped) are skipped with a warning.
Goalkeepers are excluded from all three metrics (one starter per club; start
chance is not the interesting error there).

Outputs ``data/derived/<season>/ml/calibration.json`` (consumed by
``trackrecord.render_markdown``) and prints the tables. No network.

Run: ``python -m backend.ml.calibration --season 2026-27``
"""

from __future__ import annotations

import argparse
import json
import logging
import re
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pyarrow.parquet as pq

from backend.ml import jsonutil, paths

logger = logging.getLogger(__name__)

GKP = 1
# M1 cohort windows, in gameweeks before the forecast GW N: the "established"
# window is N-8..N-4, the "recent" window N-3..N-1.
PRIOR_WINDOW = (8, 4)
RECENT_WINDOW = 3
# Minimum "established" gameweeks on record (early season has fewer).
MIN_PRIOR_GWS = 3
RETURNER_PRIOR_MINUTES = 60
NAILED_MINUTES = 60
COHORTS = ("returner", "nailed", "other")
# M2: a "start" is 60+ minutes; history needs this many earlier starts.
START_MINUTES = 60
MIN_PRIOR_STARTS = 4
# M2 scores only GW8 onward: before that a player has at most six earlier
# gameweeks, so "his own history" is the opening fixtures, not a track record.
SHRINKAGE_FIRST_GW = 8
BLEND_WEIGHTS = tuple(round(w, 1) for w in np.linspace(0.0, 1.0, 11))
# M3: quantile of realised points the ceiling is compared with, and bins.
CEILING_QUANTILE = 0.9
XP_BINS = 5

_XP_FILE = re.compile(r"^xp_gw(\d+)\.parquet$")
FORECAST_COLUMNS = ["gw", "code", "xp", "p_start", "xp_started", "xp_ceiling", "element_type"]


class CalibrationError(RuntimeError):
    """Calibration could not run; the message says which input is missing."""


def load_forecasts(ml_dir: Path) -> pd.DataFrame:
    """Every outcome-free ``xp_gw{N}.parquet`` in ``ml_dir``, one row per (gw, code).

    See the module docstring for which files count. Columns:
    ``FORECAST_COLUMNS``.
    """
    frames = []
    for path in sorted(ml_dir.glob("xp_gw*.parquet")):
        match = _XP_FILE.match(path.name)
        if not match:
            continue
        gw = int(match.group(1))
        names = set(pq.read_schema(path).names)
        missing = {"panel_max_gw", *FORECAST_COLUMNS} - names
        if missing:
            logger.warning("%s lacks %s; skipped", path.name, sorted(missing))
            continue
        frame = pd.read_parquet(path, columns=[*FORECAST_COLUMNS, "panel_max_gw"])
        if set(frame["gw"].dropna().astype(int)) != {gw}:
            logger.warning("%s does not forecast GW%d only; skipped", path.name, gw)
            continue
        if (frame["panel_max_gw"].dropna() >= gw).any():
            logger.warning("%s was trained on GW%d itself; skipped", path.name, gw)
            continue
        frames.append(frame[FORECAST_COLUMNS])
    if not frames:
        return pd.DataFrame(columns=FORECAST_COLUMNS)
    out = pd.concat(frames, ignore_index=True)
    out["gw"] = out["gw"].astype(int)
    return out.sort_values(["gw", "code"]).reset_index(drop=True)


def load_matchday_squads(gw_root: Path, id_to_code: dict[int, int]) -> dict[int, set[int]]:
    """``{gw: codes named in any matchday XI or bench}`` from ``gw/<N>/squads.json``.

    A gameweek without the file, or whose sheets name nobody, is absent (its
    ``in_squad`` is unknown, not False).
    """
    squads: dict[int, set[int]] = {}
    if not gw_root.is_dir():
        return squads
    for gw_dir in gw_root.iterdir():
        path = gw_dir / "squads.json"
        if not (gw_dir.name.isdigit() and path.exists()):
            continue
        named: set[int] = set()
        for fixture in json.loads(path.read_text(encoding="utf-8")).get("fixtures") or []:
            for sheet in (fixture.get("sheets") or {}).values():
                for element in [*(sheet.get("xi") or []), *(sheet.get("bench") or [])]:
                    code = id_to_code.get(int(element))
                    if code is not None:
                        named.add(code)
        if named:
            squads[int(gw_dir.name)] = named
    return squads


def season_outcomes(panel: pd.DataFrame, season: str) -> pd.DataFrame:
    """The season's panel rows as (code, gw, minutes, num_fixtures, started, points).

    The panel has one row per (code, season, gw) (``gameweeks.build_dataframe``
    enforces it), with a double gameweek's stats summed. A player-GW missing
    from the panel is treated by callers as 0 minutes and 0 points (not
    registered). ``num_fixtures`` defaults to 1 for a panel without the column.

    Known limitation: the panel's ``started`` is FPL ``starts == 1``, so a
    player who started both games of a double gameweek reads as not started
    (an upstream ``gameweeks`` issue that also affects training labels).
    """
    rows = panel[panel["season"] == season]
    fixtures = rows["num_fixtures"] if "num_fixtures" in rows else pd.Series(1, index=rows.index)
    return pd.DataFrame({
        "code": rows["code"].astype(int),
        "gw": rows["gw"].astype(int),
        "minutes": pd.to_numeric(rows["minutes"], errors="coerce").astype(float).fillna(0.0),
        "num_fixtures": pd.to_numeric(fixtures, errors="coerce").astype(float).fillna(1.0),
        "started": rows["started"].astype("boolean").fillna(False).astype(bool),
        "points": pd.to_numeric(rows["total_points"], errors="coerce").astype(float).fillna(0.0),
    }).reset_index(drop=True)


def _minutes_matrix(outcomes: pd.DataFrame, last_gw: int) -> pd.DataFrame:
    """code x gw (1..last_gw) minutes *per fixture*.

    A double gameweek's minutes are halved so 180 minutes does not inflate the
    established average; a blank gameweek (``num_fixtures`` 0) is NaN, because
    a 0 there is the schedule, not the player; no panel row is 0.
    """
    per_fixture = outcomes["minutes"] / outcomes["num_fixtures"].where(outcomes["num_fixtures"] > 0)
    matrix = (outcomes.assign(per_fixture=per_fixture)
              .set_index(["code", "gw"])["per_fixture"].unstack("gw"))
    present = outcomes.assign(one=1.0).set_index(["code", "gw"])["one"].unstack("gw")
    matrix = matrix.where(present.notna(), 0.0)            # no row = 0, blank stays NaN
    return matrix.reindex(columns=range(1, last_gw + 1), fill_value=0.0)


def _cohort(prior: np.ndarray, recent: np.ndarray) -> str | None:
    """M1 cohort from established and recent per-fixture minutes (NaN = blank GW).

    None when blanks leave fewer than ``MIN_PRIOR_GWS`` established gameweeks
    or no recent one: the player cannot be classified.
    """
    prior, recent = prior[~np.isnan(prior)], recent[~np.isnan(recent)]
    if len(prior) < MIN_PRIOR_GWS or len(recent) == 0:
        return None
    if prior.mean() >= RETURNER_PRIOR_MINUTES and recent.min() == 0:
        return "returner"
    if recent.min() >= NAILED_MINUTES:
        return "nailed"
    return "other"


def _join_outcomes(forecasts: pd.DataFrame, outcomes: pd.DataFrame) -> pd.DataFrame:
    """Outfield forecasts with the realised GW outcome (0s when unplayed)."""
    outfield = forecasts[forecasts["element_type"] != GKP]
    joined = outfield.merge(outcomes, on=["code", "gw"], how="left")
    joined["minutes"] = joined["minutes"].fillna(0.0)
    joined["started"] = joined["started"].astype("boolean").fillna(False).astype(bool)
    joined["points"] = joined["points"].fillna(0.0)
    return joined


def returner_rows(forecasts: pd.DataFrame, outcomes: pd.DataFrame,
                  squads: dict[int, set[int]]) -> pd.DataFrame:
    """One row per scored outfield player-GW with its M1 cohort.

    Only gameweeks whose outcome is in ``outcomes`` (finished) and that have
    at least ``MIN_PRIOR_GWS`` established gameweeks before them are scored;
    a player whose windows are mostly blank gameweeks is skipped (``_cohort``).
    ``in_squad`` is NA when the gameweek has no squads file.
    """
    finished = set(outcomes["gw"].unique())
    last = max(finished, default=0)
    joined = _join_outcomes(forecasts[forecasts["gw"].isin(finished)], outcomes)
    if joined.empty:
        return pd.DataFrame(columns=["gw", "code", "cohort", "p_start", "xp",
                                     "started", "points", "in_squad"])
    minutes = _minutes_matrix(outcomes, last)
    first_back, last_back = PRIOR_WINDOW
    rows = []
    for row in joined.itertuples(index=False):
        prior_gws = list(range(max(1, row.gw - first_back), row.gw - last_back + 1))
        if len(prior_gws) < MIN_PRIOR_GWS:
            continue
        recent_gws = list(range(row.gw - RECENT_WINDOW, row.gw))
        history = minutes.loc[row.code] if row.code in minutes.index else None
        prior = np.array([history[g] if history is not None else 0.0 for g in prior_gws])
        recent = np.array([history[g] if history is not None else 0.0 for g in recent_gws])
        cohort = _cohort(prior, recent)
        if cohort is None:
            continue
        squad = squads.get(row.gw)
        rows.append({
            "gw": row.gw, "code": row.code, "cohort": cohort,
            "p_start": float(row.p_start), "xp": float(row.xp),
            "started": bool(row.started), "points": float(row.points),
            "in_squad": pd.NA if squad is None else row.code in squad,
        })
    return pd.DataFrame(rows)


def returner_calibration(rows: pd.DataFrame) -> list[dict[str, Any]]:
    """M1 table: per scope (``all``, ``in_squad``) and cohort, predicted vs actual."""
    out = []
    scopes = {"all": rows,
              "in_squad": rows[rows["in_squad"].astype("boolean").fillna(False)] if len(rows) else rows}
    for scope, frame in scopes.items():
        for cohort in COHORTS:
            group = frame[frame["cohort"] == cohort] if len(frame) else frame
            out.append({
                "scope": scope, "cohort": cohort, "n": int(len(group)),
                "pred_start": _mean(group, "p_start"), "actual_start": _mean(group, "started"),
                "pred_xp": _mean(group, "xp"), "actual_points": _mean(group, "points"),
            })
    return out


def _mean(frame: pd.DataFrame, column: str) -> float | None:
    """Mean of a column rounded to 3 dp, or None for an empty frame."""
    if frame.empty:
        return None
    return round(float(frame[column].astype(float).mean()), 3)


def shrinkage_rows(forecasts: pd.DataFrame, outcomes: pd.DataFrame) -> pd.DataFrame:
    """M2 rows: player-GWs from ``SHRINKAGE_FIRST_GW`` on with 60+ minutes and
    ``MIN_PRIOR_STARTS`` earlier starts.

    ``model`` = the forecast's ``xp_started``; ``history`` = the player's mean
    points over his earlier 60+ minute gameweeks this season.
    """
    starts = outcomes[outcomes["minutes"] >= START_MINUTES]
    joined = _join_outcomes(forecasts[forecasts["gw"].isin(set(outcomes["gw"]))], outcomes)
    joined = joined[(joined["minutes"] >= START_MINUTES) & (joined["gw"] >= SHRINKAGE_FIRST_GW)]
    by_code = {code: group.sort_values("gw") for code, group in starts.groupby("code")}
    rows = []
    for row in joined.itertuples(index=False):
        history = by_code.get(row.code)
        if history is None:
            continue
        earlier = history[history["gw"] < row.gw]["points"]
        if len(earlier) < MIN_PRIOR_STARTS:
            continue
        rows.append({"gw": row.gw, "code": row.code, "model": float(row.xp_started),
                     "history": float(earlier.mean()), "n_prior": int(len(earlier)),
                     "actual": float(row.points)})
    return pd.DataFrame(rows, columns=["gw", "code", "model", "history", "n_prior", "actual"])


def _spearman(a: pd.Series, b: pd.Series) -> float | None:
    """Spearman rank correlation, or None when undefined (constant or < 2 rows)."""
    if a.nunique() < 2 or b.nunique() < 2:
        return None
    value = a.rank().corr(b.rank())
    return None if pd.isna(value) else round(float(value), 3)


def shrinkage_summary(rows: pd.DataFrame) -> dict[str, Any]:
    """M2 summary: both predictors' Spearman/MAE and the MAE-optimal blend weight.

    Ties on MAE keep the smaller weight (prefer the model).
    """
    if rows.empty:
        return {"n": 0, "gws": [], "model_spearman": None, "model_mae": None,
                "history_spearman": None, "history_mae": None,
                "best_weight": None, "best_mae": None, "actual_mean": None}
    maes = [(w, float(((1 - w) * rows["model"] + w * rows["history"] - rows["actual"]).abs().mean()))
            for w in BLEND_WEIGHTS]
    best_weight, best_mae = min(maes, key=lambda pair: (round(pair[1], 9), pair[0]))
    return {
        "n": int(len(rows)), "gws": sorted(int(g) for g in rows["gw"].unique()),
        "model_spearman": _spearman(rows["model"], rows["actual"]),
        "model_mae": round(float((rows["model"] - rows["actual"]).abs().mean()), 3),
        "history_spearman": _spearman(rows["history"], rows["actual"]),
        "history_mae": round(float((rows["history"] - rows["actual"]).abs().mean()), 3),
        "best_weight": float(best_weight), "best_mae": round(best_mae, 3),
        "actual_mean": round(float(rows["actual"].mean()), 3),
    }


def ceiling_calibration(forecasts: pd.DataFrame, outcomes: pd.DataFrame) -> dict[str, Any]:
    """M3: share of outfield player-GWs beating ``xp_ceiling``, and per-xP-bin p90.

    Bins are xP quintiles over every scored row (``pd.qcut`` on rank, so ties
    never collapse a bin). An empty input gives ``n`` 0 and no bins.
    """
    joined = _join_outcomes(forecasts[forecasts["gw"].isin(set(outcomes["gw"]))], outcomes)
    joined = joined[joined["xp_ceiling"].notna()]
    if joined.empty:
        return {"n": 0, "exceed_rate": None, "bins": []}
    exceed = joined["points"] > joined["xp_ceiling"]
    bins_n = min(XP_BINS, len(joined))
    joined = joined.assign(bin=pd.qcut(joined["xp"].rank(method="first"), bins_n,
                                       labels=False))
    bins = []
    for label, group in joined.groupby("bin", sort=True):
        bins.append({
            "bin": int(label) + 1, "n": int(len(group)),
            "xp_mean": round(float(group["xp"].mean()), 3),
            "ceiling_mean": round(float(group["xp_ceiling"].mean()), 3),
            "actual_p90": round(float(group["points"].quantile(CEILING_QUANTILE)), 3),
            "exceed_rate": round(float((group["points"] > group["xp_ceiling"]).mean()), 3),
        })
    return {"n": int(len(joined)), "exceed_rate": round(float(exceed.mean()), 3), "bins": bins}


def calibrate(forecasts: pd.DataFrame, panel: pd.DataFrame, season: str,
              squads: dict[int, set[int]]) -> dict[str, Any]:
    """All three metrics for ``season`` as one JSON-ready dict."""
    outcomes = season_outcomes(panel, season)
    m1_rows = returner_rows(forecasts, outcomes, squads)
    scored = sorted(int(g) for g in m1_rows["gw"].unique()) if len(m1_rows) else []
    return {
        "season": season,
        "gws": scored,
        "squad_gws": sorted(g for g in squads if g in set(scored)),
        "m1_returners": returner_calibration(m1_rows),
        "m2_shrinkage": shrinkage_summary(shrinkage_rows(forecasts, outcomes)),
        "m3_ceiling": ceiling_calibration(forecasts, outcomes),
    }


def _fmt(value: Any) -> str:
    """Two decimals, the integer as is, or an em dash for a missing value."""
    if value is None:
        return "—"
    if isinstance(value, float):
        return f"{value:.2f}"
    return str(value)


def render_markdown(result: dict[str, Any]) -> list[str]:
    """The calibration section of ``track_record.md`` (lines, no trailing newline)."""
    gws = result.get("gws") or []
    span = f"GW{gws[0]}-{gws[-1]}" if gws else "no gameweeks yet"
    lines = [
        "## Calibration (M1-M3)",
        "",
        f"Served forecasts scored on {span}, outfielders only. Generated by "
        "`python -m backend.ml.calibration`.",
        "",
        "**M1 — start-chance calibration by cohort.** `returner` = 60+ avg minutes in "
        "GW N-8..N-4 and a 0 in N-3..N-1; `in_squad` = named in the matchday XI/bench.",
        "",
        "| scope | cohort | n | pred start | actual start | pred xP | actual pts |",
        "|---|---|---:|---:|---:|---:|---:|",
    ]
    for row in result.get("m1_returners") or []:
        lines.append(f"| {row['scope']} | {row['cohort']} | {row['n']} | {_fmt(row['pred_start'])} "
                     f"| {_fmt(row['actual_start'])} | {_fmt(row['pred_xp'])} "
                     f"| {_fmt(row['actual_points'])} |")
    m2 = result.get("m2_shrinkage") or {}
    lines += [
        "",
        "**M2 — points per start.** Model `xp_started` vs the player's own mean points per "
        "60+ minute start (GW8 on, needs 4+ earlier starts).",
        "",
        "| n | model ρ | model MAE | history ρ | history MAE | best weight on history | best MAE |",
        "|---:|---:|---:|---:|---:|---:|---:|",
        f"| {m2.get('n', 0)} | {_fmt(m2.get('model_spearman'))} | {_fmt(m2.get('model_mae'))} "
        f"| {_fmt(m2.get('history_spearman'))} | {_fmt(m2.get('history_mae'))} "
        f"| {_fmt(m2.get('best_weight'))} | {_fmt(m2.get('best_mae'))} |",
    ]
    m3 = result.get("m3_ceiling") or {}
    lines += [
        "",
        f"**M3 — ceiling.** {_fmt(m3.get('exceed_rate'))} of {m3.get('n', 0)} player-GWs beat "
        "`xp_ceiling` (xP + 1σ, ~0.16 if calibrated). Per xP quintile:",
        "",
        "| bin | n | mean xP | mean ceiling | actual p90 | beat ceiling |",
        "|---:|---:|---:|---:|---:|---:|",
    ]
    for row in m3.get("bins") or []:
        lines.append(f"| {row['bin']} | {row['n']} | {_fmt(row['xp_mean'])} "
                     f"| {_fmt(row['ceiling_mean'])} | {_fmt(row['actual_p90'])} "
                     f"| {_fmt(row['exceed_rate'])} |")
    return lines


def load_inputs(season: str, data_root: Path | None) -> tuple[pd.DataFrame, pd.DataFrame,
                                                               dict[int, set[int]]]:
    """Forecasts, season panel and matchday squads for ``season`` from disk."""
    raw = paths.raw_root(season, data_root)
    ml_dir = paths.derived_root(season, data_root) / "ml"
    panel_path = ml_dir / "player_gameweeks.parquet"
    bootstrap_path = raw / "bootstrap" / "bootstrap-static.json"
    for required in (panel_path, bootstrap_path):
        if not required.exists():
            raise CalibrationError(f"missing {required}")
    bootstrap = json.loads(bootstrap_path.read_text(encoding="utf-8"))
    id_to_code = {int(e["id"]): int(e["code"]) for e in bootstrap.get("elements") or []}
    return (load_forecasts(ml_dir), pd.read_parquet(panel_path),
            load_matchday_squads(raw / "gw", id_to_code))


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    parser = argparse.ArgumentParser(description="Calibrate served xP forecasts (M1-M3)")
    parser.add_argument("--season", required=True, help="e.g. 2026-27")
    parser.add_argument("--data-root", type=Path, default=None,
                        help="the data/ directory (default: <repo>/data)")
    args = parser.parse_args(argv)
    try:
        forecasts, panel, squads = load_inputs(args.season, args.data_root)
    except CalibrationError as error:
        print(f"calibration: {error}")
        return 1
    result = calibrate(forecasts, panel, args.season, squads)
    out = paths.derived_root(args.season, args.data_root) / "ml" / "calibration.json"
    jsonutil.write_atomic(out, jsonutil.dumps_strict(result, indent=1) + "\n")
    print("\n".join(render_markdown(result)))
    logger.info("wrote %s", out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
