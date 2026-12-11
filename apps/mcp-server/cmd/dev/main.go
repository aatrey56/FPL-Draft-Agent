package main

import (
	"encoding/json"
	"flag"
	"fmt"
	"log"
	"os"
	"path/filepath"
	"strconv"
	"sync"
	"time"

	"github.com/aatrey56/FPL-Draft-Agent/apps/mcp-server/internal/config"
	"github.com/aatrey56/FPL-Draft-Agent/apps/mcp-server/internal/fetch"
	"github.com/aatrey56/FPL-Draft-Agent/apps/mcp-server/internal/ledger"
	"github.com/aatrey56/FPL-Draft-Agent/apps/mcp-server/internal/model"
	"github.com/aatrey56/FPL-Draft-Agent/apps/mcp-server/internal/points"
	"github.com/aatrey56/FPL-Draft-Agent/apps/mcp-server/internal/pulse"
	"github.com/aatrey56/FPL-Draft-Agent/apps/mcp-server/internal/reconcile"
	"github.com/aatrey56/FPL-Draft-Agent/apps/mcp-server/internal/store"
	"github.com/aatrey56/FPL-Draft-Agent/apps/mcp-server/internal/summary"
)

type GameMeta struct {
	CurrentEvent         int  `json:"current_event"`
	CurrentEventFinished bool `json:"current_event_finished"`
	WaiversProcessed     bool `json:"waivers_processed"`
	NextEvent            int  `json:"next_event"`
}

