"""Tests for predicted line-up snapshots and scoring. Synthetic data, no network."""

import json

from backend.ml import lineup_predictions as lp

BOOTSTRAP = {
    "teams": [{"id": 1, "name": "Arsenal", "short_name": "ARS"},
              {"id": 19, "name": "Spurs", "short_name": "TOT"},
              {"id": 18, "name": "Nott'm Forest", "short_name": "NFO"}],
    "elements": [
        {"id": 1, "web_name": "Raya", "first_name": "David", "second_name": "Raya Martín", "team": 1},
        {"id": 2, "web_name": "Saka", "first_name": "Bukayo", "second_name": "Saka", "team": 1},
        {"id": 3, "web_name": "J.Timber", "first_name": "Jurriën", "second_name": "Timber", "team": 1},
        {"id": 4, "web_name": "Gabriel", "first_name": "Gabriel", "second_name": "dos Santos Magalhães",
         "team": 1},
        {"id": 5, "web_name": "Gabriel J.", "first_name": "Gabriel", "second_name": "Jesus", "team": 1},
        {"id": 6, "web_name": "Maddison", "first_name": "James", "second_name": "Maddison", "team": 19},
        {"id": 7, "web_name": "Igor Jesus", "first_name": "Igor", "second_name": "Jesus Maciel", "team": 18},
    ],
}


def test_player_names_match_by_web_full_and_surname_with_accents():
    arsenal = [e for e in BOOTSTRAP["elements"] if e["team"] == 1]
    assert lp.match_player("Raya", arsenal) == 1
    assert lp.match_player("Bukayo Saka", arsenal) == 2
    assert lp.match_player("Jurrien Timber", arsenal) == 3            # accent dropped
    assert lp.match_player("TIMBER", arsenal) == 3
    assert lp.match_player("Gabriel", arsenal) == 4                   # exact web name wins


def test_outlet_spellings_that_ascii_folding_alone_misses():
    roster = [{"id": 10, "web_name": "Ødegaard", "first_name": "Martin", "second_name": "Ødegaard"},
              {"id": 11, "web_name": "Kadıoğlu", "first_name": "Ferdi", "second_name": "Kadıoğlu"},
              {"id": 12, "web_name": "Dasilva", "first_name": "Jay", "second_name": "Dasilva"},
              {"id": 13, "web_name": "Longstaff", "first_name": "Sean", "second_name": "Longstaff"},
              {"id": 14, "web_name": "Alysson", "first_name": "Alysson", "second_name": "Edward Franco"}]
    assert lp.match_player("Odegaard", roster) == 10
    assert lp.match_player("Kadioglu", roster) == 11
    assert lp.match_player("Jay da Silva", roster) == 12
    assert lp.match_player("Longstaff (Sean)", roster) == 13
    assert lp.match_player("Alysson Edward", roster) == 14


def test_ambiguous_or_unknown_names_are_not_guessed():
    arsenal = [e for e in BOOTSTRAP["elements"] if e["team"] == 1]
    assert lp.match_player("Jesus", arsenal) == 5                     # unique within Arsenal
    assert lp.match_player("Nobody", arsenal) is None
    assert lp.match_player("", arsenal) is None


def test_ingest_maps_clubs_and_keeps_unmatched_names():
    raw = {"gw": 15, "sources": [{
        "source": "Outlet A", "url": "https://example.test/xi", "fetched_utc": "2026-12-12T09:00Z",
        "clubs": {"Tottenham Hotspur": {"xi": ["Maddison", "Mystery Man"]},
                  "Nottingham Forest": {"xi": ["Igor Jesus"]},
                  "Atlantis FC": {"xi": ["X"]}}}]}
    snap = lp.ingest(raw, BOOTSTRAP)[0]
    assert snap["clubs"]["19"] == {"xi": [6], "unmatched": ["Mystery Man"], "listed": 2}
    assert snap["clubs"]["18"]["xi"] == [7]
    assert snap["unmatched_clubs"] == ["Atlantis FC"]


def test_scoring_counts_hits_and_skips_partial_or_missing_sheets():
    snapshot = {"source": "Outlet A", "gw": 15, "clubs": {
        "1": {"xi": [1, 2, 3], "unmatched": ["X"], "listed": 4},
        "19": {"xi": [6], "unmatched": [], "listed": 1},
        "18": {"xi": [7], "unmatched": [], "listed": 1}}}
    squads = {"fixtures": [
        {"sheets": {"ARS": {"xi": [1, 2, 4], "full": True}, "TOT": {"xi": [6], "full": False}}}]}
    rows = lp.score_snapshot(snapshot, squads, BOOTSTRAP)
    assert rows == [{"source": "Outlet A", "gw": 15, "club": "ARS", "predicted": 3, "hits": 2,
                     "unmatched": 1}]                    # TOT partial, NFO missing: not scored
    summary = lp.summarise(rows)
    assert summary["Outlet A"]["mean_hits"] == 2.0 and summary["Outlet A"]["mean_wrong"] == 9.0


