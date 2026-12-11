SEASON ?= 2026-27
SCORER ?= model
HORIZON ?= 3
# DATA_DIR is the data root as seen from apps/backend (override with an absolute path);
# `derive` reads and writes only under it.
DATA_DIR ?= ../../data
RAW_SEASON := $(DATA_DIR)/raw/$(SEASON)
DERIVED_SEASON := $(DATA_DIR)/derived/$(SEASON)
GO_ROOTS := --raw-root ../../data/raw --derived-root ../../data/derived

.PHONY: serve fetch fetch-all derive eval weekly matchday preflight backtest xp checklist-preview checklist-plan

## serve: run the MCP server (Ctrl-C to stop; restart after every git pull)
serve:
	cd apps/mcp-server && go run ./fpl-server $(GO_ROOTS) --default-season $(SEASON)

## fetch: refresh all raw data for the season (game, league, live GW, picks, element-status).
## Per-GW live points and entry picks are re-downloaded only for GWs that are not settled
## (the current GW, and any GW whose bootstrap event is unfinished or whose cached live.json
## still has a fixture without bonus confirmed); settled GWs already on disk are skipped and
## the run logs requests_fetched / requests_skipped.
fetch:
	cd apps/mcp-server && go run ./cmd/dev --season $(SEASON) $(GO_ROOTS) --refresh-now

## fetch-all: fetch, but re-download every GW's live points and entry picks (settled GWs too)
fetch-all:
	cd apps/mcp-server && go run ./cmd/dev --season $(SEASON) $(GO_ROOTS) --refresh-now --refetch-all

## derive: rebuild the weekly artifacts for SEASON (ownership -> panel && next-GW xP && 3-GW horizon -> team_env -> waiver -> my_week -> decision archive/grade -> player_values -> calibration -> track record)
## decision_eval and calibration are `-`-prefixed: they only feed track_record.md, so a failure warns and never blocks it.
## player_values.json (every player's xp_next / xp_h3 / ros_adj) feeds trade_check; it always asks for the model and falls back like waiver.
## waiver/my_week consume xp_gw<N>.parquet (SCORER=model) and fall back to the heuristic with a
## WARNING when it is missing or stale, so the panel && xP step is `-`-prefixed: a failure there
## (e.g. a missing archive panel, or no next GW after GW38) warns, and the decision artifacts and
## the track record still build (GW38 must still be scored).
## Panel and xP are chained with && on one recipe line, so xP never trains on an unrefreshed
## panel; the xP file records the panel's last finished GW (panel_max_gw) and waiver/my_week
## reject it unless that equals the bootstrap's last finished GW (N-1 between gameweeks,
## N-2 mid-gameweek while N-1 is still in play).
## The 3-GW horizon (xp_horizon_gw<N>.parquet, GW N..N+2 with features frozen at N) is built
## right after xp_gw<N> on the same line, so it fails together with it and never blocks
## waiver/my_week: without a fresh horizon file waiver ranks on the next GW and says so
## (horizon_fallback), without xp_gw<N> it falls back to the heuristic as above.
## team_env.json (per-team match environment, served by the team_env tool) is rebuilt from the
## season panel; it is `-`-prefixed so a missing panel warns instead of blocking the decision artifacts
## (the tool then errors for SEASON rather than serving the 2025-26 archive).
## SCORER={heuristic,model} picks the next-GW xP source for waiver/my_week.
## HORIZON={1,3,ros} picks the gain waiver_plan ranks on under SCORER=model (default 3).
## Reads/writes season-nested paths only; the flat data/ layout is the 2025-26 archive.
## DATA_DIR=<root> redirects every stage (the archive panel/seasons table are read from it too).
derive:
	cd apps/backend && uv run python -m backend.ml.ownership --season $(SEASON) --data-root "$(DATA_DIR)"
	-cd apps/backend && uv run python -m backend.ml.gameweeks --season $(SEASON) \
		--out "$(DERIVED_SEASON)/ml/player_gameweeks.parquet" \
		--gw-root "$(RAW_SEASON)/gw" --bootstrap "$(RAW_SEASON)/bootstrap/bootstrap-static.json" \
		&& uv run python -m backend.ml.matchmodel --gw next --season $(SEASON) --out "$(DERIVED_SEASON)/ml" \
		--panel "$(DATA_DIR)/derived/ml/player_gameweeks.parquet" "$(DERIVED_SEASON)/ml/player_gameweeks.parquet" \
		--bootstrap "$(RAW_SEASON)/bootstrap/bootstrap-static.json" \
		&& uv run python -m backend.ml.matchmodel --gw next --horizon --season $(SEASON) --out "$(DERIVED_SEASON)/ml" \
		--panel "$(DATA_DIR)/derived/ml/player_gameweeks.parquet" "$(DERIVED_SEASON)/ml/player_gameweeks.parquet" \
		--bootstrap "$(RAW_SEASON)/bootstrap/bootstrap-static.json"
	-cd apps/backend && uv run python -m backend.ml.teamenv --season $(SEASON) --data-root "$(DATA_DIR)"
	cd apps/backend && uv run python -m backend.ml.waiver --season $(SEASON) --scorer $(SCORER) --horizon $(HORIZON) --data-root "$(DATA_DIR)"
	cd apps/backend && uv run python -m backend.ml.myweek --season $(SEASON) --scorer $(SCORER) --data-root "$(DATA_DIR)"
	-cd apps/backend && uv run python -m backend.ml.decision_eval --season $(SEASON) --data-root "$(DATA_DIR)"
	cd apps/backend && uv run python -m backend.ml.player_values --season $(SEASON) --data-root "$(DATA_DIR)"
	-cd apps/backend && uv run python -m backend.ml.calibration --season $(SEASON) --data-root "$(DATA_DIR)"
	cd apps/backend && uv run python -m backend.ml.trackrecord --season $(SEASON) --data-root "$(DATA_DIR)"

