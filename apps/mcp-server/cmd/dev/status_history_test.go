package main

// Tests for the player-status archive. Fixtures in t.TempDir() — no live calls.

import (
	"os"
	"path/filepath"
	"sync"
	"testing"
	"time"

	"github.com/aatrey56/FPL-Draft-Agent/apps/mcp-server/internal/store"
)

func writeBootstrapElements(t *testing.T, st *store.JSONStore, elements string) {
	t.Helper()
	body := `{"events":{"current":1,"next":2,"data":[]},"elements":[` + elements + `]}`
	if err := st.WriteRaw("bootstrap/bootstrap-static.json", []byte(body), false); err != nil {
		t.Fatal(err)
	}
}

const (
	elemA    = `{"id":1,"code":10,"web_name":"A","status":"d","news":"Knock - 75% chance","news_added":"2026-12-10T12:00:00Z","chance_of_playing_next_round":75}`
	elemBFit = `{"id":2,"code":20,"web_name":"B","status":"a","news":"","news_added":null}`
	elemBInj = `{"id":2,"code":20,"web_name":"B","status":"i","news":"Hamstring","news_added":"2026-12-11T09:20:00Z"}`
)

// snap stamps the cached bootstrap as downloaded at “at“ (its mtime, which
// snapshotPlayerStatus reads) and takes a snapshot.
func snap(t *testing.T, st *store.JSONStore, at time.Time) string {
	t.Helper()
	if err := os.Chtimes(st.Path("bootstrap/bootstrap-static.json"), at, at); err != nil {
		t.Fatal(err)
	}
	rel, err := snapshotPlayerStatus(st)
	if err != nil {
		t.Fatal(err)
	}
	return rel
}

func TestStatusHistoryFullThenDeltasThenDailyFull(t *testing.T) {
	st := store.NewJSONStore(t.TempDir())
	t0 := time.Date(2026, 12, 11, 9, 0, 0, 0, time.UTC)
	writeBootstrapElements(t, st, elemBFit+","+elemA)

	if got := snap(t, st, t0); got != statusHistoryDir+"/20261211T090000.full.json" {
		t.Fatalf("first file = %q", got)
	}
	if got := snap(t, st, t0.Add(15*time.Minute)); got != "" {
		t.Fatalf("unchanged status wrote %q", got)
	}
	writeBootstrapElements(t, st, elemBInj+","+elemA)
	if got := snap(t, st, t0.Add(30*time.Minute)); got != statusHistoryDir+"/20261211T093000.json" {
		t.Fatalf("delta = %q", got)
	}
	delta, ok := readStatusFile(st, "20261211T093000.json")
	if !ok || delta.Full || len(delta.Elements) != 1 || delta.Elements[0].ID != 2 || delta.Elements[0].Status != "i" {
		t.Fatalf("delta should hold only the changed player: %+v", delta)
	}
	state, day, _, err := currentStatusState(st)
	if err != nil || day != "20261211" || state[2].Status != "i" || state[1].ChanceNext == nil || *state[1].ChanceNext != 75 {
		t.Fatalf("replayed state wrong: day=%s err=%v state=%+v", day, err, state)
	}
	// Next UTC day, nothing changed: still nothing written.
	if got := snap(t, st, t0.Add(24*time.Hour)); got != "" {
		t.Fatalf("unchanged next day wrote %q", got)
	}
	// Next UTC day with a change: a full snapshot, sorted by id.
	writeBootstrapElements(t, st, elemBFit+","+elemA)
	if got := snap(t, st, t0.Add(25*time.Hour)); got != statusHistoryDir+"/20261212T100000.full.json" {
		t.Fatalf("daily full = %q", got)
	}
	full, _ := readStatusFile(st, "20261212T100000.full.json")
	if !full.Full || len(full.Elements) != 2 || full.Elements[0].ID != 1 {
		t.Fatalf("full snapshot: %+v", full)
	}
}

