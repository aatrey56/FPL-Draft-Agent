"""Tests for the decision archive and hindsight grading. tmp_path only, no network."""

import json
from datetime import datetime, timezone

import pandas as pd
import pytest

from backend.ml import calibration as cal
from backend.ml import decision_eval as de

SEASON = "2026-27"
# GW -> (waivers_time, deadline_time): waivers close a day before the lineup lock.
DEADLINES = {15: ("2026-12-11T11:00:00Z", "2026-12-12T11:00:00Z"),
             16: ("2026-12-18T11:00:00Z", "2026-12-19T11:00:00Z")}
BOOTSTRAP = {"events": {"current": 14, "next": 15, "data": [
    {"id": gw, "waivers_time": waivers, "deadline_time": lock}
    for gw, (waivers, lock) in DEADLINES.items()]}}
BEFORE = datetime(2026, 12, 10, tzinfo=timezone.utc)
BETWEEN = datetime(2026, 12, 11, 18, tzinfo=timezone.utc)      # waivers run, lineup open
AFTER = datetime(2026, 12, 13, tzinfo=timezone.utc)


def _write(ml_dir, name, doc):
    ml_dir.mkdir(parents=True, exist_ok=True)
    (ml_dir / name).write_text(json.dumps(doc))


def test_archive_copies_artifacts_while_the_deadline_is_open(tmp_path):
    _write(tmp_path, "waiver_plan.json", {"gw": 15, "recommendations": []})
    _write(tmp_path, "my_week.json", {"gw": 15, "xi": []})
    written = de.archive_artifacts(tmp_path, BOOTSTRAP, now=BEFORE)
    assert sorted(p.name for p in written) == ["my_week.json", "waiver_plan.json"]
    archived = tmp_path / "archive/gw15/waiver_plan.json"
    assert archived.read_text() == (tmp_path / "waiver_plan.json").read_text()   # byte copy
    assert de.archived_gameweeks(tmp_path) == [15]


def test_archive_is_frozen_after_the_deadline(tmp_path):
    _write(tmp_path, "waiver_plan.json", {"gw": 15, "recommendations": ["early"]})
    de.archive_artifacts(tmp_path, BOOTSTRAP, now=BEFORE)
    _write(tmp_path, "waiver_plan.json", {"gw": 15, "recommendations": ["late"]})
    assert de.archive_artifacts(tmp_path, BOOTSTRAP, now=AFTER) == []
    kept = json.loads((tmp_path / "archive/gw15/waiver_plan.json").read_text())
    assert kept["recommendations"] == ["early"]


def test_waiver_plan_freezes_at_waivers_time_and_my_week_at_the_lineup_lock(tmp_path):
    """Review regression: a waiver_plan rebuilt after the waiver run sees won
    claims as already owned, so archiving it would grade the leftovers."""
    _write(tmp_path, "waiver_plan.json", {"gw": 15, "v": 1})
    _write(tmp_path, "my_week.json", {"gw": 15, "v": 1})
    de.archive_artifacts(tmp_path, BOOTSTRAP, now=BEFORE)
    _write(tmp_path, "waiver_plan.json", {"gw": 15, "v": 2})
    _write(tmp_path, "my_week.json", {"gw": 15, "v": 2})
    written = de.archive_artifacts(tmp_path, BOOTSTRAP, now=BETWEEN)
    assert [p.name for p in written] == ["my_week.json"]
    archived = {name: json.loads((tmp_path / "archive/gw15" / name).read_text())["v"]
                for name in ("waiver_plan.json", "my_week.json")}
    assert archived == {"waiver_plan.json": 1, "my_week.json": 2}


def test_archive_follows_every_rebuild_while_open(tmp_path):
    for version in (1, 2, 3):                         # the autopilot's 15-minute derives
        _write(tmp_path, "waiver_plan.json", {"gw": 15, "v": version})
        de.archive_artifacts(tmp_path, BOOTSTRAP, now=BEFORE)
    assert json.loads((tmp_path / "archive/gw15/waiver_plan.json").read_text())["v"] == 3


def test_archive_skips_missing_gw_unknown_deadline_and_absent_files(tmp_path, caplog):
    _write(tmp_path, "waiver_plan.json", {"recommendations": []})         # pre-gw artifact
    _write(tmp_path, "my_week.json", {"gw": 30})                          # no such deadline
    assert de.archive_artifacts(tmp_path, BOOTSTRAP, now=BEFORE) == []
    assert "no gw field" in caplog.text and "GW30" in caplog.text
    assert de.archive_artifacts(tmp_path / "empty", BOOTSTRAP, now=BEFORE) == []
    assert de.archived_gameweeks(tmp_path) == []


