"""Decision eval — archive each GW's waiver_plan / my_week and grade them in hindsight.

The weekly artifacts are overwritten on every ``make derive``, so what was
recommended before a deadline is lost unless it is kept. This module does
both halves:

* **Archive.** ``waiver_plan.json`` and ``my_week.json`` carry the gameweek
  they plan for (``gw``). Each run copies them, byte for byte, to
  ``data/derived/<season>/ml/archive/gw<N>/`` until that artifact's freeze
  time, after which the archive for N is never touched again:

  - ``waiver_plan.json`` freezes at GW N's ``waivers_time``, when claims are
    processed. A plan rebuilt after that sees the post-waiver roster (won
    claims are already owned) and would grade free-agency leftovers instead
    of the recommendations that were acted on.
  - ``my_week.json`` freezes at GW N's ``deadline_time``, the lineup lock.

  The archived copy is therefore the last version served before the decision
  it informed. An artifact without ``gw`` (built before the field existed), or
  whose GW has no freeze time in the bootstrap, is not archived.
* **Grade.** For every archived gameweek whose outcome is in the season panel:

  - waiver_plan: each recommendation's realised gain, ``pts(add) - pts(drop)``
    in GW N (``actual_next1_gain``) and over N..N+2 when all three are
    finished (``actual_next3_gain``), next to the gain the plan predicted. A
    recommendation is a *hit* when the realised gain is positive. Raw player
    points: no lineup, bench or auto-sub simulation (as in ``replay``), and
    a contested claim is graded as if it had been won.
  - my_week: the recommended XI's realised points against the best legal XI
    the same 15 could have fielded in hindsight (``lineup.FORMATIONS``), and
    the share of start/bench calls that held up: every (starter, bench
    player) pair at the same position where the starter scored at least as
    much. Raw points again: a starter who did not play counts 0 even if an
    auto-sub would have covered him.

This is the automated half of the predictions-ledger grading: every
recommendation the tools served is scored, not just the ones someone noted.
Outputs ``ml/decision_eval.json`` (rendered into ``track_record.md`` by
``trackrecord``). No network.

Run: ``python -m backend.ml.decision_eval --season 2026-27``
"""

from __future__ import annotations

import argparse
import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pandas as pd

from backend.ml import calibration, jsonutil, lineup, paths
from backend.ml import matchmodel as mm

logger = logging.getLogger(__name__)

# Artifact -> the bootstrap event field at which its archive freezes.
ARTIFACTS = {"waiver_plan.json": "waivers_time", "my_week.json": "deadline_time"}
ARCHIVE_DIR = "archive"
HORIZON_GWS = 3
POSITIONS = ("GKP", "DEF", "MID", "FWD")


def archive_dir(ml_dir: Path, gw: int) -> Path:
    """``<ml>/archive/gw<N>`` — where GW N's pre-deadline artifacts are kept."""
    return ml_dir / ARCHIVE_DIR / f"gw{gw}"


def freeze_times(bootstrap: dict, field: str) -> dict[int, datetime]:
    """Gameweek -> the event's ``field`` time (UTC); unparseable ones left out."""
    events = bootstrap.get("events") or []
    if isinstance(events, dict):
        events = events.get("data") or []
    times = {int(e["id"]): mm._parse_deadline(e.get(field)) for e in events if "id" in e}
    return {gw: when for gw, when in times.items() if when is not None}


