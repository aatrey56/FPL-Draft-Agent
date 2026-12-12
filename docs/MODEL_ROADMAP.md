# Model roadmap — from heuristic serving to a backtested prediction engine

## Where this is

**Serving layer: built.** A 14-tool MCP server, a two-layout matchday TUI,
official team sheets and match events, projected auto-subs, a live league
table, and a predictions log. Data flows `fetch → derive → serve` near-live.

**Modelling layer: two models built.** A season-projection model (ridge +
persistence, honestly validated) and, as of 2026-08-24, the **match xP model**
(`backend.ml.matchmodel`) — two-stage, availability-gated, per position, and
measured against the baselines below on held-out gameweeks. The weekly tools
still serve the *heuristic* placeholder
(`projection / 38 × fixture multiplier × availability`); wiring them onto
`matchmodel` is the next task. The correlation study
(`data/derived/reports/stat_correlations_2526.md`) and the walk-forward
baseline benchmark (`backend.ml.matcheval`) are the analytical foundation.

## The data

- ~29.7k player-gameweek rows for 2025-26, 35 columns including xG, xA, xGC,
  BPS, defensive contributions, ICT, venue and opponent — underlying signals,
  not only outcomes.
- Six prior seasons (2019-20 → 2024-25) at season aggregate, joinable on the
  permanent `code`.

## Goal

A research-grade, backtested per-gameweek prediction engine that:

1. predicts points as a **distribution** (floor / median / ceiling,
   `P(haul)`), not a point estimate;
2. **beats the best naive baseline** on walk-forward evaluation, per position,
   with the improvement measured and logged every time the model changes;
3. carries a **live, calibrated track record** proving the edge week over week;
4. is reproducible end to end: ingestion → features → models → evaluation →
   serving → monitoring.

## Baselines (measured, 2025-26, GW≥6)

`backend.ml.matcheval` scores every predictor per gameweek, per position, over
two pools. Mean Spearman on the **startable** pool (players with recent
minutes — the set a manager actually chooses between):

| predictor | GKP | DEF | MID | FWD |
|---|---|---|---|---|
| last gameweek | 0.254 | 0.197 | 0.251 | 0.224 |
| trailing 3 mean | 0.219 | 0.170 | 0.218 | 0.216 |
| trailing 5 mean | 0.203 | 0.157 | 0.192 | 0.239 |
| season-to-date mean | 0.220 | 0.208 | 0.219 | 0.198 |
| **trailing minutes** | **0.297** | **0.253** | **0.277** | **0.239** |

Two findings that shape everything downstream:

- **Trailing minutes out-ranks every points-based predictor**, in every
  position. Playing time is the product; scoring is the margin. A minutes model
  is therefore stage one of the match model, not a detail.
- **Pool choice dominates the headline.** The same predictors score 0.42–0.65
  across the full panel, because most rows are players who were never going to
  feature and predicting zero for them is free accuracy. Any reported number
  must name its pool.

## The match model against those baselines (measured, held out)

`backend.ml.matchmodel --backtest` selects the ridge strength per position on
GW6-24 and reports on GW25-38. The split is the point: tuning and reporting on
the same gameweeks would make "beats the baseline" a claim about one season's
noise. Mean Spearman, **startable** pool, 14 held-out gameweeks:

| position | model | best baseline | edge | model top-20% | baseline top-20% | model MAE |
|---|---|---|---|---|---|---|
| GKP | 0.340 | 0.300 (last GW) | +0.041 | 0.275 | 0.229 | 1.99 |
| DEF | 0.378 | 0.243 (minutes) | +0.135 | 0.371 | 0.268 | 2.18 |
| MID | 0.430 | 0.266 (minutes) | +0.164 | 0.347 | 0.292 | 1.97 |
| FWD | 0.409 | 0.247 (mean l5) | +0.163 | 0.298 | 0.258 | 2.30 |

Stage 1 is calibrated, not merely ranked: Brier 0.16-0.20 with predicted start
rate within ~3pp of observed, per position.

Selected ridge strengths: GKP 1000, DEF 300, MID 100, FWD 100. The keeper
number is the interesting one — with ~18 startable keepers a gameweek, stage 2
is shrunk almost flat and the honest keeper model is very nearly *"is he the
number one, and is the opponent poor going forward"*.

### What to distrust in these numbers

- **One season, 14 gameweeks.** GKP's +0.041 is the thinnest edge on the
  smallest pool; treat it as "no worse than the baseline" rather than an edge.