def _points(rows: dict[tuple[int, int], float], finished: list[int]) -> de.Points:
    """Points keyed (code, gw); element id = code + 1000. ``finished`` GWs get 0 rows."""
    frame = pd.DataFrame([{"code": c, "gw": g, "points": p} for (c, g), p in rows.items()]
                         + [{"code": 0, "gw": g, "points": 0.0} for g in finished])
    codes = {c for c, _ in rows} | {0}
    return de.Points(frame, {c + 1000: c for c in codes})


def test_waiver_gains_next1_and_next3_and_unfinished_horizon():
    points = _points({(1, 15): 8, (2, 15): 2, (1, 16): 1, (2, 16): 5, (1, 17): 3}, [15, 16, 17])
    plan = {"recommendations": [
        {"add": "A", "add_element": 1001, "drop": "B", "drop_element": 1002,
         "position": "MID", "next1_gain": 1.5, "next3_gain": 4.0},
        {"add": "?", "add_element": None, "drop_element": 1002}]}    # malformed: skipped
    rows = de.grade_waiver_plan(plan, 15, points)
    assert len(rows) == 1
    assert rows[0]["actual_next1_gain"] == 6.0
    assert rows[0]["actual_next3_gain"] == 5.0          # (8+1+3) - (2+5+0)

    partial = _points({(1, 15): 8, (2, 15): 2}, [15])    # GW16-17 not finished
    row = de.grade_waiver_plan(plan, 15, partial)[0]
    assert row["actual_next1_gain"] == 6.0 and row["actual_next3_gain"] is None


def _week(points_by_pos: dict[str, list[tuple[int, str]]]) -> dict:
    """my_week doc: rows (element, role) per position."""
    doc = {"xi": [], "bench": []}
    for pos, players in points_by_pos.items():
        for element, role in players:
            doc[role].append({"element": element, "position": pos})
    return doc


def test_my_week_xi_against_hindsight_best_xi():
    # Element ids 1001..1015; code = id - 1000; points chosen per player.
    layout = {"GKP": [(1001, "xi"), (1002, "bench")],
              "DEF": [(1003, "xi"), (1004, "xi"), (1005, "xi"), (1006, "xi"), (1007, "bench")],
              "MID": [(1008, "xi"), (1009, "xi"), (1010, "xi"), (1011, "xi"), (1012, "bench")],
              "FWD": [(1013, "xi"), (1014, "xi"), (1015, "bench")]}
    pts = {code: 2.0 for code in range(1, 16)}
    pts[12] = 10.0              # benched MID outscored every starting MID
    pts[2] = 6.0                # reserve GKP outscored the starter
    points = _points({(c, 15): p for c, p in pts.items()}, [15])
    graded = de.grade_my_week(_week(layout), 15, points)
    assert graded["xi_points"] == 22.0
    assert graded["best_xi_points"] == 34.0             # swap both: +8 MID, +4 GKP
    assert graded["gap"] == 12.0
    # pairs: GKP 1, DEF 4, MID 4, FWD 2 = 11; fails: GKP 1, MID 4
    assert (graded["calls"], graded["calls_held"]) == (11, 6)


def test_best_total_respects_formation_limits():
    squad = pd.DataFrame({"position": ["GKP"] + ["DEF"] * 3 + ["MID"] * 4 + ["FWD"] * 4,
                          "points": [1] + [1] * 3 + [1] * 4 + [10] * 4})
    assert de._best_total(squad) == 1 + 3 + 4 + 30      # only 3 FWD may start (3-4-3)
    assert de._best_total(squad[squad["position"] != "GKP"]) is None


def test_my_week_not_graded_when_unfinished_or_without_element_ids(caplog):
    points = _points({(1, 15): 3}, [15])
    assert de.grade_my_week({"xi": [{"element": 1001, "position": "GKP"}]}, 16, points) is None
    assert de.grade_my_week({"xi": [{"web_name": "X", "position": "GKP"}]}, 15, points) is None
    assert "without element ids" in caplog.text


def test_unknown_element_scores_zero_with_a_warning(caplog):
    points = _points({(1, 15): 3}, [15])
    week = {"xi": [{"element": 1001, "position": "GKP"}, {"element": 4242, "position": "DEF"}]}
    graded = de.grade_my_week(week, 15, points)
    assert graded["xi_points"] == 3.0 and graded["best_xi_points"] is None
    assert "element 4242 is not in the bootstrap" in caplog.text