func TestStatusHistoryEdgeCases(t *testing.T) {
	st := store.NewJSONStore(t.TempDir())
	now := time.Date(2026, 12, 11, 9, 0, 0, 0, time.UTC)
	if _, err := snapshotPlayerStatus(st); err == nil {
		t.Fatal("want an error without a bootstrap")
	}
	writeBootstrapElements(t, st, "")
	if got := snap(t, st, now); got != "" {
		t.Fatalf("empty elements wrote %q", got)
	}
	// A corrupt full snapshot is ignored: the next run writes a fresh full one.
	if err := st.WriteRaw(statusHistoryDir+"/20261211T080000.full.json", []byte("{truncated"), false); err != nil {
		t.Fatal(err)
	}
	writeBootstrapElements(t, st, elemA)
	if got := snap(t, st, now); got != statusHistoryDir+"/20261211T090000.full.json" {
		t.Fatalf("after a corrupt full snapshot = %q", got)
	}
	// A player leaving the bootstrap forces a full snapshot (deltas cannot delete).
	writeBootstrapElements(t, st, elemA+","+elemBFit)
	snap(t, st, now.Add(time.Minute))
	writeBootstrapElements(t, st, elemA)
	if got := snap(t, st, now.Add(2*time.Minute)); got != statusHistoryDir+"/20261211T090200.full.json" {
		t.Fatalf("removal = %q", got)
	}
	// One player leaves and another arrives in the same fetch: still a full snapshot.
	writeBootstrapElements(t, st, elemBFit)
	if got := snap(t, st, now.Add(3*time.Minute)); got != statusHistoryDir+"/20261211T090300.full.json" {
		t.Fatalf("swap = %q", got)
	}
	if err := st.WriteRaw("bootstrap/bootstrap-static.json", []byte("{nope"), false); err != nil {
		t.Fatal(err)
	}
	if _, err := snapshotPlayerStatus(st); err == nil {
		t.Fatal("want an error on a malformed bootstrap")
	}
	snapshots, _ := filepath.Glob(filepath.Join(st.Path(statusHistoryDir), "*.json"))
	if len(snapshots) != 5 {
		t.Fatalf("want 5 snapshot files, got %d", len(snapshots))
	}
}

func TestStatusHistorySameSecondRunsNeverOverwriteOrReorder(t *testing.T) {
	// Review regression: minute-precision names let two runs in one minute
	// overwrite a delta, and a full file sorted before an older same-minute delta.
	st := store.NewJSONStore(t.TempDir())
	t0 := time.Date(2026, 12, 11, 9, 0, 0, 0, time.UTC)
	writeBootstrapElements(t, st, elemA+","+elemBFit)
	snap(t, st, t0)
	writeBootstrapElements(t, st, elemA+","+elemBInj)
	first := snap(t, st, t0)                // same second as the full file
	writeBootstrapElements(t, st, elemBFit) // A leaves, B fit again: a full file
	second := snap(t, st, t0)
	if first != statusHistoryDir+"/20261211T090001.json" || second != statusHistoryDir+"/20261211T090002.full.json" {
		t.Fatalf("stamps not unique and increasing: %q, %q", first, second)
	}
	state, _, last, err := currentStatusState(st)
	if err != nil || last != "20261211T090002" || len(state) != 1 || state[2].Status != "a" {
		t.Fatalf("replay must end on the newest full file: last=%s state=%+v err=%v", last, state, err)
	}
	// A file already holding the next stamp (a concurrent run) is never clobbered.
	if err := writeExclusive(st.Path(statusHistoryDir+"/20261211T090002.json"), []byte("{}")); err == nil {
		t.Fatal("writeExclusive must refuse a stamp that is already taken")
	}
}

func TestStatusHistoryConcurrentFetchesWriteOnce(t *testing.T) {
	// Codex review regression: overlapping fetches each diffed against the
	// same stale history and published duplicate or stale files. Under the
	// lock, the first writes the change and the rest see it committed.
	st := store.NewJSONStore(t.TempDir())
	t0 := time.Date(2026, 12, 11, 9, 0, 0, 0, time.UTC)
	writeBootstrapElements(t, st, elemA+","+elemBFit)
	snap(t, st, t0)
	writeBootstrapElements(t, st, elemA+","+elemBInj)
	if err := os.Chtimes(st.Path("bootstrap/bootstrap-static.json"), t0.Add(time.Minute), t0.Add(time.Minute)); err != nil {
		t.Fatal(err)
	}
	var wg sync.WaitGroup
	written := make(chan string, 8)
	for i := 0; i < 8; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			rel, err := snapshotPlayerStatus(st)
			if err != nil {
				t.Error(err)
			}
			if rel != "" {
				written <- rel
			}
		}()
	}
	wg.Wait()
	close(written)
	var files []string
	for rel := range written {
		files = append(files, rel)
	}
	if len(files) != 1 || files[0] != statusHistoryDir+"/20261211T090100.json" {
		t.Fatalf("want exactly one delta, got %v", files)
	}
	state, _, _, err := currentStatusState(st)
	if err != nil || state[2].Status != "i" {
		t.Fatalf("replayed state: %+v err=%v", state, err)
	}
}