- **The feature set was designed knowing the full-season baseline table.**
  Alpha selection is held out; feature *choice* is not. The next season is the
  real test.
- **Availability is inert in the backtest.** The panel carries no historical
  injury flags, so the gate contributes nothing to these numbers and only bites
  when serving live. That makes the backtest a floor, not a ceiling.

### Cold start: what this means for August

Trailing features are keyed on `(code, season)`, so in GW2 of a new season the
model has exactly one gameweek of within-season form. Measured on the real
2026-27 GW2 artifact: xP rank correlates 0.84 with GW1 points across the whole
pool, and 0.32 among likely starters — i.e. outside the "did they play at all"
signal the model is still adding fixture and role information, but the form
half of it rests on a single match. Early-season output should be read as
*fixture + role, lightly tinted by one gameweek*, and the cross-season priors
in RESHAPE_PLAN §6 remain the fix.

### Serving fix: team form was one gameweek stale (2026-10-06)

`matchfeatures._carry_team_form` filled a gameweek with no played rows — a
blank, or the outcome-free stub rows `build_gw_xp` scores — with the *pre*-GW
team-form value of the team's last played gameweek. Serving's
`team_scored_pg`, `team_conceded_pg`, `opp_scored_pg` and `opp_conceded_pg`
therefore ignored the most recent completed gameweek, and were all NaN at GW2
(so the cold-start GW2 numbers above were measured without team form). Such
gameweeks now carry the *post*-GW value: the mean over every played gameweek
strictly before the target, exactly what a training row for that gameweek
sees. Played rows are unchanged (verified identical on the 2025-26 and 2026-27
panels).

Measured impact:
- **GW6 2026-27 xP:** mean absolute change 0.03 (median 0.01, max 0.30) over
  667 players; 18 of the top 20 and 48 of the top 50 unchanged. Small because
  at GW6 the missing gameweek is one of five in an expanding mean; the
  reviewer's rebuild saw shifts of up to 2.2 at GW2, where the old value was
  NaN.
- **2025-26 backtest:** byte-identical. Only blank-gameweek rows changed
  (409), and those never reach stage 2 (not played) or a score (0 fixtures).

### On `ep_next`

`MATCH_MODEL_SPEC.md` originally set FPL's own `ep_next` as the bar. It is not
reachable from this project's sources: the **draft** API returns the field but
leaves it null, and no historical archive (including the public vaastav mirror)
carries it per gameweek. Options, unresolved: amend the acceptance criterion to
the best naive baseline above, or add the public FPL API as a second read-only
source and snapshot `ep_next` weekly so a real comparison accumulates
prospectively. Until then, the baselines above are the bar.

## Live-season check — 2026-27 GW2-5

`uv run python -m backend.ml.matchmodel --eval-season 2026-27 --eval-gws 2-5
--panel <archive panel> <2026-27 panel> --out data/derived/2026-27/ml/` scores
each target gameweek *as it would have been served*
(`matchmodel.served_walk_forward`):

- **Training set:** every row of the seasons that started before 2026-27 (the
  2025-26 archive) plus 2026-27 rows with `gw < N` — what `build_gw_xp` fits
  on. Later seasons are never included.
- **Features:** the panel's GW-N rows are stripped to outcome-free stubs and
  featurised through `stub_frame`, the same function `build_gw_xp` uses, so
  the scored features are the served ones by construction (pinned by a parity
  test against `upcoming_fixture_rows` + `build_gw_xp`). Outcomes are attached
  only after scoring. This differs from `--backtest`, which trains within one
  season on panel rows.
- Alphas are the shipped `SELECTED_ALPHAS` (nothing tuned on these gameweeks);
  every metric averages over the same gameweeks (`gws`). It writes
  `derived/2026-27/ml/match_model_eval_gw2-5.csv`.

Mean per-gameweek Spearman, **startable** pool, 4 gameweeks (re-run 2026-10-06
on the serving path, after the team-form carry fix):

| position | model | best baseline | edge | model top-20% | baseline top-20% | model MAE |
|---|---|---|---|---|---|---|
| GKP | 0.391 | 0.223 (mean l5) | +0.168 | 0.312 | 0.250 | 2.26 |
| DEF | 0.342 | 0.226 (minutes) | +0.117 | 0.405 | 0.298 | 2.43 |
| MID | 0.345 | 0.291 (minutes) | +0.054 | 0.296 | 0.333 | 2.05 |
| FWD | 0.412 | 0.356 (minutes) | +0.056 | 0.462 | 0.488 | 2.69 |

