"""Tests for the M1-M3 calibration metrics. Synthetic panels in tmp_path, no network."""

import json

import pandas as pd
import pytest

from backend.ml import calibration as cal
from backend.ml import trackrecord as tr

SEASON = "2026-27"
GKP, DEF, MID = 1, 2, 3


def _panel(minutes: dict[int, list[float]], points: dict[int, list[float]] | None = None,
           element_type: dict[int, int] | None = None) -> pd.DataFrame:
    """Season panel rows: ``minutes[code][gw-1]``; points default to minutes / 30."""
    rows = []
    for code, series in minutes.items():
        for gw, mins in enumerate(series, start=1):
            pts = points[code][gw - 1] if points else mins / 30
            rows.append({"code": code, "season": SEASON, "gw": gw, "minutes": mins,
                         "started": mins >= 60, "total_points": pts,
                         "element_type": (element_type or {}).get(code, MID)})
    frame = pd.DataFrame(rows)
    frame["started"] = frame["started"].astype("boolean")
    frame["minutes"] = frame["minutes"].astype("Float64")    # nullable, as in the real panel
    return frame


def _forecast(gw: int, rows: list[dict], panel_max_gw: int | None = None) -> pd.DataFrame:
    """An xp_gw<N> frame: each row needs code; defaults fill the rest."""
    frame = pd.DataFrame([{"xp": 2.0, "p_start": 0.5, "xp_started": 4.0, "xp_ceiling": 5.0,
                           "element_type": MID, **row} for row in rows])
    frame["gw"] = gw
    frame["panel_max_gw"] = gw - 1 if panel_max_gw is None else panel_max_gw
    return frame


def test_load_forecasts_keeps_only_outcome_free_files(tmp_path, caplog):
    _forecast(7, [{"code": 1}]).to_parquet(tmp_path / "xp_gw7.parquet")
    _forecast(8, [{"code": 1}], panel_max_gw=8).to_parquet(tmp_path / "xp_gw8.parquet")
    _forecast(9, [{"code": 1}]).drop(columns="panel_max_gw").to_parquet(tmp_path / "xp_gw9.parquet")
    _forecast(5, [{"code": 1}]).to_parquet(tmp_path / "xp_gw10.parquet")     # mis-named
    loaded = cal.load_forecasts(tmp_path)
    assert loaded["gw"].tolist() == [7]
    assert "trained on GW8 itself" in caplog.text
    assert "xp_gw9.parquet lacks ['panel_max_gw']" in caplog.text
    assert "does not forecast GW10" in caplog.text


def test_load_forecasts_empty_dir_gives_empty_frame(tmp_path):
    loaded = cal.load_forecasts(tmp_path)
    assert loaded.empty and list(loaded.columns) == cal.FORECAST_COLUMNS


def test_matchday_squads_map_ids_to_codes_and_skip_missing(tmp_path):
    (tmp_path / "7").mkdir()
    (tmp_path / "7/squads.json").write_text(json.dumps({"fixtures": [
        {"sheets": {"AAA": {"xi": [11], "bench": [12]}, "BBB": {"xi": [99]}}},
        {"sheets": None}]}))
    (tmp_path / "8").mkdir()                                    # no squads file
    squads = cal.load_matchday_squads(tmp_path, {11: 1, 12: 2})
    assert squads == {7: {1, 2}}                                 # 99 is unknown


def test_cohorts_returner_nailed_other_and_goalkeepers_excluded():
    minutes = {
        1: [90, 90, 90, 90, 90, 0],      # returner at GW7: established, then a 0
        2: [90] * 6,                      # nailed
        3: [10] * 6,                      # other
        4: [90] * 6,                      # goalkeeper: never scored
    }
    panel = _panel({c: m + [90] for c, m in minutes.items()}, element_type={4: GKP})
    forecasts = _forecast(7, [{"code": 1, "p_start": 0.4}, {"code": 2, "p_start": 0.9},
                              {"code": 3, "p_start": 0.1},
                              {"code": 4, "element_type": GKP}])
    rows = cal.returner_rows(forecasts, cal.season_outcomes(panel, SEASON), {7: {1, 2}})
    assert dict(zip(rows["code"], rows["cohort"])) == {1: "returner", 2: "nailed", 3: "other"}
    assert dict(zip(rows["code"], rows["in_squad"])) == {1: True, 2: True, 3: False}
    table = {(r["scope"], r["cohort"]): r for r in cal.returner_calibration(rows)}
    assert table[("all", "returner")]["pred_start"] == 0.4
    assert table[("all", "returner")]["actual_start"] == 1.0
    assert table[("in_squad", "other")]["n"] == 0
    assert table[("in_squad", "other")]["pred_start"] is None


