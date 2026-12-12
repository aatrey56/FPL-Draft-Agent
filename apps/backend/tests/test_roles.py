"""Tests for the shared minutes-based role cohorts. Synthetic panels, no network."""

import numpy as np
import pandas as pd

from backend.ml import roles


def _panel(minutes: dict[int, list[float | None]],
           fixtures: dict[tuple[int, int], int] | None = None) -> pd.DataFrame:
    """One season: ``minutes[code][gw-1]``; ``None`` = no row that GW."""
    rows = [{"code": code, "gw": gw, "minutes": mins,
             "num_fixtures": (fixtures or {}).get((code, gw), 1)}
            for code, series in minutes.items()
            for gw, mins in enumerate(series, start=1) if mins is not None]
    return pd.DataFrame(rows)


def test_windows_are_n_minus_8_to_4_and_n_minus_3_to_1():
    assert roles.window_gws(12) == ([4, 5, 6, 7, 8], [9, 10, 11])
    assert roles.window_gws(6) == ([1, 2], [3, 4, 5])        # established clipped at GW1


def test_matrix_blank_is_nan_missing_row_is_zero_unheld_gw_is_nan():
    panel = _panel({1: [90, 90, 0], 2: [90, None, 90]}, fixtures={(1, 3): 0})
    matrix = roles.minutes_matrix(panel, 4)
    assert matrix.loc[2, 2] == 0.0                   # no row in a GW the panel holds
    assert np.isnan(matrix.loc[1, 3])                # blank GW
    assert matrix[4].isna().all()                    # GW4 not in the panel yet


def test_double_gameweek_minutes_are_per_fixture():
    matrix = roles.minutes_matrix(_panel({1: [180]}, fixtures={(1, 1): 2}), 1)
    assert matrix.loc[1, 1] == 90.0


def test_cohorts():
    regular = np.array([90.0, 90.0, 90.0])
    assert roles.cohort(regular, np.array([90.0, 0.0, 90.0])) == roles.RETURNER
    assert roles.cohort(regular, np.array([90.0, 70.0, 60.0])) == roles.NAILED
    assert roles.cohort(np.array([10.0, 20.0, 0.0]), np.array([0.0, 0.0, 0.0])) == roles.OTHER
    assert roles.cohort(np.array([90.0, np.nan, np.nan]), regular) is None   # too few counted
    assert roles.cohort(regular, np.array([np.nan] * 3)) is None


def test_returner_codes_and_a_never_seen_player():
    panel = _panel({1: [90, 90, 90, 90, 90, 0, 90], 2: [90] * 7})
    assert roles.returner_codes(panel, 8) == {1}
    matrix = roles.minutes_matrix(panel, 7)
    assert roles.player_cohort(matrix, 99, 8) == roles.OTHER    # 0s throughout


def test_gameweek_still_in_play_is_not_read_as_zero_minutes():
    """Regression guard: planning GW9 mid-GW8, the panel ends at GW7. GW8 must
    count as unknown, not as a 0 that turns every regular into a returner."""
    panel = _panel({1: [90] * 7})
    assert roles.returner_codes(panel, 9) == set()
    assert roles.player_cohort(roles.minutes_matrix(panel, 8), 1, 9) == roles.NAILED


def test_no_panel_or_no_gameweek_means_no_returners():
    assert roles.returner_codes(None, 8) == set()
    assert roles.returner_codes(pd.DataFrame(), 8) == set()
    assert roles.returner_codes(_panel({1: [90] * 7}), None) == set()