The numbers match the first (pre-parity) run to three decimals: on finished
gameweeks the stub features equal the panel rows' own features once team form
carries the latest completed gameweek, so the earlier run's *numbers* stood —
it was serving, not the eval, that had been stale. The full pool agrees (model
ahead in all four positions, +0.03 to +0.12). Stage 1 holds up live: Brier
0.07 / 0.13 / 0.13 / 0.12 (GKP/DEF/MID/FWD), predicted start rate within 4pp
of actual.

**Verdict: model wins 4/4** (rule: startable-pool Spearman ≥ best baseline in
≥ 3 of 4 positions and within 0.02 on the fourth). Per the S1 → S2 decision
rule, the weekly tools should default to the model scorer (`--scorer model`)
once they are wired onto it; until then they still serve the heuristic.

Caveats: GW2 form is one gameweek; four gameweeks is a small sample (the
baselines differ by less than the week-to-week spread), and top-20% precision
is behind the baseline for MID/FWD even where Spearman is ahead. Availability
is inert here (no historical flags), as in the backtest. GKP `minutes_only` is
constant at GW2 (every startable keeper has one 90-minute game), so all its
metrics average 3 gameweeks, not 4; it is not the best GKP baseline.

**Known limitation — double and blank gameweeks.** Serving (`score_fixtures`)
scores each fixture of a double against its own opponent and sums. The panel
stores a double as one row with `num_fixtures == 2` and *no* opponent or venue
(an ingest gap: all 409 DGW rows of 2025-26 — GW26/33/36 — lack them), so the
eval scores such a row once with imputed opponent features × 2, and a blank
row (`num_fixtures == 0`) as 0 where serving has no row. Pinned by a test. It
does not touch this check: 2026-27 GW2-5 has **0** double and 0 blank rows.
The same gap reaches 8 single-fixture rows of 2026-27 GW2-5
(`num_fixtures == 1`, no `opponent_team`): the eval imputes their opponent
features where serving would know the opponent. Fixing both needs
per-fixture rows in `GAMEWEEK_INGEST`.

## Live track record — scored weekly

The live check above is a one-off. The standing answer is
`backend.ml.trackrecord` (#178: the model's own output is the accountability
log), run by `make derive` after the xP step:

```
uv run python -m backend.ml.trackrecord --season 2026-27 [--data-root ../../data] [--gws 3-5] [--rescore]
```

For every finished gameweek of the season it scores `model_xp` and the five
baselines per position, on the startable and full pools, plus Stage-1 Brier,
and upserts `derived/<season>/ml/track_record.csv` (one row per
`gw, pool, position, predictor, source`; 4 GWs × 2 pools × 4 positions × 6
predictors = 192 rows at GW5) and rewrites `track_record.md`.

- **`live`** — `xp_gw{N}.parquet` exists and predates the GW-N deadline: the
  forecast actually served. Derive only writes the *next* GW, so a past file is
  a pre-deadline forecast. A file built after the deadline (by its
  `generated_at` parquet stamp, else its mtime; e.g. a manual `make xp GW=n`),
  or one whose `gw` column is not N, is ignored with a warning; live rows
  already in the CSV are kept even if the file later disappears.
- **`replay`** — otherwise: rebuilt as it would have been served, through
  `matchmodel.served_walk_forward` (the live-season check's path: earlier
  seasons + earlier GWs of this one, features from outcome-free stubs via
  `stub_frame`; today's code, no availability gate). Not live evidence, and
  the markdown labels every replay row as such.
- GW1 is skipped (no in-season history, so no trailing predictor can rank it).
  Each predictor is scored on the players the model covered that week. A re-run
  with unchanged inputs leaves the CSV byte-identical. No `ep_next` column: the
  draft API leaves it null.
- Gameweeks already in the CSV are not scored again (a replay re-fit takes
  ~70s and the autopilot derives every 15 minutes) unless `--rescore` is
  passed, they are named in `--gws`, or a recorded `replay` week has since
  gained a usable live file.

First record (2026-10-06, GW2 live, GW3-5 replay; re-run on the serving path the
same day — every replayed score unchanged), startable pool, mean Spearman:
GKP 0.289 vs 0.223 (mean l5), DEF 0.345 vs 0.226 (minutes), MID 0.305 vs 0.291
(minutes), FWD 0.406 vs 0.356 (minutes). The one live week is the warning: the
served GW2 forecast scored GKP −0.021 and MID 0.188, where the GW2 replay
scores 0.388 and 0.346. Replay flatters the model — the edge claimed in the
live-season check has to be re-earned by live rows from GW6 on.

## Team style features (Phase 3d) — tested, rejected (2026-12-12)

Question: do team pressing/style stats add anything to Stage 2 beyond the
existing opponent goals / points-allowed features? Answer: **no** — every
variant is within noise on both seasons, so nothing was wired into
`matchfeatures` / `matchmodel` / `team_env`. Harness (reproducible, not
production code): `docs/experiments/team_style_ab.py`.

**Features** (all trailing, built strictly before the GW, own team and
opponent):

* *Understat* (`$FOOTBALL_DATA_ROOT/managers/team_matches.parquet`): ppda,
  ppda_allowed, deep, deep_allowed, xpts, npxG, npxGA — mean of the team's
  last 10 matches kicking off before the GW's FPL deadline (≤400 days back,
  so it spans the season boundary). Understat names map to FPL ids via the
  season's bootstrap. The file stops at 2026-10-17 (Understat has served an
  error page since ~2026-11-03), so it can't serve the live season and was
  evaluated on 2025-26 only.