def _with_fixtures(panel: pd.DataFrame, fixtures: dict[tuple[int, int], int]) -> pd.DataFrame:
    """Set ``num_fixtures`` per (code, gw); 1 everywhere else."""
    panel = panel.assign(num_fixtures=1)
    for (code, gw), count in fixtures.items():
        panel.loc[(panel["code"] == code) & (panel["gw"] == gw), "num_fixtures"] = count
    return panel


def test_blank_gameweek_does_not_make_a_regular_a_returner():
    """Review regression: a 0 in a blank GW is the schedule, not the player."""
    panel = _with_fixtures(_panel({1: [90, 90, 90, 90, 90, 0, 90]}), {(1, 6): 0})
    rows = cal.returner_rows(_forecast(7, [{"code": 1}]), cal.season_outcomes(panel, SEASON), {})
    assert rows["cohort"].tolist() == ["nailed"]


def test_double_gameweek_minutes_count_per_fixture():
    # 180 in a DGW is 90 a game: GW1-3 average 30 per game, not the inflated 60 -> returner
    panel = _with_fixtures(_panel({1: [0, 180, 0, 90, 90, 0, 90]}), {(1, 2): 2})
    rows = cal.returner_rows(_forecast(7, [{"code": 1}]), cal.season_outcomes(panel, SEASON), {})
    assert rows["cohort"].tolist() == ["other"]                 # established mean 30 < 60


def test_mostly_blank_windows_leave_the_player_unclassified():
    panel = _with_fixtures(_panel({1: [90] * 7}), {(1, 1): 0, (1, 2): 0})
    rows = cal.returner_rows(_forecast(7, [{"code": 1}]), cal.season_outcomes(panel, SEASON), {})
    assert rows.empty                                           # 1 established GW left


def test_early_gameweeks_without_an_established_window_are_skipped():
    panel = _panel({1: [90] * 6})
    # GW6's established window is GW1-2: fewer than MIN_PRIOR_GWS.
    rows = cal.returner_rows(_forecast(6, [{"code": 1}]), cal.season_outcomes(panel, SEASON), {})
    assert rows.empty


def test_unfinished_gameweek_is_not_scored_and_missing_rows_count_as_zero():
    panel = _panel({1: [90] * 6, 2: [90] * 7})
    # GW8 is not in the panel yet; player 1 has no GW7 row at all (0 minutes).
    forecasts = pd.concat([_forecast(7, [{"code": 1}]), _forecast(8, [{"code": 2}])])
    rows = cal.returner_rows(forecasts, cal.season_outcomes(panel, SEASON), {})
    assert rows["gw"].tolist() == [7]
    assert rows["started"].tolist() == [False] and rows["points"].tolist() == [0.0]
    assert pd.isna(rows["in_squad"].iloc[0])                     # no squads file: unknown


