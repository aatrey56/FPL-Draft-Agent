package main

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"log"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"syscall"
	"time"

	"github.com/aatrey56/FPL-Draft-Agent/apps/mcp-server/internal/store"
)

// statusHistoryDir holds the player-availability history. The bootstrap only
// ever carries today's status/news, so without this archive availability can
// never become a model feature: the match model's start chance underrates fit
// returners (0.69 actual vs 0.45 predicted) because its training rows cannot
// tell "injured" from "dropped".
//
// Layout, one file per change, named by a UTC second stamp that is unique and
// strictly increasing (a run whose stamp is not after the newest file's takes
// that stamp + 1s, and files are created exclusively, so overlapping or
// same-minute runs never overwrite or reorder each other):
//   - <YYYYMMDDTHHMMSS>.full.json — every element; written for the first change
//     of each UTC day, whenever no readable full snapshot exists, and when a
//     player leaves the bootstrap, so a reader never replays more than a day
//     of deltas;
//   - <YYYYMMDDTHHMMSS>.json — only the elements whose status fields changed
//     since the previous file.
//
// State at time T = the latest full snapshot at or before T, then every delta
// after it up to T applied in stamp order (an element in a delta replaces it).
const statusHistoryDir = "bootstrap/status_history"

const (
	fullSuffix  = ".full.json"
	stampLayout = "20060102T150405"
	stampLen    = len(stampLayout)
)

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
// when it changed since the last file (see statusHistoryDir). Returns the file
// written ("" when nothing changed or the bootstrap has no elements).
//
// The whole read-history / compare / write step runs under an exclusive
// cross-process lock (historyLock): overlapping fetches (matchday loop,
// autorefresh, a manual `make fetch`) then always diff against the committed
// history, so a stale delta, a shared stamp or a reordered full snapshot
// cannot happen. The snapshot is stamped with the bootstrap's own mtime, read
// from the same open file as its contents (readBootstrap).
func snapshotPlayerStatus(st *store.JSONStore) (string, error) {
	unlock, err := historyLock(st)
	if err != nil {
		return "", err
	}
	defer unlock()
	raw, fetched, err := readBootstrap(st)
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

	state, lastFullDay, lastStamp, err := currentStatusState(st)
	if err != nil {
		return "", err
	}
	at := fetched.UTC().Truncate(time.Second)
	if last, err := time.Parse(stampLayout, lastStamp); err == nil && !at.After(last) {
		at = last.Add(time.Second) // keep stamps strictly increasing
	}
	stamp := at.Format(stampLayout)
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
	body, err := json.Marshal(statusSnapshot{Fetched: fetched.UTC().Format(time.RFC3339), Full: full, Elements: changed})
	if err != nil {
		return "", err
	}
	// Another run may have taken this stamp since we listed: move on a second.
	for attempt := 0; attempt < 10; attempt++ {
		name := at.Format(stampLayout) + ".json"
		if full {
			name = at.Format(stampLayout) + fullSuffix
		}
		rel := fmt.Sprintf("%s/%s", statusHistoryDir, name)
		err := writeExclusive(st.Path(rel), body)
		if err == nil {
			return rel, nil
		}
		if !errors.Is(err, fs.ErrExist) {
			return "", err
		}
		at = at.Add(time.Second)
	}
	return "", fmt.Errorf("status history: no free stamp after %s", stamp)
}

// writeExclusive writes body to path atomically and only if no file with the
// same stamp exists yet (either kind): a temp file hard-linked into place, so
// a concurrent writer of the same name gets fs.ErrExist instead of clobbering.
func writeExclusive(path string, body []byte) error {
	dir := filepath.Dir(path)
	if err := os.MkdirAll(dir, 0o755); err != nil {
		return err
	}
	stamp := filepath.Base(path)[:stampLen]
	for _, sibling := range []string{stamp + ".json", stamp + fullSuffix} {
		if _, err := os.Stat(filepath.Join(dir, sibling)); err == nil {
			return fs.ErrExist
		}
	}
	tmp, err := os.CreateTemp(dir, ".status-*.tmp")
	if err != nil {
		return err
	}
	defer os.Remove(tmp.Name())
	if _, err := tmp.Write(body); err != nil {
		tmp.Close()
		return err
	}
	if err := tmp.Close(); err != nil {
		return err
	}
	return os.Link(tmp.Name(), path)
}

// readBootstrap returns the cached bootstrap's contents and its mtime (when it
// was downloaded), both from one open file: the fetcher replaces the file by
// atomic rename, so the handle sees one version and its matching timestamp.
func readBootstrap(st *store.JSONStore) ([]byte, time.Time, error) {
	f, err := os.Open(st.Path("bootstrap/bootstrap-static.json"))
	if err != nil {
		return nil, time.Time{}, err
	}
	defer f.Close()
	info, err := f.Stat()
	if err != nil {
		return nil, time.Time{}, err
	}
	raw, err := io.ReadAll(f)
	if err != nil {
		return nil, time.Time{}, err
	}
	return raw, info.ModTime(), nil
}

// historyLock takes an exclusive flock on status_history/.lock, blocking until
// any other fetch's snapshot finishes; the returned func releases it.
func historyLock(st *store.JSONStore) (func(), error) {
	dir := st.Path(statusHistoryDir)
	if err := os.MkdirAll(dir, 0o755); err != nil {
		return nil, err
	}
	f, err := os.OpenFile(filepath.Join(dir, ".lock"), os.O_CREATE|os.O_RDWR, 0o644)
	if err != nil {
		return nil, err
	}
	if err := syscall.Flock(int(f.Fd()), syscall.LOCK_EX); err != nil {
		f.Close()
		return nil, fmt.Errorf("status history lock: %w", err)
	}
	return func() {
		_ = syscall.Flock(int(f.Fd()), syscall.LOCK_UN)
		f.Close()
	}, nil
}

// currentStatusState replays the history: the latest readable full snapshot,
// then the deltas after it. Returns nil state when there is no readable full
// snapshot, the UTC day (YYYYMMDD) of the full snapshot used, and the newest
// file's stamp ("" when there are none).
func currentStatusState(st *store.JSONStore) (map[int]playerStatus, string, string, error) {
	entries, err := os.ReadDir(st.Path(statusHistoryDir))
	if errors.Is(err, fs.ErrNotExist) {
		return nil, "", "", nil
	}
	if err != nil {
		return nil, "", "", err
	}
	var names []string
	for _, e := range entries {
		if !e.IsDir() && strings.HasSuffix(e.Name(), ".json") && len(e.Name()) > stampLen {
			names = append(names, e.Name())
		}
	}
	// Stamps are unique, so ordering by stamp is chronological whatever the kind.
	sort.Slice(names, func(i, j int) bool { return names[i][:stampLen] < names[j][:stampLen] })
	lastStamp := ""
	if len(names) > 0 {
		lastStamp = names[len(names)-1][:stampLen]
	}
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
			delta, ok := readStatusFile(st, name)
			if !ok {
				log.Printf("status history: skipping unreadable delta %s", name)
				continue
			}
			for _, e := range delta.Elements {
				state[e.ID] = e
			}
		}
		return state, names[i][:8], lastStamp, nil
	}
	return nil, "", lastStamp, nil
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