* *FPL panel* (serving-capable): per-fixture team sums of
  defensive_contribution, tackles, recoveries, CBI, xG, plus xGC — mean over
  the team's last 10 played GWs of the season.

**Variants**: `press_only` (DEF/GKP + opp deep, own deep_allowed; MID/FWD +
opp deep_allowed, opp ppda), `style_pos` (those + opp npxG / npxGA),
`xg_only` (opp/own npxG, npxGA for all), `style_all` (all Understat columns),
`fpl_pos` (DEF/GKP + opp xG, own xGC; MID/FWD + opp xGC, opp defensive
contributions), `fpl_all` (all FPL-panel columns).

**Method**: `served_walk_forward`, shipped `SELECTED_ALPHAS`, startable pool;
Δρ is the paired per-GW difference in Spearman(xp, points) vs `base`, ±1 SE.
Stage 1 is role-only and untouched, so Brier is identical in every variant
(2025-26: GKP .121 / DEF .167 / MID .175 / FWD .192).

2025-26, GW6-38 (base ρ: GKP .298, DEF .330, MID .379, FWD .353; MAE 2.00 / 2.29 / 2.03 / 2.35):

| variant | GKP Δρ | DEF Δρ | MID Δρ | FWD Δρ | ΔMAE range |
|---|---|---|---|---|---|
| press_only | +.016 ± .012 | +.002 ± .007 | +.003 ± .002 | +.002 ± .006 | −.015…+.007 |
| style_pos | +.018 ± .016 | +.003 ± .008 | +.001 ± .003 | −.001 ± .006 | −.020…+.005 |
| xg_only | +.008 ± .014 | +.008 ± .008 | −.001 ± .003 | −.009 ± .007 | −.014…+.003 |
| style_all | +.028 ± .019 | +.004 ± .009 | −.004 ± .005 | −.018 ± .013 | −.022…+.004 |
| fpl_pos | +.005 ± .007 | +.002 ± .005 | +.000 ± .001 | −.006 ± .005 | −.007…+.013 |
| fpl_all | −.013 ± .011 | +.006 ± .008 | −.001 ± .003 | −.003 ± .012 | −.003…+.027 |

2026-27, GW7-14, FPL-panel variants only (base ρ: GKP .242, DEF .324, MID .360, FWD .480):

| variant | GKP Δρ | DEF Δρ | MID Δρ | FWD Δρ |
|---|---|---|---|---|
| fpl_pos | −.023 ± .026 | −.000 ± .010 | +.002 ± .004 | −.006 ± .004 |
| fpl_all | −.019 ± .030 | +.007 ± .012 | +.005 ± .005 | −.002 ± .014 |

Reading: no delta clears 2 SE, the signs flip between positions and seasons,
and MAE moves by ≤0.03. The best-looking cell (`style_all` GKP +.028) is the
noisiest position (~18 startable keepers a GW) and comes with FWD −.018.
Univariately the style columns do carry a little more signal than the
existing opponent columns (|ρ| with points ≈ .05–.08 vs .02–.06 in the
startable pool), but it doesn't survive conditioning on player form. Fixture
context is a small margin in this model; the open lever is per-component
modelling (clean sheets ↔ opponent attack) under Phase A, not more team
covariates. Revisit only with that, or once Understat resumes.

## Phases