def _shrinkage_world(model_is_right: bool) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Ten starters with stable but different scoring levels, GW1-9."""
    minutes, points, frames = {}, {}, []
    for code in range(1, 11):
        minutes[code] = [90] * 9
        points[code] = [float(code)] * 8 + [float(code) if not model_is_right else 5.0]
    panel = _panel(minutes, points)
    model = {code: 5.0 if model_is_right else 3.0 for code in range(1, 11)}
    frames.append(_forecast(9, [{"code": c, "xp_started": model[c]} for c in model]))
    return panel, pd.concat(frames)


@pytest.mark.parametrize("model_is_right, weight", [(True, 0.0), (False, 1.0)])
def test_shrinkage_blend_weight_follows_the_better_predictor(model_is_right, weight):
    panel, forecasts = _shrinkage_world(model_is_right)
    rows = cal.shrinkage_rows(forecasts, cal.season_outcomes(panel, SEASON))
    summary = cal.shrinkage_summary(rows)
    assert summary["n"] == 10 and summary["gws"] == [9]
    assert summary["best_weight"] == weight
    assert isinstance(summary["best_weight"], float)             # JSON-safe, not np.float64


def test_shrinkage_ignores_gameweeks_before_the_first_scored_gw_and_thin_history():
    panel = _panel({1: [90] * 7, 2: [90, 0, 0, 0, 0, 0, 0, 90]})
    forecasts = pd.concat([_forecast(7, [{"code": 1}]), _forecast(8, [{"code": 2}])])
    rows = cal.shrinkage_rows(forecasts, cal.season_outcomes(panel, SEASON))
    assert rows.empty                    # GW7 < SHRINKAGE_FIRST_GW; player 2 has 1 prior start
    assert cal.shrinkage_summary(rows)["best_weight"] is None


def test_ceiling_exceed_rate_and_bins():
    panel = _panel({c: [90] * 7 for c in range(1, 11)},
                   {c: [0.0] * 6 + [float(c)] for c in range(1, 11)})
    forecasts = _forecast(7, [{"code": c, "xp": float(c), "xp_ceiling": float(c) + 0.5}
                              for c in range(1, 11)])
    forecasts.loc[forecasts["code"] == 10, "xp_ceiling"] = 9.0  # 10 points beat a 9.0 ceiling
    result = cal.ceiling_calibration(forecasts, cal.season_outcomes(panel, SEASON))
    assert result["n"] == 10 and result["exceed_rate"] == 0.1
    assert [b["n"] for b in result["bins"]] == [2] * 5
    assert result["bins"][-1]["exceed_rate"] == 0.5


def test_ceiling_with_nothing_scored():
    panel = _panel({1: [90] * 6})
    assert cal.ceiling_calibration(_forecast(7, [{"code": 1}]),
                                   cal.season_outcomes(panel, SEASON)) == {
        "n": 0, "exceed_rate": None, "bins": []}


def _season_root(tmp_path, panel: pd.DataFrame, forecasts: list[pd.DataFrame]):
    ml_dir = tmp_path / "derived" / SEASON / "ml"
    ml_dir.mkdir(parents=True)
    panel.to_parquet(ml_dir / "player_gameweeks.parquet")
    for frame in forecasts:
        frame.to_parquet(ml_dir / f"xp_gw{int(frame['gw'].iloc[0])}.parquet")
    boot = tmp_path / "raw" / SEASON / "bootstrap"
    boot.mkdir(parents=True)
    codes = sorted(panel["code"].unique())
    (boot / "bootstrap-static.json").write_text(json.dumps(
        {"elements": [{"id": 100 + int(c), "code": int(c)} for c in codes]}))
    return ml_dir


def test_cli_writes_calibration_json_and_track_record_renders_it(tmp_path, capsys):
    panel = _panel({1: [90, 90, 90, 90, 90, 0, 90], 2: [90] * 7})
    ml_dir = _season_root(tmp_path, panel, [_forecast(7, [{"code": 1}, {"code": 2}])])
    assert cal.main(["--season", SEASON, "--data-root", str(tmp_path)]) == 0
    result = json.loads((ml_dir / "calibration.json").read_text())
    assert result["gws"] == [7] and result["squad_gws"] == []
    assert "## Calibration (M1-M3)" in capsys.readouterr().out

    for broken in ("{not json", "null", "[]"):                  # unreadable: left out
        (ml_dir / "decision_eval.json").write_text(broken)
        sections = tr.eval_sections(ml_dir)
        assert len(sections) == 1 and sections[0][0] == "## Calibration (M1-M3)"
    (ml_dir / "decision_eval.json").unlink()
    (ml_dir / "decision_eval.json").mkdir()                     # OSError on read: left out
    assert len(tr.eval_sections(ml_dir)) == 1
    rendered =tr.render_markdown(pd.DataFrame(columns=tr.COLUMNS), SEASON, sections)
    assert "| all | returner | 1 |" in rendered


def test_cli_fails_cleanly_without_a_panel(tmp_path, capsys):
    assert cal.main(["--season", SEASON, "--data-root", str(tmp_path)]) == 1
    assert "missing" in capsys.readouterr().out