func main() {
	var (
		leagueID        = flag.Int("league", 0, "draft league id (required; pass --league)")
		gwMin           = flag.Int("gw-min", 1, "minimum gameweek to fetch (default 1)")
		gwMax           = flag.Int("gw-max", 0, "maximum gameweek to fetch (0 = current)")
		rawRoot         = flag.String("raw-root", "data/raw", "root directory for raw JSON")
		derivedRoot     = flag.String("derived-root", "data/derived", "root directory for derived JSON")
		pretty          = flag.Bool("pretty", true, "pretty-print JSON to disk")
		sleepMS         = flag.Int("sleep-ms", 250, "sleep between requests in ms")
		refreshMode     = flag.String("refresh", "scheduled", "refresh mode: none|scheduled|all")
		fastMode        = flag.Bool("fast", false, "fast refresh: only game meta + league transactions/trades + tx summary")
		workers         = flag.Int("workers", 1, "parallel fetch workers for live/entry endpoints (default 1)")
		live            = flag.Bool("live", false, "disable cache and disk writes")
		refreshNow      = flag.Bool("refresh-now", false, "force refresh regardless of schedule (settled GWs already on disk are still skipped; see --refetch-all)")
		refetchAll      = flag.Bool("refetch-all", false, "re-download every GW's live points and entry picks in range, including settled GWs (default: a settled GW whose files are on disk is skipped)")
		deriveDraft     = flag.Bool("derive-draft", true, "build draft ledger from choices")
		deriveSnaps     = flag.Bool("derive-snapshots", true, "build entry snapshots from raw entry events")
		reconcileOn     = flag.Bool("reconcile", true, "compare draft ledger vs snapshots and write mismatch report")
		summaryHorizons = flag.String("summary-horizons", "5,10,20", "comma-separated horizons in GWs for summaries")
		summaryRisks    = flag.String("summary-risks", "low,med,high", "comma-separated risk levels for summaries")
		season          = flag.String("season", "", "season label (e.g. 2026-27): nests raw/derived roots as <root>/<season>. Empty = legacy flat layout (the 2025-26 archive) — pass it for all new-season fetches so old seasons are never overwritten")
		elementStatus   = flag.Bool("element-status", true, "fetch league element-status (ownership) and archive a timestamped snapshot for the drop-radar")
		liveOnly        = flag.Bool("live-only", false, "minimal in-play refresh: game meta + current GW live points only (for near-live matchday tracking)")
	)
	flag.Parse()

	// --league falls back to LEAGUE_ID from the environment or the repo .env,
	// so the weekly loop never needs the id typed (or committed anywhere).
	if err := config.FindAndLoadDotEnv(); err != nil {
		log.Printf("warning: could not load .env: %v", err)
	}
	if *leagueID == 0 {
		if fromEnv, err := strconv.Atoi(os.Getenv("LEAGUE_ID")); err == nil {
			*leagueID = fromEnv
		}
	}

	// Season-nested layout: data/raw/<season>/... and data/derived/<season>/...
	// keeps each season's data isolated (the flat legacy layout holds 2025-26).
	rawDir := *rawRoot
	derivedDir := *derivedRoot
	if *season != "" {
		rawDir = filepath.Join(*rawRoot, *season)
		derivedDir = filepath.Join(derivedDir, *season)
	}

	st := store.NewJSONStore(rawDir)
	client := fetch.NewClient(st)
	client.PrettyWrite = *pretty && !*live
	client.Sleep = time.Duration(*sleepMS) * time.Millisecond
	client.UseCache = !*live
	client.DisableWrite = *live

	now := time.Now()
	loc, err := time.LoadLocation("America/New_York")
	if err != nil {
		log.Fatal(err)
	}

	// Determine refresh policy.
	mode := *refreshMode
	if mode != "none" && mode != "scheduled" && mode != "all" {
		log.Fatalf("invalid refresh mode: %s", mode)
	}

	scheduledActive := mode == "scheduled" && isScheduledWindow(now.In(loc))
	forceAll := mode == "all" || *refreshNow

	// Always fetch game meta; force refresh only when needed to gate decisions.
	gameBody, err := client.GameMeta(forceAll || scheduledActive)
	must(err)

	var game GameMeta
	if err := json.Unmarshal(gameBody, &game); err != nil {
		log.Fatal(err)
	}

	// --live-only: the near-live matchday path. One small GET for the current
	// GW's live points (plus the game clock already fetched above) and exit —
	// cheap enough to run every minute during matches.
	if *liveOnly {
		gw := game.CurrentEvent
		if gw == 0 {
			gw = game.NextEvent
		}
		must(client.EventLive(gw, true))
		refreshSquads(pulse.NewClient(), st, gw, time.Now())
		// Standings and transactions are tiny GETs — refreshing them here
		// keeps the League and Transactions panels live too.
		must(client.LeagueDetails(*leagueID, true))
		must(client.LeagueTransactions(*leagueID, true))
		log.Printf("live-only refresh: GW %d\n", gw)
		return
	}

	refreshBootstrap := forceAll || scheduledActive
	refreshDraftChoices := forceAll
	refreshTransactions := forceAll || (scheduledActive && game.WaiversProcessed)
	refreshLeagueDetails := forceAll || (scheduledActive && (game.WaiversProcessed || game.CurrentEventFinished))
	refreshLive := forceAll || (scheduledActive && game.CurrentEventFinished)

	log.Printf("Refresh mode=%s scheduled=%v finished=%v waivers=%v\n",
		mode, scheduledActive, game.CurrentEventFinished, game.WaiversProcessed)

	if *fastMode {
		if !st.Exists(fmt.Sprintf("league/%d/details.json", *leagueID)) {
			refreshLeagueDetails = true
		}
		if !st.Exists(fmt.Sprintf("league/%d/transactions.json", *leagueID)) {
			refreshTransactions = true
		}
		if !st.Exists(fmt.Sprintf("league/%d/trades.json", *leagueID)) {
			refreshTransactions = true
		}
		if game.WaiversProcessed || game.CurrentEventFinished {
			refreshTransactions = true
		}
		must(client.LeagueTransactions(*leagueID, refreshTransactions))
		must(client.LeagueTrades(*leagueID, refreshTransactions))
		must(client.LeagueDetails(*leagueID, refreshLeagueDetails))
		if *elementStatus {
			must(snapshotElementStatus(client, *leagueID, now))
		}
		if client.DisableWrite {
			log.Println("fast refresh complete (live mode)")
			return
		}
		if err := summary.BuildTransactionsSummary(st, derivedDir, *leagueID, game.CurrentEvent); err != nil {
			log.Printf("derive-transactions failed: %v", err)
		}
		if game.WaiversProcessed && game.NextEvent > game.CurrentEvent {
			if err := summary.BuildTransactionsSummary(st, derivedDir, *leagueID, game.NextEvent); err != nil {
				log.Printf("derive-next-transactions failed: %v", err)
			} else {
				log.Printf("derived transactions for GW %d\n", game.NextEvent)
			}
		}
		log.Println("fast refresh complete")
		return
	}

	must(client.BootstrapStatic(refreshBootstrap))
	// Availability history for the match model; never blocks the fetch, and
	// --live (no disk writes) skips it.
	if !*live {
		if rel, err := snapshotPlayerStatus(st, bootstrapFetchedAt(st, now)); err != nil {
			log.Printf("player status snapshot failed: %v", err)
		} else if rel != "" {
			log.Printf("archived player status: %s", rel)
		}
	}
	must(client.DraftChoices(*leagueID, refreshDraftChoices))
	must(client.LeagueTransactions(*leagueID, refreshTransactions))
	must(client.LeagueTrades(*leagueID, refreshTransactions))
	must(client.LeagueDetails(*leagueID, refreshLeagueDetails))
	if *elementStatus {
		must(snapshotElementStatus(client, *leagueID, now))
	}

	// Read league details from disk to get entry IDs.
	ldPath := fmt.Sprintf("league/%d/details.json", *leagueID)
	raw, err := st.ReadRaw(ldPath)
	must(err)

	var ld summary.LeagueDetails
	must(json.Unmarshal(raw, &ld))

	entryIDs := make([]int, 0, len(ld.LeagueEntries))
	for _, e := range ld.LeagueEntries {
		entryIDs = append(entryIDs, e.EntryID)
	}
	log.Printf("Found %d entry IDs\n", len(entryIDs))

	must(fetchEntryMeta(client, entryIDs, refreshLeagueDetails))

	minGW := *gwMin
	maxGW := *gwMax
	if maxGW == 0 {
		maxGW = game.CurrentEvent
	}
	if minGW == 0 {
		minGW = 1
	}

	settled, err := settledGWs(st, game.CurrentEvent, entryIDs)
	if err != nil {
		log.Printf("settled-GW check failed, refetching every GW in range: %v", err)
	}
	refreshSquads(pulse.NewClient(), st, maxGW, time.Now())
	plan := planGWFetches(client, entryIDs, minGW, maxGW, refreshLive, *refetchAll, settled, loadParticipation(st, *leagueID, entryIDs))
	logGWFetchPlan(plan, minGW, maxGW, *refetchAll)
	if err := runFetchTasks(plan.Tasks, *workers); err != nil {
		log.Fatalf("fetch failed: %v", err)
	}

	if *deriveDraft {
		if client.DisableWrite {
			log.Println("derive-draft skipped in live mode")
		} else {
			must(buildDraftLedger(st, derivedDir, *leagueID))
		}
	}

	if *deriveSnaps {
		if client.DisableWrite {
			log.Println("derive-snapshots skipped in live mode")
		} else {
			must(buildEntrySnapshots(st, derivedDir, *leagueID, entryIDs, minGW, maxGW))
		}
	}

	if *reconcileOn {
		if client.DisableWrite {
			log.Println("reconcile skipped in live mode")
		} else {
			must(buildReconcileReports(st, derivedDir, *leagueID, entryIDs, minGW, maxGW))
		}
	}

	if client.DisableWrite {
		log.Println("derive-points skipped in live mode")
	} else {
		must(buildPointsResults(st, derivedDir, *leagueID, entryIDs, minGW, maxGW))
	}

	if client.DisableWrite {
		log.Println("derive-summaries skipped in live mode")
	} else {
		horizons, err := summary.ParseHorizons(*summaryHorizons)
		must(err)
		riskLevels := summary.ParseRiskLevels(*summaryRisks)
		must(summary.BuildLeagueSummaries(st, derivedDir, *leagueID, ld, entryIDs, minGW, maxGW, horizons, riskLevels))
		if game.WaiversProcessed && game.NextEvent > game.CurrentEvent {
			if err := summary.BuildTransactionsSummary(st, derivedDir, *leagueID, game.NextEvent); err != nil {
				log.Printf("derive-next-transactions failed: %v", err)
			} else {
				log.Printf("derived transactions for GW %d\n", game.NextEvent)
			}
		}
	}

	log.Println("Done.")
}