def archive_artifacts(ml_dir: Path, bootstrap: dict,
                      now: datetime | None = None) -> list[Path]:
    """Copy each artifact to its gameweek's archive until its freeze time.

    Returns the archive paths written. Skips (with a log line) an artifact
    that is missing, has no ``gw``, names a gameweek with no known freeze
    time, or whose freeze time has passed (see the module docstring).
    """
    now = now or datetime.now(timezone.utc)
    written = []
    for name, field in ARTIFACTS.items():
        deadlines = freeze_times(bootstrap, field)
        source = ml_dir / name
        if not source.exists():
            logger.info("%s not found; nothing to archive", name)
            continue
        text = source.read_text(encoding="utf-8")
        gw = json.loads(text).get("gw")
        if gw is None:
            logger.warning("%s has no gw field (built before it existed); not archived", name)
            continue
        deadline = deadlines.get(int(gw))
        if deadline is None:
            logger.warning("%s plans GW%s, which has no %s in the bootstrap; not archived",
                           name, gw, field)
            continue
        if now >= deadline:
            logger.info("%s: GW%s %s %s has passed; archive frozen", name, gw, field,
                        deadline.isoformat())
            continue
        target = archive_dir(ml_dir, int(gw)) / name
        jsonutil.write_atomic(target, text)
        written.append(target)
        logger.info("archived %s -> %s", name, target)
    return written


def archived_gameweeks(ml_dir: Path) -> list[int]:
    """Gameweeks with an archive directory, ascending."""
    root = ml_dir / ARCHIVE_DIR
    if not root.is_dir():
        return []
    return sorted(int(d.name[2:]) for d in root.iterdir()
                  if d.is_dir() and d.name.startswith("gw") and d.name[2:].isdigit())


def _read_archived(ml_dir: Path, gw: int, name: str) -> dict | None:
    """An archived artifact, or None when missing or unreadable (logged)."""
    path = archive_dir(ml_dir, gw) / name
    if not path.exists():
        return None
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        logger.warning("%s unreadable (%s); GW%d %s not graded", path, error, gw, name)
        return None
    if not isinstance(doc, dict):
        logger.warning("%s is not a JSON object; GW%d %s not graded", path, gw, name)
        return None
    return doc


class Points:
    """Realised GW points by season element id; 0 for a finished GW with no row."""

    def __init__(self, outcomes: pd.DataFrame, id_to_code: dict[int, int]):
        self.finished = {int(gw) for gw in outcomes["gw"].unique()}
        self._points = {(int(r.code), int(r.gw)): float(r.points)
                        for r in outcomes.itertuples(index=False)}
        self._code = id_to_code

    def get(self, element: int, gw: int) -> float | None:
        """Points in ``gw``, or None when ``gw`` is unfinished or the id unknown."""
        code = self._code.get(int(element))
        if gw not in self.finished or code is None:
            return None
        return self._points.get((code, gw), 0.0)

    def window(self, element: int, gws: list[int]) -> float | None:
        """Summed points over ``gws``; None unless every one is finished."""
        values = [self.get(element, gw) for gw in gws]
        return None if any(v is None for v in values) else sum(values)


def _gain(points: Points, add: int, drop: int, gws: list[int]) -> float | None:
    added, dropped = points.window(add, gws), points.window(drop, gws)
    return None if added is None or dropped is None else round(added - dropped, 1)


def grade_waiver_plan(plan: dict, gw: int, points: Points) -> list[dict[str, Any]]:
    """One row per recommendation of GW ``gw``'s plan with predicted and realised gains.

    The multi-GW realised gain covers the events the plan's prediction summed
    (``horizon_events``, fewer than three near the season's end), so a
    shortened forecast is graded on its own window; without that field it
    is GW N..N+2.
    """
    horizon = [int(e) for e in plan.get("horizon_events") or []] \
        or list(range(gw, gw + HORIZON_GWS))
    rows = []
    for rank, rec in enumerate(plan.get("recommendations") or [], start=1):
        add, drop = rec.get("add_element"), rec.get("drop_element")
        if add is None or drop is None:
            continue
        rows.append({
            "gw": gw, "rank": rank, "position": rec.get("position"), "label": rec.get("label"),
            "add": rec.get("add"), "drop": rec.get("drop"),
            "pred_next1_gain": rec.get("next1_gain"),
            "actual_next1_gain": _gain(points, add, drop, [gw]),
            "pred_next3_gain": rec.get("next3_gain"),
            "actual_next3_gain": _gain(points, add, drop, horizon),
        })
    return rows