### Phase A — Match xP model  *(core built 2026-08-24)*
- ~~**Minutes / start-probability model first**, availability-gated.~~ Built:
  `matchmodel.StartModel`, two ridge heads (`started`, `played`) plus the live
  bootstrap availability factor. Deliberately swappable for a predicted-lineups
  feed without touching stage 2.
- ~~**Fixture-aware**~~ Built: opponent goals for/against and points-allowed-to-
  this-position are stage-2 features; fitting per position is what makes the
  weighting position-specific.
- ~~**Walk-forward evaluation** against the baselines above~~ Built, with the
  alpha-selection window held out. Numbers above.
- **Still to do:**
  - **Component expected points**: appearance, goals, assists, clean sheet,
    goals conceded, saves, defensive contributions, bonus — each modelled on
    its own driver and summed. Today stage 2 is a single regression onto
    points, so `drivers` names features rather than *point sources*, and the
    spec's position × opponent buy matrix is implicit in the coefficients
    rather than explicit in the output.
  - **Venue-split team environment** (`lambda_for`/`lambda_against` per venue)
    and the `fixture_targets` derived view.
  - **`trade_check` on match xP** (built 2026-10-07): `backend.ml.player_values`
    exports every player's `xp_next` / `xp_h3` / `ros_adj` (the waiver_plan
    table, role overrides applied) to `player_values.json`; trade_check
    compares sides on all three, verdict led by `ros_adj` (±10) with 3-GW
    swings (±2) flagged. Missing/stale (gw ≠ bootstrap's next GW) or
    heuristic-built file → the old projection + VOR path with
    `value_source: "heuristic"` and `value_source_reason`.
  - **Horizons** (built 2026-10-06, see "Horizons" below): `waiver_plan`
    carries next-GW / 3-GW / ROS gains and ranks on `--horizon`.
  - Club-move flag and `expected_minutes` surfaced (built 2026-10-06, see
    "Role signals": fixes the case where persistence carries a departed
    starter's role into a new season).

### Phase B — Underlying-metrics and breakout detection
- Trend detection on xG / xA / xGI / minutes: flag players whose underlying
  output is rising before the points follow.
- **Luck adjustment**: separate skill from variance (finishing G−xG, BPS
  variance). The correlation study shows finishing luck does not repeat
  year over year — turn that into explicit regression-to-mean signals.
- Feeds `fixture_targets` and `waiver_plan` with a stated reason per pick.
- **General bench factor**: the role factor applies to club-movers only; a
  player who lost his place at the same club still carries his full
  projection (the heuristic scorer can rank a 0-minute non-mover first).

### Phase C — Distributions and portfolio optimisation
- Quantile or simulation output: floor, ceiling, `P(haul ≥ 10)`. Start/sit and
  differential decisions care about ceilings, not means.
- Lineup and draft optimisation under formation and roster constraints, with a
  risk setting (chase ceiling vs protect floor) and 12-team scarcity.

### Phase D — Track record and writeup
- ~~Accumulate backtested and live predictions.~~ Built: `trackrecord.py`
  (see "Live track record" above); live rows accrue from GW6.
- Calibration plots, edge-vs-baseline charts, and a written account of what
  worked, what did not, and why.

## Waiver replay harness

`backend.ml.replay` rebuilds each 2026-27 waiver deadline (GW2-5 by default)
from the ownership snapshots and per-GW live files as they stood at
`waivers_time`, scores `waiver_plan`'s rank-1 add/drop against realized raw
points, and compares it with `no_change`, `std_points`, `form3` and my actual
moves (`me`). Run `uv run python -m backend.ml.replay --season 2026-27
--gws 2-5` from `apps/backend` (`--data-root` points at another checkout's
`data/`); it writes `derived/2026-27/ml/waiver_replay_heuristic.json` or
`waiver_replay_model_h<horizon>.json` (`--scorer {heuristic,model}`,
`--horizon {1,3,ros}`). Availability is
neutralised (only the current status/news snapshot exists), so n=4 deadlines
proves the harness runs, not the model. The as-of contract and caveats are in
the module docstring.

## Weekly tools on match xP

`waiver_plan` and `my_week` take `--scorer {heuristic,model}`; the default is
`model` because the 2026-27 GW2-5 live check (startable pool, Spearman model
vs best baseline: GKP 0.391 vs 0.223, DEF 0.342 vs 0.226, MID 0.345 vs 0.291,
FWD 0.412 vs 0.356) met the win rule in 4 of 4 positions. The Makefile
`SCORER` variable and `replay` CLI default the same way. `model` joins
`xp_gw<N>.parquet` on the permanent `code`; players it does not cover (blank
GW) get the heuristic value, tagged `xp_source` = `heuristic` (`none` when
there is no projection either). N is `matchmodel.next_gameweek` for the xP
build, `waiver_plan` and `my_week` alike (the heuristic fixture loads start
at N too, dropping a still-in-play gameweek from the bootstrap fixture
map). This applies to `SCORER=heuristic` as well, and changes its output
mid-gameweek: with GW N in play (past its deadline, unfinished), the
heuristic fixture loads and my_week's `gw` used to start at N (the smallest
fixture-map key, a locked gameweek) and now start at N+1. Between gameweeks
the heuristic output is unchanged. `xp_gw<N>.parquet` is stale unless its `gw`
is N and its `panel_max_gw` (the last finished GW in the training panel,
stamped by `build_gw_xp`) equals the bootstrap's last finished gameweek;
`make derive` chains the panel rebuild and the xP build with `&&`, so a
failed panel step never yields an xP file trained on an old panel.
Between gameweeks that is N-1. Mid-gameweek (GW N-1 in play, planning for N)
it is N-2, and a file trained through N-2 is served from the deadline on (the
earlier `== N-1` rule rejected every model file until the gameweek finished,
which is exactly when `scripts/matchday.sh` runs derive). Once GW N-1
finishes, that file is stale until derive rebuilds it. A missing, unreadable or stale file falls back to the
heuristic for everyone with a WARNING, and the JSON says so: `scorer` is the
scorer actually used (`heuristic` after a fallback), beside
`scorer_requested`, `xp_fallback` and `xp_fallback_reason`. A served model
row is reconciled against the CURRENT bootstrap: a player now at availability
0 (status u/i/s without a chance, or chance 0) gets `xp_next`/`p_start` 0 and
`xp_reconciled: true` (count in the JSON's `xp_reconciled`), since the file's
Stage-1 gate saw the bootstrap of its build time. Waiver recs rank
by `next1_gain`; a free agent with no ROS projection but a model `xp_next`
(promoted clubs) is ranked too, with `season_gain` null and `season_unknown`
true (it counts as 0 for the label and ordering, so at most a `stream`);
`next3_xp` was heuristic when this was wired, so that free agent's
`add_next3_xp` and `next3_gain` were null (unknown); since the horizons work
("Horizons" below) the model values the 3 GWs too and both are numbers. The
drop pick is described under "Role signals" below. Known scale mismatch:
model xP averages higher than the `ros/38` heuristic fallback, so a
heuristic-valued drop flatters model-valued adds; with the horizon file
every player with a club is model-valued over the 3 GWs, which leaves the
fallback to positions the panel cannot fit.

`replay --scorer model` rebuilds the match xP per deadline N from
`archive panel UNION season panel[gw completed by T_N]` with the same neutral
availability as the heuristic (a guard raises if any other season gw is
present). GW k counts as completed by the waiver cutoff T_N when its last
fixture's `kickoff_time` + 2.5h <= T_N (live.json fixtures, else bootstrap
fixtures; no kickoff times = the old `k < N` rule with a WARNING), so a
congested midweek where GW N's waivers close before GW N-1's last match
excludes N-1; the baselines' history and the departed rule's minutes use the
same set. No 2026-27 GW2-5 deadline is affected (every GW N-1 ended >= 2.5
days before T_N), so the totals below are unchanged. Replay
`waiver_plan` rank-1 `gw_gain` totals over GW2-5 (n=4, a reported number, not
a gate): heuristic **-15.0**, model **+8.0**; `std_points` +7.0, `form3` +7.0
and `me` +2.0 are identical between scorers. Model history: +9.0 as first
wired, +10.0 after the carried team-form fix, +8.0 once model-valued free
agents without a ROS projection are ranked (they become the rank-1 pick at
GW3-5: Slater, McAtee, McAtee). That +8.0 is the next-GW ranking, now
`--horizon 1`; outputs go to `waiver_replay_heuristic.json` and
`waiver_replay_model_h<horizon>.json` (see "Horizons").

## Role signals

The season projection is club-move blind: it rates a transferred player on
his old club's role (2026-27: 65 of the 480 players with a 2025-26 row
changed club). Three signals, all in `backend/ml/waiver.py`, used by
`waiver_plan` and `my_week` on either scorer:

- **Club-move factor.** `club_moved` = bootstrap club != prior-season club
  (`None` with no prior row). `expected_minutes` = mean minutes over the last
  `ROLE_MINUTES_WINDOW` (5) finished GWs of the season panel, a missing row
  counting as 0; `None` when the panel has no rows. For club-movers only,
  `ros_adj = ros_points x clip(expected_minutes / ROLE_MINUTES_FULL (60),
  ROLE_FLOOR (0.15), 1.0)`. `season_gain`, the drop pick and the heuristic
  per-GW baseline (`ros_adj / 38`, so `next3_xp` and the heuristic `xp_next`)
  use it; `ros_points` is still emitted. Example from the live data: a
  175-point defender who moved and has played one match in five (the
  heuristic replay's rank-1 add at the GW4 and GW5 deadlines, for -1 and 0
  points) now carries `ros_adj` 52.5 and drops out of the list. Scope is
  club-movers only, the measured failure: a player benched at the same club
  keeps factor 1.0 (a general bench factor is Phase B). A club-mover whose
  status is not `a` also keeps 1.0 — injured or doubtful, his low minutes
  are the absence, not a lost role (live: Struijk ROS 108 was scaled to 35
  and Wilson 105 to 51 while flagged); the availability gate handles his
  next gameweek.