// snapshotElementStatus fetches the league's element-status (ownership of
// every player: owner entry id or null = free agent) and archives a
// timestamped copy. Always forced — ownership is a live snapshot, and the
// timestamped history is what the drop-radar diffs into ownership events.
func snapshotElementStatus(client *fetch.Client, leagueID int, now time.Time) error {
	body, err := client.LeagueElementStatus(leagueID, true)
	if err != nil {
		return err
	}
	ts := now.UTC().Format("20060102T1504")
	return client.ArchiveElementStatus(leagueID, body, ts)
}

// fetchEntryMeta fetches each manager's public profile and per-GW history.
// Cheap (2 calls per entry) and useful for league_pulse / opponent context.
func fetchEntryMeta(client *fetch.Client, entryIDs []int, force bool) error {
	for _, entryID := range entryIDs {
		if err := client.EntryPublic(entryID, force); err != nil {
			return err
		}
		if err := client.EntryHistory(entryID, force); err != nil {
			return err
		}
	}
	return nil
}

// Scheduled refresh window:
// - Tuesday after 11:00am EST
// - Friday after 7:00pm EST
func isScheduledWindow(t time.Time) bool {
	switch t.Weekday() {
	case time.Tuesday:
		return t.Hour() > 11 || (t.Hour() == 11 && t.Minute() >= 0)
	case time.Friday:
		return t.Hour() > 19 || (t.Hour() == 19 && t.Minute() >= 0)
	default:
		return false
	}
}

