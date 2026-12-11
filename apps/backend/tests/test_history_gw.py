"""Tests for the historical per-GW panel ingest. Synthetic source rows, no network."""

import pandas as pd
import pytest

from backend.ml import history_gw as hg
from backend.ml.gameweeks import CANONICAL_COLUMNS


def _fixture_row(code, gw, team, opponent, *, season="2023-24", minutes=90, starts=1,
                 points=2, home=True, element=None, position="MID", xg=0.1):
    return {"season": season, "code": code, "gw": gw, "element": element or code,
            "position": position, "team": team, "opponent": opponent, "was_home": home,
            "minutes": minutes, "starts": starts, "total_points": points,
            "expected_goals": xg, "goals_scored": 0}


def test_single_fixture_maps_to_the_panel_schema():
    src = pd.DataFrame([_fixture_row(1, 1, "Arsenal", "Wolves", position="DEF"),
                        _fixture_row(2, 1, "Wolves", "Arsenal", starts=0, minutes=20, home=False)])
    panel = hg.season_panel(src, "2023-24")
    assert list(panel.columns) == CANONICAL_COLUMNS
    row = panel.set_index("code").loc[1]
    assert (row["team_id"], row["opponent_team"], row["element_type"]) == (1, 2, 2)  # Arsenal < Wolves
    assert bool(row["started"]) and bool(row["played"]) and bool(row["was_home"])
    sub = panel.set_index("code").loc[2]
    assert not bool(sub["started"]) and bool(sub["played"])


def test_double_gameweek_sums_and_nulls_opponent():
    src = pd.DataFrame([_fixture_row(1, 5, "Arsenal", "Wolves", points=6, xg=0.4),
                        _fixture_row(1, 5, "Arsenal", "Leeds", points=3, xg=0.2, home=False)])
    row = hg.season_panel(src, "2023-24").iloc[0]
    assert row["num_fixtures"] == 2 and row["minutes"] == 180 and row["total_points"] == 9
    assert row["expected_goals"] == pytest.approx(0.6)
    assert pd.isna(row["opponent_team"]) and pd.isna(row["was_home"])
    assert bool(row["started"])                          # starts 2 = started


def test_gameweeks_before_starts_were_published_are_left_out(caplog):
    """FPL reports starts 0 (not NaN) for 2022-23 GW1-15: not "nobody started"."""
    src = pd.DataFrame([_fixture_row(1, gw, "Arsenal", "Wolves", season="2022-23",
                                     starts=0 if gw < 3 else 1) for gw in (1, 2, 3, 4)])
    panel = hg.season_panel(src, "2022-23")
    assert sorted(panel["gw"]) == [3, 4]
    assert "no starts published for GW[1, 2]" in caplog.text


def test_unpublished_stats_stay_nan_not_zero():
    src = pd.DataFrame([_fixture_row(1, 1, "Arsenal", "Wolves", xg=None)])
    assert pd.isna(hg.season_panel(src, "2023-24").iloc[0]["expected_goals"])


def test_seasons_without_starts_need_an_explicit_flag():
    src = pd.DataFrame([_fixture_row(1, 1, "Arsenal", "Wolves", season="2019-20", starts=None)])
    with pytest.raises(hg.HistoryError, match="no FPL starts"):
        hg.season_panel(src, "2019-20")
    panel = hg.season_panel(src, "2019-20", allow_no_starts=True)
    assert panel["started"].isna().all()


def test_own_seasons_and_missing_seasons_are_refused():
    src = pd.DataFrame([_fixture_row(1, 1, "Arsenal", "Wolves")])
    with pytest.raises(hg.HistoryError, match="project's own fetcher"):
        hg.build_history(src, ["2023-24", "2025-26"])
    with pytest.raises(hg.HistoryError, match="no 2021-22 rows"):
        hg.build_history(src, ["2021-22"])


def test_cli_writes_beside_the_archive_and_never_over_it(tmp_path, monkeypatch, capsys):
    football = tmp_path / "football"
    (football / "fpl_gw").mkdir(parents=True)
    pd.DataFrame([_fixture_row(1, 1, "Arsenal", "Wolves")]).to_parquet(
        football / "fpl_gw" / "fpl_gameweeks.parquet")
    archive = tmp_path / "data" / "derived" / "ml" / "player_gameweeks.parquet"
    archive.parent.mkdir(parents=True)
    archive.write_bytes(b"untouched")
    monkeypatch.setenv("FOOTBALL_DATA_ROOT", str(football))
    assert hg.main(["--seasons", "2023-24", "--data-root", str(tmp_path / "data")]) == 0
    assert len(pd.read_parquet(archive.parent / hg.OUT_NAME)) == 1
    assert archive.read_bytes() == b"untouched"
    assert hg.main(["--seasons", "2023-24", "--football-root", str(tmp_path / "nope"),
                    "--data-root", str(tmp_path / "data")]) == 1
    assert "missing" in capsys.readouterr().out
