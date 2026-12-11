"""Tests for Phase A.2 per-gameweek panel (backend.ml.gameweeks).

No network: small in-memory bootstrap / live.json fixtures through the pure
parse/build functions. Covers the acceptance criteria in
``backend/ml/GAMEWEEK_INGEST_SPEC.md``.
"""

import json

import pandas as pd
import pytest

from backend.ml import gameweeks

# Two teams, three players: a GK on team 13 and a MID on team 1.
BOOTSTRAP = {
    "elements": [
        {"id": 430, "code": 223094, "element_type": 4, "team": 13},  # Haaland
        {"id": 5, "code": 900, "element_type": 3, "team": 1},         # a midfielder
    ],
    "teams": [
        {"id": 1, "name": "Arsenal", "short_name": "ARS"},
        {"id": 13, "name": "Man City", "short_name": "MCI"},
    ],
}


def _explain(fixture_id: int, minutes: int) -> list:
    """One explain entry: [stat_breakdown, fixture_id]."""
    return [[[{"stat": "minutes", "points": 2, "value": minutes}], fixture_id]]


def _maps():
    return gameweeks.build_id_maps(BOOTSTRAP)


def test_id_maps_to_permanent_code():
    """A live.json element id resolves to its permanent code."""
    live = {
        "fixtures": [{"id": 9, "team_h": 13, "team_a": 1}],
        "elements": {"430": {"stats": {"minutes": 90, "total_points": 13, "starts": 1},
                             "explain": _explain(9, 90)}},
    }
    rows = gameweeks.parse_gw_live(live, gw=1, season="2025-26", id_maps=_maps())
    assert len(rows) == 1
    assert rows[0]["code"] == 223094
    assert rows[0]["total_points"] == 13


def test_single_fixture_opponent_and_home():
    """A normal (1-fixture) GW derives opponent + was_home correctly."""
    live = {
        "fixtures": [{"id": 9, "team_h": 13, "team_a": 1}],  # City home vs Arsenal
        "elements": {"430": {"stats": {"minutes": 90, "starts": 1}, "explain": _explain(9, 90)}},
    }
    row = gameweeks.parse_gw_live(live, 1, "2025-26", _maps())[0]
    assert row["num_fixtures"] == 1
    assert row["was_home"] is True
    assert row["opponent_team"] == 1
    assert row["opponent_name"] == "Arsenal"
    assert row["played"] is True and row["started"] is True


def test_double_gameweek_nulls_opponent():
    """A DGW (2 fixtures) sums stats and leaves opponent / was_home null."""
    live = {
        "fixtures": [{"id": 9, "team_h": 13, "team_a": 1}, {"id": 10, "team_h": 2, "team_a": 13}],
        "elements": {"430": {"stats": {"minutes": 180},
                             "explain": _explain(9, 90) + _explain(10, 90)}},
    }
    row = gameweeks.parse_gw_live(live, 1, "2025-26", _maps())[0]
    assert row["num_fixtures"] == 2
    assert row["opponent_team"] is None
    assert row["was_home"] is None


def test_blank_gameweek_no_fixture():
    """A blank GW (0 fixtures, 0 minutes) is played=False, num_fixtures=0."""
    live = {
        "fixtures": [],
        "elements": {"5": {"stats": {"minutes": 0}, "explain": []}},
    }
    row = gameweeks.parse_gw_live(live, 30, "2025-26", _maps())[0]
    assert row["num_fixtures"] == 0
    assert row["played"] is False
    assert row["opponent_team"] is None


def test_no_duplicate_code_season_gw():
    """(code, season, gw) must be unique across the assembled frame."""
    live = {
        "fixtures": [{"id": 9, "team_h": 13, "team_a": 1}],
        "elements": {"430": {"stats": {"minutes": 90}, "explain": _explain(9, 90)}},
    }
    rows = (
        gameweeks.parse_gw_live(live, 1, "2025-26", _maps())
        + gameweeks.parse_gw_live(live, 2, "2025-26", _maps())
    )
    frame = gameweeks.build_dataframe(rows)
    assert len(frame) == 2
    assert not frame.duplicated(subset=["code", "season", "gw"]).any()


def test_unmappable_element_dropped():
    """An element id absent from the bootstrap (no code) is skipped."""
    live = {
        "fixtures": [{"id": 9, "team_h": 13, "team_a": 1}],
        "elements": {"9999": {"stats": {"minutes": 90}, "explain": _explain(9, 90)}},
    }
    rows = gameweeks.parse_gw_live(live, 1, "2025-26", _maps())
    assert rows == []


def test_guard_blocks_new_season_write_to_flat_archive(tmp_path):
    flat = tmp_path / "data/derived/ml/player_gameweeks.parquet"
    with pytest.raises(ValueError, match="archive"):
        gameweeks.guard_archive_write(flat, "2026-27", flat)