def _best_total(squad: pd.DataFrame) -> float | None:
    """Most points any legal XI of ``squad`` scored, or None when none is legal."""
    ranked = {pos: squad[squad["position"] == pos]["points"].sort_values(ascending=False)
              for pos in POSITIONS}
    best = None
    for d, m, f in lineup.FORMATIONS:
        counts = {"GKP": 1, "DEF": d, "MID": m, "FWD": f}
        if any(len(ranked[pos]) < n for pos, n in counts.items()):
            continue
        total = sum(float(ranked[pos].head(n).sum()) for pos, n in counts.items())
        best = total if best is None else max(best, total)
    return best


def grade_my_week(week: dict, gw: int, points: Points) -> dict[str, Any] | None:
    """GW ``gw``'s recommended XI against the hindsight-best XI of the same squad.

    None when the gameweek is unfinished or the archive predates per-row
    ``element`` ids.
    """
    if gw not in points.finished:
        return None
    rows = []
    for role in ("xi", "bench"):
        for player in week.get(role) or []:
            if player.get("element") is None:
                logger.warning("GW%d my_week has rows without element ids; not graded", gw)
                return None
            scored = points.get(player["element"], gw)
            if scored is None:
                logger.warning("GW%d my_week: element %s is not in the bootstrap; scored 0",
                               gw, player["element"])
            rows.append({"role": role, "position": player["position"],
                         "points": scored or 0.0})
    squad = pd.DataFrame(rows)
    xi = squad[squad["role"] == "xi"]
    bench = squad[squad["role"] == "bench"]
    pairs = held = 0
    for pos in POSITIONS:
        for starter in xi[xi["position"] == pos]["points"]:
            for sub in bench[bench["position"] == pos]["points"]:
                pairs += 1
                held += starter >= sub
    xi_points = float(xi["points"].sum())
    best = _best_total(squad)
    return {"gw": gw, "xi_points": xi_points, "best_xi_points": best,
            "gap": None if best is None else round(best - xi_points, 1),
            "calls": pairs, "calls_held": int(held),
            "call_rate": round(held / pairs, 3) if pairs else None}


def _rate(values: pd.Series) -> float | None:
    return None if values.empty else round(float((values > 0).mean()), 3)


def _avg(values: pd.Series) -> float | None:
    return None if values.empty else round(float(values.mean()), 2)


def summarise(waiver_rows: list[dict], week_rows: list[dict]) -> dict[str, Any]:
    """Headline numbers: waiver hit rates/mean gains (all recs and rank 1), XI gap."""
    recs = pd.DataFrame(waiver_rows, columns=["gw", "rank", "actual_next1_gain",
                                              "actual_next3_gain"])
    out: dict[str, Any] = {"waiver_gws": sorted({int(g) for g in recs["gw"]})}
    for horizon in ("next1", "next3"):
        gains = recs[f"actual_{horizon}_gain"].dropna().astype(float)
        top = recs[recs["rank"] == 1][f"actual_{horizon}_gain"].dropna().astype(float)
        out[f"{horizon}_n"] = int(len(gains))
        out[f"{horizon}_hit_rate"] = _rate(gains)
        out[f"{horizon}_mean_gain"] = _avg(gains)
        out[f"{horizon}_top_n"] = int(len(top))
        out[f"{horizon}_top_mean_gain"] = _avg(top)
    weeks = pd.DataFrame(week_rows, columns=["gw", "gap", "calls", "calls_held"])
    out["my_week_gws"] = sorted(int(g) for g in weeks["gw"])
    out["mean_xi_gap"] = _avg(weeks["gap"].dropna().astype(float))
    calls = int(weeks["calls"].sum())
    out["call_rate"] = round(int(weeks["calls_held"].sum()) / calls, 3) if calls else None
    return out


