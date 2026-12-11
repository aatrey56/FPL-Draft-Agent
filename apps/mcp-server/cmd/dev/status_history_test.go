package main

// Tests for the player-status archive. Fixtures in t.TempDir() — no live calls.

import (
	"os"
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

func snap(t *testing.T, st *store.JSONStore, at time.Time) string {
	t.Helper()
	rel, err := snapshotPlayerStatus(st, at)
	if err != nil {
		t.Fatal(err)
	}
	return rel
}

func TestStatusHistoryFullThenDeltasThenDailyFull(t *testing.T) {
	st := store.NewJSONStore(t.TempDir())
	t0 := time.Date(2026, 12, 11, 9, 0, 0, 0, time.UTC)
	writeBootstrapElements(t, st, elemBFit+","+elemA)

	if got := snap(t, st, t0); got != statusHistoryDir+"/20261211T0900.full.json" {
		t.Fatalf("first file = %q", got)
	}
	if got := snap(t, st, t0.Add(15*time.Minute)); got != "" {
		t.Fatalf("unchanged status wrote %q", got)
	}
	writeBootstrapElements(t, st, elemBInj+","+elemA)
	if got := snap(t, st, t0.Add(30*time.Minute)); got != statusHistoryDir+"/20261211T0930.json" {
		t.Fatalf("delta = %q", got)
	}
	delta, ok := readStatusFile(st, "20261211T0930.json")
	if !ok || delta.Full || len(delta.Elements) != 1 || delta.Elements[0].ID != 2 || delta.Elements[0].Status != "i" {
		t.Fatalf("delta should hold only the changed player: %+v", delta)
	}
	state, day, err := currentStatusState(st)
	if err != nil || day != "20261211" || state[2].Status != "i" || state[1].ChanceNext == nil || *state[1].ChanceNext != 75 {
		t.Fatalf("replayed state wrong: day=%s err=%v state=%+v", day, err, state)
	}
	// Next UTC day, nothing changed: still nothing written.
	if got := snap(t, st, t0.Add(24*time.Hour)); got != "" {
		t.Fatalf("unchanged next day wrote %q", got)
	}
	// Next UTC day with a change: a full snapshot, sorted by id.
	writeBootstrapElements(t, st, elemBFit+","+elemA)
	if got := snap(t, st, t0.Add(25*time.Hour)); got != statusHistoryDir+"/20261212T1000.full.json" {
		t.Fatalf("daily full = %q", got)
	}
	full, _ := readStatusFile(st, "20261212T1000.full.json")
	if !full.Full || len(full.Elements) != 2 || full.Elements[0].ID != 1 {
		t.Fatalf("full snapshot: %+v", full)
	}
}

func TestStatusHistoryEdgeCases(t *testing.T) {
	st := store.NewJSONStore(t.TempDir())
	now := time.Date(2026, 12, 11, 9, 0, 0, 0, time.UTC)
	if _, err := snapshotPlayerStatus(st, now); err == nil {
		t.Fatal("want an error without a bootstrap")
	}
	writeBootstrapElements(t, st, "")
	if got := snap(t, st, now); got != "" {
		t.Fatalf("empty elements wrote %q", got)
	}
	// A corrupt full snapshot is ignored: the next run writes a fresh full one.
	if err := st.WriteRaw(statusHistoryDir+"/20261211T0800.full.json", []byte("{truncated"), false); err != nil {
		t.Fatal(err)
	}
	writeBootstrapElements(t, st, elemA)
	if got := snap(t, st, now); got != statusHistoryDir+"/20261211T0900.full.json" {
		t.Fatalf("after a corrupt full snapshot = %q", got)
	}
	// A player leaving the bootstrap forces a full snapshot (deltas cannot delete).
	writeBootstrapElements(t, st, elemA+","+elemBFit)
	snap(t, st, now.Add(time.Minute))
	writeBootstrapElements(t, st, elemA)
	if got := snap(t, st, now.Add(2*time.Minute)); got != statusHistoryDir+"/20261211T0902.full.json" {
		t.Fatalf("removal = %q", got)
	}
	// One player leaves and another arrives in the same fetch: still a full snapshot.
	writeBootstrapElements(t, st, elemBFit)
	if got := snap(t, st, now.Add(3*time.Minute)); got != statusHistoryDir+"/20261211T0903.full.json" {
		t.Fatalf("swap = %q", got)
	}
	if err := st.WriteRaw("bootstrap/bootstrap-static.json", []byte("{nope"), false); err != nil {
		t.Fatal(err)
	}
	if _, err := snapshotPlayerStatus(st, now.Add(time.Hour)); err == nil {
		t.Fatal("want an error on a malformed bootstrap")
	}
	if entries, _ := os.ReadDir(st.Path(statusHistoryDir)); len(entries) != 5 {
		t.Fatalf("want 5 files, got %d", len(entries))
	}
}