## eval: calibration (M1 returner start rate, M2 points-per-start shrinkage, M3 ceiling) of every
## served xp_gw<N>.parquet, then archive this GW's waiver_plan (until waivers_time) and my_week (until deadline_time)
## and grade every archived GW in hindsight. Writes ml/calibration.json and ml/decision_eval.json,
## which trackrecord renders into track_record.md; derive runs the same steps.
eval:
	cd apps/backend && uv run python -m backend.ml.calibration --season $(SEASON) --data-root "$(DATA_DIR)"
	cd apps/backend && uv run python -m backend.ml.decision_eval --season $(SEASON) --data-root "$(DATA_DIR)"

## weekly: the whole weekly loop (fetch + derive)
weekly: fetch derive

## backtest: walk-forward evaluation of the match xP model vs the naive baselines
backtest:
	cd apps/backend && uv run python -m backend.ml.matcheval && uv run python -m backend.ml.matchmodel --backtest

## xp: build xp_gw$(GW).parquet and xp_horizon_gw$(GW).parquet (GW..GW+2) for a specific gameweek
## (SEASON defaults to 2026-27; derive does the next GW)
xp:
	@test -n "$(GW)" || (echo "usage: make xp GW=2 [SEASON=2026-27]"; exit 1)
	@test -n "$(SEASON)" || (echo "usage: make xp GW=2 [SEASON=2026-27]"; exit 1)
	cd apps/backend && uv run python -m backend.ml.matchmodel \
		--panel ../../data/derived/ml/player_gameweeks.parquet \
		        ../../data/derived/$(SEASON)/ml/player_gameweeks.parquet \
		--gw $(GW) --season $(SEASON) \
		&& uv run python -m backend.ml.matchmodel \
		--panel ../../data/derived/ml/player_gameweeks.parquet \
		        ../../data/derived/$(SEASON)/ml/player_gameweeks.parquet \
		--gw $(GW) --season $(SEASON) --horizon

## livefetch: minimal in-play refresh — current GW live points only (~2s)
livefetch:
	cd apps/mcp-server && go run ./cmd/dev --season $(SEASON) $(GO_ROOTS) --live-only --refresh-now

## matchday: near-live loop for game days — live points every 60s, full refresh every 10 min
matchday:
	bash scripts/matchday.sh

## preflight: full local CI (Go vet/test/fmt + uv sync/ruff/pytest)
preflight:
	bash scripts/preflight.sh

## autopilot: install the macOS background agents (always-on server + 15-min refresh)
autopilot:
	bash scripts/install-autopilot.sh

## autopilot-off: remove the background agents
autopilot-off:
	bash scripts/uninstall-autopilot.sh

## restart-server: reload the autopilot server (after code changes)
restart-server:
	launchctl kickstart -k gui/$$(id -u)/com.fplcopilot.server

## update: pull latest code and restart the autopilot server
update:
	git pull --ff-only
	-launchctl kickstart -k gui/$$(id -u)/com.fplcopilot.server

## stop / start: pause or resume the autopilot agents without uninstalling
stop:
	-launchctl bootout gui/$$(id -u)/com.fplcopilot.server
	-launchctl bootout gui/$$(id -u)/com.fplcopilot.refresh
	-launchctl bootout gui/$$(id -u)/com.fplcopilot.deadline
start:
	launchctl bootstrap gui/$$(id -u) $$HOME/Library/LaunchAgents/com.fplcopilot.server.plist
	launchctl bootstrap gui/$$(id -u) $$HOME/Library/LaunchAgents/com.fplcopilot.refresh.plist
	launchctl bootstrap gui/$$(id -u) $$HOME/Library/LaunchAgents/com.fplcopilot.deadline.plist

## checklist-preview: render the next deadline's checklist to stdout, sending nothing
## (KIND={trades,waivers,lineup} picks the kind; default: whichever deadline is next)
checklist-preview:
	cd apps/backend && uv run python -m backend.ml.deadline_agent preview --season $(SEASON) $(if $(KIND),--kind $(KIND))

## checklist-plan: the next deadlines with their computed research + delivery times
checklist-plan:
	cd apps/backend && uv run python -m backend.ml.deadline_agent plan --season $(SEASON)

## tui: live matchup dashboard in the terminal (game days; ←/→ switch matchup, r refresh, q quit)
tui:
	cd apps/mcp-server && go run ./cmd/tui --raw-root ../../data/raw --derived-root ../../data/derived
