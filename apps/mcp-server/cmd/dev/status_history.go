package main

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"io/fs"
	"os"
	"sort"
	"strings"
	"time"

	"github.com/aatrey56/FPL-Draft-Agent/apps/mcp-server/internal/store"
)

// statusHistoryDir holds the player-availability history. The bootstrap only
// ever carries today's status/news, so without this archive availability can
// never become a model feature: the match model's start chance underrates fit
// returners (0.69 actual vs 0.45 predicted) because its training rows cannot
// tell "injured" from "dropped".
//
// Layout, one file per change, named by UTC minute:
//   - <YYYYMMDDTHHMM>.full.json — every element; written for the first change
//     of each UTC day (and whenever no readable full snapshot exists), so a
//     reader never replays more than a day of deltas;
//   - <YYYYMMDDTHHMM>.json — only the elements whose status fields changed
//     since the previous file.
//
// State at time T = the latest full snapshot at or before T, then every delta
// after it up to T applied in name order (an element in a delta replaces it).
const statusHistoryDir = "bootstrap/status_history"

const fullSuffix = ".full.json"

// playerStatus is the availability slice of one bootstrap element.
type playerStatus struct {
	ID         int     `json:"id"`
	Code       int     `json:"code"`
	Status     string  `json:"status"`
	News       string  `json:"news"`
	NewsAdded  *string `json:"news_added"`
	ChanceNext *int    `json:"chance_of_playing_next_round"`
	ChanceThis *int    `json:"chance_of_playing_this_round"`
}

// statusSnapshot is one archived file.
type statusSnapshot struct {
	Fetched  string         `json:"fetched"`
	Full     bool           `json:"full"`
	Elements []playerStatus `json:"elements"`
}

// snapshotPlayerStatus archives the cached bootstrap's per-player status
// when it changed since the last file (see statusHistoryDir). Returns the
// file written ("" when nothing changed or the bootstrap has no elements).
func snapshotPlayerStatus(st *store.JSONStore, now time.Time) (string, error) {
	raw, err := st.ReadRaw("bootstrap/bootstrap-static.json")
	if err != nil {
		return "", err
	}
	var boot struct {
		Elements []playerStatus `json:"elements"`
	}
	if err := json.Unmarshal(raw, &boot); err != nil {
		return "", fmt.Errorf("bootstrap-static.json: %w", err)
	}
	if len(boot.Elements) == 0 {
		return "", nil
	}
	sort.Slice(boot.Elements, func(i, j int) bool { return boot.Elements[i].ID < boot.Elements[j].ID })

	state, lastFullDay, err := currentStatusState(st)
	if err != nil {
		return "", err
	}
	stamp := now.UTC().Format("20060102T1504")
	removed := anyRemoved(state, boot.Elements) // a delta cannot delete an element
	full := state == nil || lastFullDay != stamp[:8] || removed
	changed := boot.Elements
	if !full {
		changed = nil
		for _, e := range boot.Elements {
			if !sameStatus(state[e.ID], e) {
				changed = append(changed, e)
			}
		}
		if len(changed) == 0 {
			return "", nil
		}
	} else if state != nil && !removed && !anyChanged(state, boot.Elements) {
		return "", nil // a new day, but nothing changed: no need for a full file yet
	}
	name := stamp + ".json"
	if full {
		name = stamp + fullSuffix
	}
	body, err := json.Marshal(statusSnapshot{Fetched: now.UTC().Format(time.RFC3339), Full: full, Elements: changed})
	if err != nil {
		return "", err
	}
	rel := fmt.Sprintf("%s/%s", statusHistoryDir, name)
	if err := st.WriteRaw(rel, body, false); err != nil {
		return "", err
	}
	return rel, nil
}

// currentStatusState replays the history: the latest readable full snapshot,
// then the deltas after it. Returns nil state when there is no readable full
// snapshot, and the UTC day (YYYYMMDD) of the full snapshot used.
func currentStatusState(st *store.JSONStore) (map[int]playerStatus, string, error) {
	entries, err := os.ReadDir(st.Path(statusHistoryDir))
	if errors.Is(err, fs.ErrNotExist) {
		return nil, "", nil
	}
	if err != nil {
		return nil, "", err
	}
	var names []string
	for _, e := range entries {
		if !e.IsDir() && strings.HasSuffix(e.Name(), ".json") {
			names = append(names, e.Name())
		}
	}
	sort.Strings(names) // UTC minute stamps sort chronologically
	for i := len(names) - 1; i >= 0; i-- {
		if !strings.HasSuffix(names[i], fullSuffix) {
			continue
		}
		base, ok := readStatusFile(st, names[i])
		if !ok {
			continue // corrupt full snapshot: fall back to an older one
		}
		state := make(map[int]playerStatus, len(base.Elements))
		for _, e := range base.Elements {
			state[e.ID] = e
		}
		for _, name := range names[i+1:] {
			if delta, ok := readStatusFile(st, name); ok {
				for _, e := range delta.Elements {
					state[e.ID] = e
				}
			}
		}
		return state, names[i][:8], nil
	}
	return nil, "", nil
}

func readStatusFile(st *store.JSONStore, name string) (statusSnapshot, bool) {
	var snap statusSnapshot
	raw, err := st.ReadRaw(fmt.Sprintf("%s/%s", statusHistoryDir, name))
	if err != nil || json.Unmarshal(raw, &snap) != nil {
		return statusSnapshot{}, false
	}
	return snap, true
}

func sameStatus(a, b playerStatus) bool {
	ja, _ := json.Marshal(a)
	jb, _ := json.Marshal(b)
	return bytes.Equal(ja, jb)
}

// anyRemoved reports whether an element in state is missing from elements.
func anyRemoved(state map[int]playerStatus, elements []playerStatus) bool {
	present := make(map[int]bool, len(elements))
	for _, e := range elements {
		present[e.ID] = true
	}
	for id := range state {
		if !present[id] {
			return true
		}
	}
	return false
}

func anyChanged(state map[int]playerStatus, elements []playerStatus) bool {
	for _, e := range elements {
		if !sameStatus(state[e.ID], e) {
			return true
		}
	}
	return false
}