func buildDraftLedger(st *store.JSONStore, derivedRoot string, leagueID int) error {
	raw, err := st.ReadRaw(fmt.Sprintf("draft/%d/choices.json", leagueID))
	if err != nil {
		return err
	}

	var resp ledger.DraftChoicesResponse
	if err := json.Unmarshal(raw, &resp); err != nil {
		return err
	}

	out := ledger.BuildDraftLedger(leagueID, resp.Choices)
	outPath := filepath.Join(derivedRoot, fmt.Sprintf("ledger/%d/event_0.json", leagueID))
	return ledger.WriteDraftLedger(outPath, out)
}

func buildEntrySnapshots(st *store.JSONStore, derivedRoot string, leagueID int, entryIDs []int, minGW int, maxGW int) error {
	for gw := minGW; gw <= maxGW; gw++ {
		for _, entryID := range entryIDs {
			raw, err := st.ReadRaw(fmt.Sprintf("entry/%d/gw/%d.json", entryID, gw))
			if err != nil {
				return err
			}

			var resp ledger.EntryEventRaw
			if err := json.Unmarshal(raw, &resp); err != nil {
				return err
			}

			snap := ledger.BuildEntrySnapshot(leagueID, entryID, gw, resp)
			outPath := filepath.Join(derivedRoot, fmt.Sprintf("snapshots/%d/entry/%d/gw/%d.json", leagueID, entryID, gw))
			if err := ledger.WriteEntrySnapshot(outPath, snap); err != nil {
				return err
			}
		}
	}
	return nil
}

// refreshSquads pulls official team sheets (pulselive) for fixtures around
// now into gw/<n>/squads.json. Best-effort: the FPL refresh never depends on
// the pulse feed being up.
func refreshSquads(c *pulse.Client, st *store.JSONStore, gw int, now time.Time) {
	res, err := pulse.RefreshSquads(c, st, gw, now)
	switch {
	case err != nil:
		log.Printf("team sheets (pulse) skipped: %v", err)
	case res.InWindow == 0:
		log.Printf("team sheets: no fixtures in team-sheet window, GW %d squads.json left untouched", gw)
	case res.WithLineups == 0:
		log.Printf("WARN team sheets: %d fixtures in window but no lineups published, GW %d", res.InWindow, gw)
	default:
		log.Printf("team sheets refreshed: GW %d (%d fixtures in window, %d with lineups)", gw, res.InWindow, res.WithLineups)
	}
}

type fetchTask struct {
	label string
	fn    func() error
}

// runFetchTasks runs tasks sequentially (workers <= 1) or on a worker pool,
// returning the first error.
func runFetchTasks(tasks []fetchTask, workers int) error {
	if workers <= 1 {
		for _, t := range tasks {
			if err := t.fn(); err != nil {
				return fmt.Errorf("%s: %w", t.label, err)
			}
		}
		return nil
	}
	workCh := make(chan fetchTask)
	errCh := make(chan error, len(tasks))
	var wg sync.WaitGroup
	for i := 0; i < workers; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for t := range workCh {
				if err := t.fn(); err != nil {
					errCh <- fmt.Errorf("%s: %w", t.label, err)
				}
			}
		}()
	}
	for _, t := range tasks {
		workCh <- t
	}
	close(workCh)
	wg.Wait()
	close(errCh)
	for err := range errCh {
		return err
	}
	return nil
}