- **Departed drop pick.** Sort key `(status != "u", ros_adj, xp_next)`, with
  `ros_adj` 0 for a departed player (projected or not), so he is always the
  drop at his position and replacing him counts as a season gain.
  `drop_candidates` in `waiver_plan.json` lists the top 3 per position.
- **`role_overrides.json`** (optional, `data/derived/<season>/ml/`,
  hand-maintained). An entry matches one player by `player` (web name) +
  `team` (short name), or by `code` when given. `p_start` replaces the
  model's: `xp_next = p_start x xp_started`, where `xp_started` is the
  Stage-2 points-if-he-starts now carried in `xp_gw<N>.parquet` (summed
  over the GW's fixtures, so a double counts each opponent; the heuristic at full availability for a player
  the model does not cover). The substitute-cameo term is dropped on
  purpose. `return_gw > N` forces 0; once `return_gw <= N` the entry is
  expired and ignored. A player whose availability factor is 0 (status
  u/i/s or a 0% chance) is never overridden: the entry is `overrides_blocked`
  and his row keeps the gate's 0 (live data: Mateta, status i, would
  otherwise have gone 0.00 -> 1.87 on a stale p_start 0.60). The output lists
  every entry under `overrides_applied`, `overrides_unmatched`,
  `overrides_expired`, `overrides_stale` or `overrides_blocked`. Staleness:
  `valid_through_gw` bounds an entry explicitly; an entry with neither
  `return_gw` nor `valid_through_gw` describes only the first GW whose
  deadline falls after its `as_of` (fallback: the file's `as_of`/`updated`,
  then its mtime) and is `overrides_stale` after that. On the live file
  (`updated` 2026-08-27, no per-entry dates) every undated entry was written
  for GW2 and is stale for GW6.
  Overrides touch the next GW, and since the horizons work the model's
  3-GW value event by event (see "Horizons"); never ROS, and never a
  heuristic `next3_xp`.
- **`squad_prefs.json`** (optional, `data/derived/<season>/ml/`,
  hand-maintained, gitignored): `{"never_drop": [{"player", "team"?,
  "code"?, "until_gw"?, "note"?}]}`. Entries match a player exactly like
  role overrides (`waiver.match_player_rows`: `code` first, else `player` +
  `team`; exactly one row or the entry is `never_drop_unmatched`).
  `drop_order` excludes protected players, so they are neither the drop pick
  nor a `drop_candidates` row; the pick falls to the next eligible player at
  the position, and a fully protected position yields no recs
  (`best_by_position[pos] == []`). `until_gw` is inclusive: the entry is
  `never_drop_expired` once the planned GW is past it, and a missing
  planned GW (season over) leaves it live. A departed (status `u`) protected
  player is also never the drop; `my_week` says to remove the entry instead
  of "drop him". Other drop consumers (`drop_radar` is league-wide
  ownership changes, `trade_check` is player-vs-player) propose no squad
  drops; the deadline checklist reads `drop_candidates` from
  `waiver_plan.json`, so it inherits the protection.

Replay (GW2-5, rank-1 `gw_gain`): `--scorer model` passes the as-of season
panel (gameweeks completed by the waiver cutoff) to the role signals and scores **+8.0**, the same picks as
before them (next-GW xP already ranks low-minute players down; the factor
changes labels, `season_gain` and the heuristic fallback values).
`--scorer heuristic` is kept as the pre-xP baseline: it runs without a
season panel and still scores **-15.0** with the same rank-1 rows. It is
not strictly frozen: the replay's departed rule (today's status `u` + 0
minutes before N keeps a player `u` in the neutral bootstrap) now also
forces that player to be the drop pick in the heuristic run, as in the
model run. On GW2-5 that changes no rank-1 pick, so the totals are equal.
`role_overrides.json` is never replayed (it is knowledge as of today).

