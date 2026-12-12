"""A/B harness for team pressing/style features on the served match-model path.

Experiment, not production code: it monkeypatches
``matchfeatures.add_fixture_context`` and the Stage-2 feature lists, then runs
``matchmodel.served_walk_forward`` for one variant and writes per-position
metrics plus per-GW Spearman/MAE (for paired comparison against ``base``).
Result and method: docs/MODEL_ROADMAP.md, "Team style features (Phase 3d)".

Two feature sources, both trailing and leakage-safe:

* ``understat`` — Understat team-match stats (ppda, ppda_allowed, deep,
  deep_allowed, xpts, npxG, npxGA) from
  ``$FOOTBALL_DATA_ROOT/managers/team_matches.parquet``: mean of the team's
  last WINDOW matches kicking off strictly before the GW's FPL deadline
  (bootstrap ``events``), within LOOKBACK days. Dates there are UTC.
* ``fpl`` — team-match aggregates from the panel itself (summed
  defensive_contribution, tackles, recoveries, CBI, xG; max xGC), per fixture,
  averaged over the team's last WINDOW played gameweeks before the GW.

Usage (from apps/backend):
    uv run python ../../docs/experiments/team_style_ab.py <variant> --season 2025-26 --out DIR
"""

from __future__ import annotations

import argparse
import json
import os
import time
from pathlib import Path

import numpy as np
import pandas as pd

from backend.ml import matcheval as me
from backend.ml import matchfeatures as mf
from backend.ml import matchmodel as mm
from backend.ml import paths

WINDOW = 10
LOOKBACK = pd.Timedelta(days=400)
# Understat team name -> FPL bootstrap team name (identity when absent).
ALIASES = {
    "Manchester City": "Man City", "Manchester United": "Man Utd",
    "Newcastle United": "Newcastle", "Nottingham Forest": "Nott'm Forest",
    "Tottenham": "Spurs", "Wolverhampton Wanderers": "Wolves",
    "Coventry": "Coventry City", "Hull": "Hull City", "Ipswich": "Ipswich Town",
}
UNDERSTAT = {"ppda": "ppda", "ppda_allowed": "ppda_allowed", "deep": "deep",
             "deep_allowed": "deep_allowed", "xpts": "xpts", "npxG": "npxg", "npxGA": "npxga"}
FPL = {"expected_goals": "xgf", "defensive_contribution": "dc", "tackles": "tkl",
       "recoveries": "rec", "clearances_blocks_interceptions": "cbi"}
FPL_STEMS = [*FPL.values(), "xga"]
U_STEMS = list(UNDERSTAT.values())

DEF_POS, ATT_POS = (1, 2), (3, 4)


def _per_pos(defence: list[str], attack: list[str]) -> dict[int, list[str]]:
    return {**{p: defence for p in DEF_POS}, **{p: attack for p in ATT_POS}}


# variant -> (position-specific additions, additions for every position)
VARIANTS = {
    "base": ({}, []),
    "press_only": (_per_pos(["opp_deep", "team_deep_allowed"], ["opp_deep_allowed", "opp_ppda"]), []),
    "style_pos": (_per_pos(["opp_deep", "opp_npxg", "team_deep_allowed"],
                           ["opp_deep_allowed", "opp_ppda", "opp_npxga"]), []),
    "xg_only": ({}, ["opp_npxg", "opp_npxga", "team_npxg", "team_npxga"]),
    "style_all": ({}, [f"opp_{s}" for s in U_STEMS]
                  + ["team_npxg", "team_npxga", "team_deep", "team_deep_allowed"]),
    "fpl_pos": (_per_pos(["opp_f_xgf", "team_f_xga"], ["opp_f_xga", "opp_f_dc"]), []),
    "fpl_all": ({}, [f"opp_f_{s}" for s in FPL_STEMS] + ["team_f_xgf", "team_f_xga"]),
}


def understat_style(season: str, bootstrap: dict, matches: pd.DataFrame) -> pd.DataFrame:
    """Per (season, gw, team_id): trailing Understat means before the GW deadline."""
    ids = {t["name"]: int(t["id"]) for t in bootstrap["teams"]}
    deadlines = {int(e["id"]): pd.Timestamp(e["deadline_time"]).tz_convert(None)
                 for e in bootstrap["events"]["data"]}
    rows = []
    for team, team_matches in matches.groupby("team"):
        fpl_name = ALIASES.get(team, team)
        if fpl_name not in ids:
            continue
        team_matches = team_matches.sort_values("date")
        for gw, deadline in deadlines.items():
            prior = team_matches[(team_matches["date"] < deadline)
                                 & (team_matches["date"] >= deadline - LOOKBACK)].tail(WINDOW)
            row = {"season": season, "gw": gw, "team_id": ids[fpl_name]}
            for src, stem in UNDERSTAT.items():
                row[stem] = prior[src].mean() if len(prior) else np.nan
            rows.append(row)
    out = pd.DataFrame(rows)
    out["team_id"] = out["team_id"].astype("Int64")
    return out