def grade(ml_dir: Path, points: Points) -> dict[str, Any]:
    """Grade every archived gameweek; returns the ``decision_eval.json`` document."""
    waiver_rows: list[dict] = []
    week_rows: list[dict] = []
    for gw in archived_gameweeks(ml_dir):
        plan = _read_archived(ml_dir, gw, "waiver_plan.json")
        if plan is not None and gw in points.finished:
            waiver_rows += grade_waiver_plan(plan, gw, points)
        week = _read_archived(ml_dir, gw, "my_week.json")
        graded = grade_my_week(week, gw, points) if week is not None else None
        if graded is not None:
            week_rows.append(graded)
    return {"archived_gws": archived_gameweeks(ml_dir),
            "summary": summarise(waiver_rows, week_rows),
            "waiver": waiver_rows, "my_week": week_rows}


def _fmt(value: Any) -> str:
    if value is None:
        return "—"
    return f"{value:.2f}" if isinstance(value, float) else str(value)


def render_markdown(result: dict[str, Any]) -> list[str]:
    """The decision-eval section of ``track_record.md`` (lines)."""
    s = result.get("summary") or {}
    archived = result.get("archived_gws") or []
    lines = [
        "## Decision eval (archived recommendations, graded in hindsight)",
        "",
        f"Archived gameweeks: {', '.join(f'GW{g}' for g in archived) or 'none yet'}. "
        "Raw player points (no auto-subs); a waiver rec is a hit when the add outscored "
        "the drop. Generated by `python -m backend.ml.decision_eval`.",
        "",
        "| waiver horizon | recs graded | hit rate | mean gain | rank-1 graded | rank-1 mean gain |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for horizon, label in (("next1", "GW N"), ("next3", "GW N..N+2")):
        lines.append(f"| {label} | {s.get(f'{horizon}_n', 0)} | {_fmt(s.get(f'{horizon}_hit_rate'))} "
                     f"| {_fmt(s.get(f'{horizon}_mean_gain'))} | {s.get(f'{horizon}_top_n', 0)} "
                     f"| {_fmt(s.get(f'{horizon}_top_mean_gain'))} |")
    lines += ["", "| GW | my_week XI pts | best XI pts | gap | start/bench calls held |",
              "|---:|---:|---:|---:|---:|"]
    for row in result.get("my_week") or []:
        lines.append(f"| {row['gw']} | {_fmt(row['xi_points'])} | {_fmt(row['best_xi_points'])} "
                     f"| {_fmt(row['gap'])} | {row['calls_held']}/{row['calls']} |")
    lines.append(f"| all | | | {_fmt(s.get('mean_xi_gap'))} (mean) | {_fmt(s.get('call_rate'))} |")
    return lines


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    parser = argparse.ArgumentParser(
        description="Archive this GW's waiver_plan/my_week and grade every archived GW")
    parser.add_argument("--season", required=True, help="e.g. 2026-27")
    parser.add_argument("--data-root", type=Path, default=None,
                        help="the data/ directory (default: <repo>/data)")
    args = parser.parse_args(argv)
    raw = paths.raw_root(args.season, args.data_root)
    ml_dir = paths.derived_root(args.season, args.data_root) / "ml"
    bootstrap_path = raw / "bootstrap" / "bootstrap-static.json"
    panel_path = ml_dir / "player_gameweeks.parquet"
    if not bootstrap_path.exists():
        print(f"decision_eval: missing {bootstrap_path}")
        return 1
    bootstrap = json.loads(bootstrap_path.read_text(encoding="utf-8"))
    # Archive first: a failed panel build must not lose this GW's pre-deadline
    # artifacts (waiver/my_week still build through their heuristic fallback).
    archive_artifacts(ml_dir, bootstrap)
    if not panel_path.exists():
        print(f"decision_eval: missing {panel_path}; archived, not graded")
        return 1
    id_to_code = {int(e["id"]): int(e["code"]) for e in bootstrap.get("elements") or []}
    outcomes = calibration.season_outcomes(pd.read_parquet(panel_path), args.season)
    result = grade(ml_dir, Points(outcomes, id_to_code))
    out = ml_dir / "decision_eval.json"
    jsonutil.write_atomic(out, jsonutil.dumps_strict(result, indent=1) + "\n")
    print("\n".join(render_markdown(result)))
    logger.info("wrote %s", out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