def test_guard_allows_archive_season_and_nested_path(tmp_path):
    flat = tmp_path / "data/derived/ml/player_gameweeks.parquet"
    gameweeks.guard_archive_write(flat, "2025-26", flat)
    nested = tmp_path / "data/derived/2026-27/ml/p.parquet"
    gameweeks.guard_archive_write(nested, "2026-27", flat)


def test_guard_blocks_case_variant_of_existing_archive(tmp_path):
    flat = tmp_path / "data/derived/ml/player_gameweeks.parquet"
    flat.parent.mkdir(parents=True)
    flat.write_bytes(b"x")
    variant = tmp_path / "DATA/derived/ml/Player_Gameweeks.parquet"
    if not variant.exists():  # case-sensitive filesystem: nothing to alias
        variant = flat
    with pytest.raises(ValueError, match="archive"):
        gameweeks.guard_archive_write(variant, "2026-27", flat)


def test_guard_blocks_case_variant_of_missing_archive(tmp_path):
    flat = tmp_path / "data/derived/ml/player_gameweeks.parquet"
    variant = tmp_path / "DATA/derived/ml/PLAYER_gameweeks.parquet"
    with pytest.raises(ValueError, match="archive"):
        gameweeks.guard_archive_write(variant, "2026-27", flat)


def _write_season(root, with_partial: bool):
    """Raw tree: GW1 finished, GW2 in progress (live.json optionally present)."""
    bootstrap = dict(BOOTSTRAP)
    bootstrap["events"] = {"current": 2, "next": 3, "data": [
        {"id": 1, "finished": True}, {"id": 2, "finished": False}]}
    (root / "bootstrap").mkdir(parents=True)
    (root / "bootstrap/bootstrap-static.json").write_text(json.dumps(bootstrap))
    live = {"elements": {"430": {"stats": {"minutes": 90}, "explain": _explain(1, 90)}}}
    for gw in (1, 2) if with_partial else (1,):
        (root / "gw" / str(gw)).mkdir(parents=True)
        (root / "gw" / str(gw) / "live.json").write_text(json.dumps(live))


def test_unfinished_gameweek_is_excluded_from_panel(tmp_path):
    """Regression: a partial in-progress GW must not enter the panel."""
    with_partial, clean = tmp_path / "a", tmp_path / "b"
    _write_season(with_partial, True)
    _write_season(clean, False)
    args = ("2026-27", 38)
    got = gameweeks.ingest_local(with_partial / "gw",
                                 with_partial / "bootstrap/bootstrap-static.json", *args)
    want = gameweeks.ingest_local(clean / "gw",
                                  clean / "bootstrap/bootstrap-static.json", *args)
    assert set(got["gw"]) == {1}
    pd.testing.assert_frame_equal(got, want)


def _write_gw2_fixtures(root, flags: list[tuple[bool, bool]]) -> None:
    """Give GW2's live.json fixtures with (finished_provisional, finished) flags."""
    path = root / "gw/2/live.json"
    live = json.loads(path.read_text())
    live["fixtures"] = [{"id": i, "finished_provisional": prov, "finished": done}
                        for i, (prov, done) in enumerate(flags)]
    path.write_text(json.dumps(live))


def test_gameweek_enters_the_panel_once_every_fixture_has_ended(tmp_path):
    """Regression (minutes lag): the bootstrap flags a GW finished a day or more
    after its last match, so an early next deadline ran a whole GW behind."""
    _write_season(tmp_path, True)
    _write_gw2_fixtures(tmp_path, [(True, True), (True, False)])
    got = gameweeks.ingest_local(tmp_path / "gw", tmp_path / "bootstrap/bootstrap-static.json",
                                 "2026-27", 38)
    assert set(got["gw"]) == {1, 2}


def test_one_fixture_still_in_play_keeps_the_gameweek_out(tmp_path):
    _write_season(tmp_path, True)
    _write_gw2_fixtures(tmp_path, [(True, True), (False, False)])
    bootstrap = json.loads((tmp_path / "bootstrap/bootstrap-static.json").read_text())
    assert gameweeks.finished_gameweeks(bootstrap, tmp_path / "gw") == {1}
    _write_gw2_fixtures(tmp_path, [])                         # no fixtures listed: not over
    assert gameweeks.finished_gameweeks(bootstrap, tmp_path / "gw") == {1}


@pytest.mark.parametrize("content", ["{truncated", "[1, 2]", '{"fixtures": [1, 2]}'])
def test_malformed_live_json_is_not_finished_and_does_not_crash(tmp_path, caplog, content):
    _write_season(tmp_path, True)
    (tmp_path / "gw/2/live.json").write_text(content)
    bootstrap = json.loads((tmp_path / "bootstrap/bootstrap-static.json").read_text())
    assert gameweeks.finished_gameweeks(bootstrap, tmp_path / "gw") == {1}