def fpl_style(panel: pd.DataFrame) -> pd.DataFrame:
    """Per (season, gw, team_id): per-fixture team totals over the team's last
    WINDOW played gameweeks strictly before gw (within the season)."""
    played = panel[panel["played"].astype("boolean").fillna(False)
                   & (pd.to_numeric(panel["num_fixtures"], errors="coerce") > 0)]
    agg = played.groupby(["season", "gw", "team_id"], as_index=False).agg(
        **{stem: (src, "sum") for src, stem in FPL.items()},
        xga=("expected_goals_conceded", "max"), fixtures=("num_fixtures", "max"))
    for stem in FPL_STEMS:
        agg[stem] = agg[stem].astype(float) / agg["fixtures"].astype(float)
    grid = panel[["season", "gw"]].drop_duplicates().merge(
        agg[["season", "team_id"]].drop_duplicates(), on="season")
    rows = grid.merge(agg, on=["season", "gw", "team_id"], how="left").sort_values(
        ["season", "team_id", "gw"])
    by_team = rows.groupby(["season", "team_id"], sort=False)
    for stem in FPL_STEMS:
        rows[f"f_{stem}"] = by_team[stem].transform(
            lambda s: s.shift(1).rolling(WINDOW, min_periods=1).mean())
    return rows[["season", "gw", "team_id", *[f"f_{s}" for s in FPL_STEMS]]]


def patch_features(style: pd.DataFrame) -> None:
    """Make ``add_fixture_context`` also attach own/opponent style columns."""
    original = mf.add_fixture_context

    def with_style(panel: pd.DataFrame) -> pd.DataFrame:
        out = original(panel)
        tables = [(style, U_STEMS), (fpl_style(panel), [f"f_{s}" for s in FPL_STEMS])]
        for table, stems in tables:
            out = out.merge(table.rename(columns={"team_id": "opponent_team",
                                                  **{s: f"opp_{s}" for s in stems}}),
                            on=["season", "gw", "opponent_team"], how="left")
            out = out.merge(table.rename(columns={s: f"team_{s}" for s in stems}),
                            on=["season", "gw", "team_id"], how="left")
        return out

    mf.add_fixture_context = with_style


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("variant", choices=sorted(VARIANTS))
    parser.add_argument("--season", default="2025-26", choices=["2025-26", "2026-27"])
    parser.add_argument("--data-root", type=Path, default=paths.default_data_root())
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()

    football = Path(os.environ.get("FOOTBALL_DATA_ROOT", Path.home() / "Coding/Football/data"))
    matches = pd.read_parquet(football / "managers/team_matches.parquet")
    raw = args.data_root / "raw"
    style = pd.concat([
        understat_style("2025-26", json.loads((raw / "bootstrap/bootstrap-static.json").read_text()), matches),
        understat_style("2026-27", json.loads((raw / "2026-27/bootstrap/bootstrap-static.json").read_text()),
                        matches),
    ], ignore_index=True)
    patch_features(style)
    position_extra, shared_extra = VARIANTS[args.variant]
    mm.FIXTURE_FEATURES = mm.FIXTURE_FEATURES + shared_extra
    mm.POSITION_FEATURES = {p: cols + position_extra.get(p, [])
                            for p, cols in mm.POSITION_FEATURES.items()}

    archive = pd.read_parquet(args.data_root / "derived/ml/player_gameweeks.parquet")
    if args.season == "2025-26":
        panel, gws = archive, list(range(6, 39))
    else:
        current = pd.read_parquet(args.data_root / "derived/2026-27/ml/player_gameweeks.parquet")
        panel = pd.concat([archive, current], ignore_index=True)
        gws = list(range(7, int(current["gw"].max()) + 1))

    started = time.time()
    scored = mm.served_walk_forward(panel, args.season, gws, alpha=dict(mm.SELECTED_ALPHAS))
    startable = me.eligible(scored, startable_only=True, min_gw=min(gws))
    report = mm.compare(startable, "startable")
    report = report[report["predictor"] == "model_xp"][["position", "spearman", "top_frac", "mae", "gws"]]
    report = report.merge(mm.start_calibration(startable)[["position", "brier"]], on="position")
    report.insert(0, "variant", args.variant)
    args.out.mkdir(parents=True, exist_ok=True)
    report.to_csv(args.out / f"res_{args.variant}_{args.season}.csv", index=False)
    per_gw = [{"position": position, "gw": gw,
               "rho": me._spearman(group["xp"], group["label_points"]),
               "ae": (group["xp"] - group["label_points"]).abs().mean()}
              for (position, gw), group in startable.groupby(["element_type", "gw"])]
    pd.DataFrame(per_gw).to_csv(args.out / f"gw_{args.variant}_{args.season}.csv", index=False)
    print(report.round(4).to_string(index=False), f"\n{time.time() - started:.0f}s")


if __name__ == "__main__":
    main()