func buildReconcileReports(st *store.JSONStore, derivedRoot string, leagueID int, entryIDs []int, minGW int, maxGW int) error {
	ledgerPath := filepath.Join(derivedRoot, fmt.Sprintf("ledger/%d/event_0.json", leagueID))
	ledgerRaw, err := os.ReadFile(ledgerPath)
	if err != nil {
		return err
	}

	var ledgerOut model.DraftLedger
	if err := json.Unmarshal(ledgerRaw, &ledgerOut); err != nil {
		return err
	}

	transactions, err := loadTransactions(st, leagueID)
	if err != nil {
		return err
	}

	trades, err := loadTrades(st, leagueID)
	if err != nil {
		return err
	}

	for gw := minGW; gw <= maxGW; gw++ {
		snapshots := make(map[int]*ledger.EntrySnapshot)
		for _, entryID := range entryIDs {
			snapPath := filepath.Join(derivedRoot, fmt.Sprintf("snapshots/%d/entry/%d/gw/%d.json", leagueID, entryID, gw))
			raw, err := os.ReadFile(snapPath)
			if err != nil {
				log.Printf("snapshot missing: %s", snapPath)
				continue
			}

			var snap ledger.EntrySnapshot
			if err := json.Unmarshal(raw, &snap); err != nil {
				log.Printf("snapshot parse error: %s (%v)", snapPath, err)
				continue
			}
			snapshots[entryID] = &snap
		}

		report := reconcile.BuildReport(leagueID, gw, &ledgerOut, transactions, trades, snapshots, entryIDs)
		outPath := filepath.Join(derivedRoot, fmt.Sprintf("reconcile/%d/gw/%d.json", leagueID, gw))
		if err := reconcile.WriteReport(outPath, report); err != nil {
			return err
		}
	}

	return nil
}

func loadTransactions(st *store.JSONStore, leagueID int) ([]reconcile.Transaction, error) {
	raw, err := st.ReadRaw(fmt.Sprintf("league/%d/transactions.json", leagueID))
	if err != nil {
		return nil, err
	}

	var resp reconcile.TransactionsResponse
	if err := json.Unmarshal(raw, &resp); err != nil {
		return nil, err
	}

	return resp.Transactions, nil
}

func loadTrades(st *store.JSONStore, leagueID int) ([]reconcile.Trade, error) {
	raw, err := st.ReadRaw(fmt.Sprintf("league/%d/trades.json", leagueID))
	if err != nil {
		return nil, err
	}

	var resp reconcile.TradesResponse
	if err := json.Unmarshal(raw, &resp); err != nil {
		return nil, err
	}

	return resp.Trades, nil
}

type bootstrapResponse struct {
	Elements []struct {
		ID          int `json:"id"`
		ElementType int `json:"element_type"`
	} `json:"elements"`
}

type liveResponse struct {
	Elements map[string]struct {
		Stats struct {
			Minutes     int `json:"minutes"`
			TotalPoints int `json:"total_points"`
		} `json:"stats"`
	} `json:"elements"`
}

func loadLiveStatsForPoints(st *store.JSONStore, gw int) (map[int]points.LiveStats, error) {
	raw, err := st.ReadRaw(fmt.Sprintf("gw/%d/live.json", gw))
	if err != nil {
		return nil, err
	}

	var resp liveResponse
	if err := json.Unmarshal(raw, &resp); err != nil {
		return nil, err
	}

	out := make(map[int]points.LiveStats, len(resp.Elements))
	for k, v := range resp.Elements {
		id, err := strconv.Atoi(k)
		if err != nil {
			continue
		}
		out[id] = points.LiveStats{
			Minutes:     v.Stats.Minutes,
			TotalPoints: v.Stats.TotalPoints,
		}
	}
	return out, nil
}

func buildPointsResults(st *store.JSONStore, derivedRoot string, leagueID int, entryIDs []int, minGW int, maxGW int) error {
	for gw := minGW; gw <= maxGW; gw++ {
		liveByElement, err := loadLiveStatsForPoints(st, gw)
		if err != nil {
			return err
		}

		for _, entryID := range entryIDs {
			snapPath := filepath.Join(derivedRoot, fmt.Sprintf("snapshots/%d/entry/%d/gw/%d.json", leagueID, entryID, gw))
			raw, err := os.ReadFile(snapPath)
			if err != nil {
				return err
			}

			var snap ledger.EntrySnapshot
			if err := json.Unmarshal(raw, &snap); err != nil {
				return err
			}

			result := points.BuildResult(leagueID, entryID, gw, &snap, liveByElement)
			outPath := filepath.Join(derivedRoot, fmt.Sprintf("points/%d/entry/%d/gw/%d.json", leagueID, entryID, gw))
			if err := points.WriteResult(outPath, result); err != nil {
				return err
			}
		}
	}

	return nil
}

func writeJSON(path string, v any) error {
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		return err
	}

	b, err := json.MarshalIndent(v, "", "  ")
	if err != nil {
		return err
	}

	b = append(b, '\n')
	return os.WriteFile(path, b, 0o644)
}

func must(err error) {
	if err != nil {
		if os.IsNotExist(err) {
			log.Fatal("missing cached data; run with --refresh=all or --refresh=scheduled during a refresh window")
		}
		log.Fatal(err)
	}
}