@pytest.mark.parametrize("content", ["{not json", "[1, 2]", "null"])
def test_unreadable_archive_is_skipped_not_fatal(tmp_path, caplog, content):
    archived = de.archive_dir(tmp_path, 15)
    archived.mkdir(parents=True)
    (archived / "waiver_plan.json").write_text(content)
    result = de.grade(tmp_path, _points({(1, 15): 3}, [15]))
    assert result["archived_gws"] == [15] and result["waiver"] == []
    assert "not graded" in caplog.text


def test_summary_of_nothing_is_empty_not_an_error():
    summary = de.summarise([], [])
    assert summary["next1_n"] == 0 and summary["next1_hit_rate"] is None
    assert summary["mean_xi_gap"] is None and summary["call_rate"] is None


@pytest.fixture
def season_root(tmp_path):
    """A data root with GW15 finished: two players, a bootstrap and a panel."""
    ml_dir = tmp_path / "derived" / SEASON / "ml"
    ml_dir.mkdir(parents=True)
    pd.DataFrame([{"code": c, "season": SEASON, "gw": 15, "minutes": 90, "started": True,
                   "total_points": p} for c, p in ((1, 9), (2, 1))]).to_parquet(
        ml_dir / "player_gameweeks.parquet")
    boot = tmp_path / "raw" / SEASON / "bootstrap"
    boot.mkdir(parents=True)
    (boot / "bootstrap-static.json").write_text(json.dumps(
        {**BOOTSTRAP, "elements": [{"id": 1001, "code": 1}, {"id": 1002, "code": 2}]}))
    archived = de.archive_dir(ml_dir, 15)
    archived.mkdir(parents=True)
    (archived / "waiver_plan.json").write_text(json.dumps({"gw": 15, "recommendations": [
        {"add_element": 1001, "drop_element": 1002, "next1_gain": 2.0}]}))
    return tmp_path, ml_dir


def test_cli_grades_the_archive_and_writes_json(season_root, capsys):
    root, ml_dir = season_root
    assert de.main(["--season", SEASON, "--data-root", str(root)]) == 0
    result = json.loads((ml_dir / "decision_eval.json").read_text())
    assert result["archived_gws"] == [15]
    assert result["waiver"][0]["actual_next1_gain"] == 8.0
    assert result["summary"]["next1_hit_rate"] == 1.0
    assert result["summary"]["next1_top_mean_gain"] == 8.0
    assert "## Decision eval" in capsys.readouterr().out
    assert any(line.startswith("| GW N | 1 | 1.00") for line in de.render_markdown(result))


def test_cli_fails_cleanly_without_a_bootstrap(tmp_path, capsys):
    assert de.main(["--season", SEASON, "--data-root", str(tmp_path)]) == 1
    assert "missing" in capsys.readouterr().out


def test_cli_archives_even_without_a_panel(tmp_path, capsys, monkeypatch):
    """Review regression: a failed panel build exited before archiving, so the
    GW's pre-deadline artifacts (still built via the heuristic) were lost."""
    ml_dir = tmp_path / "derived" / SEASON / "ml"
    _write(ml_dir, "waiver_plan.json", {"gw": 15, "recommendations": []})
    boot = tmp_path / "raw" / SEASON / "bootstrap"
    boot.mkdir(parents=True)
    (boot / "bootstrap-static.json").write_text(json.dumps({**BOOTSTRAP, "elements": []}))
    monkeypatch.setattr(de, "datetime", type("FixedNow", (), {
        "now": staticmethod(lambda tz=None: BEFORE)}))
    assert de.main(["--season", SEASON, "--data-root", str(tmp_path)]) == 1
    assert (ml_dir / "archive/gw15/waiver_plan.json").exists()
    assert "archived, not graded" in capsys.readouterr().out


def test_shortened_horizon_is_graded_on_its_own_events():
    """Review regression: a plan covering only GW37-38 was graded on GW37-39,
    which never finishes."""
    points = _points({(1, 37): 5, (2, 37): 1, (1, 38): 2, (2, 38): 2}, [37, 38])
    plan = {"horizon_events": [37, 38], "recommendations": [
        {"add_element": 1001, "drop_element": 1002, "next3_gain": 3.0}]}
    assert de.grade_waiver_plan(plan, 37, points)[0]["actual_next3_gain"] == 4.0


def test_points_reuse_calibration_outcomes():
    panel = pd.DataFrame([{"code": 1, "season": SEASON, "gw": 3, "minutes": 45,
                           "started": False, "total_points": 2}])
    points = de.Points(cal.season_outcomes(panel, SEASON), {1001: 1})
    assert points.get(1001, 3) == 2.0
    assert points.get(1001, 4) is None and points.get(9999, 3) is None