def test_cli_ingest_then_score(tmp_path, capsys):
    raw_root = tmp_path / "raw" / "2026-27"
    (raw_root / "bootstrap").mkdir(parents=True)
    (raw_root / "bootstrap" / "bootstrap-static.json").write_text(json.dumps(BOOTSTRAP))
    raw = tmp_path / "raw_snapshot.json"
    raw.write_text(json.dumps({"sources": [{"source": "Outlet A", "clubs": {
        "Arsenal": {"xi": ["Raya", "Saka"]}}}]}))
    argv = ["--data-root", str(tmp_path)]
    assert lp.main(["ingest", "--gw", "15", "--raw", str(raw), *argv]) == 0
    stored = tmp_path / "derived" / "2026-27" / "predictions" / "gw15" / "outlet-a.json"
    assert json.loads(stored.read_text())["clubs"]["1"]["xi"] == [1, 2]
    assert lp.main(["score", *argv]) == 0                       # no team sheets yet: nothing scored
    (raw_root / "gw" / "15").mkdir(parents=True)
    (raw_root / "gw" / "15" / "squads.json").write_text(json.dumps(
        {"fixtures": [{"sheets": {"ARS": {"xi": [1, 3], "full": True}}}]}))
    assert lp.main(["score", *argv]) == 0
    assert "right/11   1.0" in capsys.readouterr().out          # Raya started, Saka did not


def test_a_contradicting_first_name_never_falls_back_to_the_surname():
    """Codex regression: "Matty Longstaff" matched Sean Longstaff."""
    roster = [{"id": 13, "web_name": "Longstaff", "first_name": "Sean", "second_name": "Longstaff"}]
    assert lp.match_player("Matty Longstaff", roster) is None
    assert lp.match_player("S Longstaff", roster) == 13            # an initial fits
    assert lp.match_player("Longstaff", roster) == 13


def test_ambiguity_stops_matching_instead_of_falling_through():
    """Codex regression: two web-name "King"s fell through to a weaker stage."""
    roster = [{"id": 1, "web_name": "King", "first_name": "Josh", "second_name": "King"},
              {"id": 2, "web_name": "King", "first_name": "Ollie", "second_name": "King Johnson"}]
    assert lp.match_player("King", roster) is None
    assert lp.match_player("Josh King", roster) == 1


def test_malformed_xis_are_rejected_not_scored():
    squad = [f"P{i}" for i in range(25)]
    raw = {"gw": 15, "sources": [{"source": "Outlet A", "clubs": {
        "Arsenal": {"xi": "Raya Saka"}, "Spurs": {"xi": squad}, "Nott'm Forest": {"xi": None}}}]}
    snap = lp.ingest(raw, BOOTSTRAP)[0]
    assert snap["invalid_clubs"] == ["Arsenal", "Spurs"]
    assert "1" not in snap["clubs"] and "19" not in snap["clubs"]
    assert snap["clubs"]["18"] == {"xi": [], "unmatched": [], "listed": 0}
    # Codex round 2: blank entries do not count toward the 11
    padded = {"gw": 15, "sources": [{"source": "B", "clubs": {
        "Arsenal": {"xi": ["Raya", "Saka", "", "  "] + [f"X{i}" for i in range(9)]}}}]}
    assert lp.ingest(padded, BOOTSTRAP)[0]["invalid_clubs"] == []


def test_double_gameweek_sheets_are_not_scored_and_legacy_full_sheets_are():
    """Codex regressions: a DGW's second sheet overwrote the first; sheets cached
    before the full flag (11 starters, no flag) were dropped."""
    eleven = list(range(100, 111))
    squads = {"fixtures": [{"sheets": {"ARS": {"xi": eleven}, "TOT": {"xi": eleven[:3]}}},
                           {"sheets": {"TOT": {"xi": eleven[3:], "full": True}}}]}
    actual = lp.actual_xis(squads)
    assert actual["ARS"]["full"] is True                     # 11 starters, no flag
    assert "TOT" not in actual                               # two fixtures: ambiguous


def test_first_name_plus_one_of_several_surnames_matches():
    """Regression: "Bruno Guimarães" (Arsenal, FPL second_name "Guimarães Rodriguez
    Moura", web "Bruno G.") was left unmatched and blamed on the page reader."""
    roster = [{"id": 452, "web_name": "Bruno G.", "first_name": "Bruno",
               "second_name": "Guimarães Rodriguez Moura"},
              {"id": 2, "web_name": "Saka", "first_name": "Bukayo", "second_name": "Saka"}]
    assert lp.match_player("Bruno Guimarães", roster) == 452
    assert lp.match_player("Bruno Moura", roster) == 452
    assert lp.match_player("Bruno Saka", roster) is None              # words split across players