def test_provisional_until_fpl_confirms(tmp_path):
    """A played-out GW is provisional until its bonus is confirmed (every
    fixture ``finished``) or the bootstrap flags it; then the label clears."""
    _write_season(tmp_path, True)
    bootstrap = json.loads((tmp_path / "bootstrap/bootstrap-static.json").read_text())
    _write_gw2_fixtures(tmp_path, [(True, True), (True, False)])
    report = gameweeks.provisional_report(bootstrap, tmp_path / "gw")
    assert report["provisional_gws"] == [2] and report["provisional_note"].startswith("GW2 provisional")
    _write_gw2_fixtures(tmp_path, [(True, True), (True, True)])         # bonus confirmed
    assert gameweeks.provisional_report(bootstrap, tmp_path / "gw") == {
        "provisional_gws": [], "provisional_note": None}
    _write_gw2_fixtures(tmp_path, [(True, False)])
    bootstrap["events"]["data"][1]["finished"] = True                    # bootstrap flag wins
    assert gameweeks.provisional_gameweeks(bootstrap, tmp_path / "gw") == []


def test_a_gameweek_still_in_play_is_not_provisional(tmp_path):
    _write_season(tmp_path, True)
    _write_gw2_fixtures(tmp_path, [(True, True), (False, False)])
    bootstrap = json.loads((tmp_path / "bootstrap/bootstrap-static.json").read_text())
    assert gameweeks.provisional_gameweeks(bootstrap, tmp_path / "gw") == []


def test_a_partial_payload_missing_a_scheduled_fixture_never_counts(tmp_path):
    """Codex regression: live.json holding only the finished fixture of two
    must not declare the GW over while the bootstrap still schedules both."""
    _write_season(tmp_path, True)
    _write_gw2_fixtures(tmp_path, [(True, True)])                    # fixture id 0 only
    bootstrap = json.loads((tmp_path / "bootstrap/bootstrap-static.json").read_text())
    bootstrap["fixtures"] = {"2": [{"id": 0}, {"id": 1}]}
    assert gameweeks.finished_gameweeks(bootstrap, tmp_path / "gw") == {1}
    _write_gw2_fixtures(tmp_path, [(True, True), (True, False)])     # ids 0 and 1, both over
    assert gameweeks.finished_gameweeks(bootstrap, tmp_path / "gw") == {1, 2}


@pytest.mark.parametrize("live", [{"fixtures": True}, {"fixtures": [{"finished_provisional": "true"}]},
                                  {"fixtures": [{"finished_provisional": "false"}]}])
def test_wrongly_typed_fixtures_are_not_finished_and_do_not_crash(tmp_path, live):
    """Codex regression: non-list fixtures crashed; a string flag counted as true."""
    _write_season(tmp_path, True)
    (tmp_path / "gw/2/live.json").write_text(json.dumps(live))
    bootstrap = json.loads((tmp_path / "bootstrap/bootstrap-static.json").read_text())
    assert gameweeks.finished_gameweeks(bootstrap, tmp_path / "gw") == {1}
    assert gameweeks.provisional_gameweeks(bootstrap, tmp_path / "gw") == []


def test_without_a_gw_root_only_the_bootstrap_flag_counts(tmp_path):
    _write_season(tmp_path, True)
    _write_gw2_fixtures(tmp_path, [(True, True)])
    bootstrap = json.loads((tmp_path / "bootstrap/bootstrap-static.json").read_text())
    assert gameweeks.finished_gameweeks(bootstrap) == {1}
    assert gameweeks.finished_gameweeks(bootstrap, tmp_path / "gw") == {1, 2}


def test_main_calls_guard_and_defaults_to_nested_paths(tmp_path, monkeypatch):
    monkeypatch.setattr(gameweeks, "_repo_root", lambda: tmp_path)
    flat = tmp_path / "data/derived/ml/player_gameweeks.parquet"
    with pytest.raises(ValueError, match="archive"):
        gameweeks.main(["--season", "2026-27", "--out", str(flat)])
    _write_season(tmp_path / "data/raw/2026-27", False)
    assert gameweeks.main(["--season", "2026-27"]) == 0
    assert (tmp_path / "data/derived/2026-27/ml/player_gameweeks.parquet").exists()
    assert not flat.exists()


def test_no_finished_gameweek_writes_empty_panel_and_exits_zero(tmp_path, monkeypatch):
    """Regression: pre-GW1 (live.json present, nothing finished) must not crash."""
    monkeypatch.setattr(gameweeks, "_repo_root", lambda: tmp_path)
    root = tmp_path / "data/raw/2026-27"
    _write_season(root, False)
    bootstrap = json.loads((root / "bootstrap/bootstrap-static.json").read_text())
    bootstrap["events"]["data"] = [{"id": 1, "finished": False}]
    (root / "bootstrap/bootstrap-static.json").write_text(json.dumps(bootstrap))
    assert gameweeks.main(["--season", "2026-27"]) == 0
    panel = pd.read_parquet(tmp_path / "data/derived/2026-27/ml/player_gameweeks.parquet")
    assert panel.empty
    assert list(panel.columns) == gameweeks.CANONICAL_COLUMNS


def test_summarize_empty_frame():
    summary = gameweeks.summarize(gameweeks.build_dataframe([]))
    assert summary["rows"] == 0 and summary["pct_played"] is None