## Horizons

Built 2026-10-06. `matchmodel.build_horizon_xp` scores GW N, N+1 and N+2
from one fit with **feature-freeze** — form as of GW N, only the fixture
moves — and writes `xp_horizon_gw<N>.parquet` (one row per (code, event) plus
`xp_h1`, `xp_h3`, `events_covered`); the contract, including the "same
availability for all three events" assumption, is in MATCH_MODEL_SPEC.md
("Horizons and outputs"). `xp_h1` equals `xp_gw<N>.xp` exactly (checked on
the GW6 build: 667 players, max abs difference 0.0). `make derive` builds it
on the same `-`-prefixed line as the panel and `xp_gw<N>`, so it fails with
them and never blocks the weekly run; `make xp GW=n` builds both files.

`waiver_plan` puts `gains = {gw1, gw3, ros}` on every rec (the flat
`next1_gain` / `next3_gain` / `season_gain` stay) and ranks on
`--horizon {1,3,ros}`, default 3, under the model scorer; `rank_by` records
the ranking used. `gw3` is the horizon sum for every player the file covers
(`add_next3_source: model`), which includes free agents with no ROS
projection, so a promoted club's starter now has a 3-GW gain. Labels read
the ranking's short horizon (`gw1` under `--horizon 1`, `gw3` otherwise)
against the season gain. Fallbacks, both loud: no usable `xp_gw<N>` → the
heuristic scorer and its unchanged legacy ranking, whatever `--horizon`
says; `xp_gw<N>` but no usable horizon file (missing, unreadable, stale, or
disagreeing with `xp_gw<N>` on the next GW) → `horizon_fallback: true`,
heuristic 3-GW values, and `--horizon 3` ranks on the next GW as before.

Role overrides and the horizon: an entry is applied per event with the same
lifetime rules as for the next GW. An undated entry is live for GW N only
(it is stale for N+1), so it changes one of the three events;
`valid_through_gw` carries its `p_start` through that gameweek; `return_gw`
zeroes every event before it and leaves the later ones at the model's
value. An overridden event is worth `p_start × xp_started`, as for the next
GW. A blocked entry (availability 0) changes nothing.

Known limits: (1) feature-freeze — the horizon ranks schedules, not form
trajectories; (2) one availability factor for three gameweeks — an injured
drop candidate reads as 0 over the horizon, which inflates every `gw3` gain
against him if he is back for N+1 (on the GW6 run the drop at MID is an
injured player and every MID add shows about +10 for that reason: read
`gains.gw3` next to the drop's news); (3) when the bootstrap holds fewer
than three future events `xp_h3` covers fewer (`horizon_events` in the
JSON).

Replay (GW2-5, `waiver_plan` rank-1 picks, n=4, reported not gated; `gw3`
totals cover GW2-3 only, the deadlines with three finished gameweeks):

| run | `gw_gain` | `gw3_gain` |
|---|---|---|
| `--scorer heuristic` (ignores `--horizon`) | -15.0 | -14.0 |
| `--scorer model --horizon 1` | +8.0 | +20.0 |
| `--scorer model --horizon 3` | +7.0 | +27.0 |

`--horizon 1` reproduces the pre-horizon model replay pick for pick. Ranking
on 3 GWs changes one rank-1 pick (GW3: Ampadu for Slater): one point less
that week, seven more over the three. Two deadlines is not evidence that the
3-GW ranking is better; it is the default because a waiver add is held for
more than one gameweek.

Drop on the horizon's value (model scorer drops the squad player with the
lowest value on the ranking horizon, ROS-unprojected players included;
heuristic unchanged at -15.0 / -14.0): `--scorer model --horizon 3` moves to
**+12.0** `gw_gain` / **+24.0** `gw3_gain`. Rank-1 picks now drop the
injured Kroupi.Jr (GW2, 4, 5) and the low-minutes J.Timber (GW3) instead of
the lowest-ROS teammate. Still n=4 deadlines: not evidence either way.

## Working rules

- Plain Python → parquet first (per `CLAUDE.md`); no warehouse until a task
  demands one.
- Every model change reports a walk-forward number against the baselines.
- Every reported metric names its evaluation pool.
