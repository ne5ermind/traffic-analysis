import math

import pytest

from app.worker import DuplicateTrackFilter, clean_detection


def test_clean_detection_clips_boxes_and_accepts_bicycles():
    assert clean_detection(7, 1, [-5, 3, 120, 90], 1.2, 100, 80) == (
        7, 1, (0.0, 3.0, 100.0, 80.0), 1.0,
    )


@pytest.mark.parametrize("values", [
    (-1, 2, [0, 0, 10, 10], 0.8),
    (1.5, 2, [0, 0, 10, 10], 0.8),
    (1, 2.5, [0, 0, 10, 10], 0.8),
    (1, 4, [0, 0, 10, 10], 0.8),
    (1, 2, [5, 0, 5, 10], 0.8),
    (1, 2, [0, 0, math.inf, 10], 0.8),
    (1, 2, [0, 0, 10, 10], math.nan),
])
def test_clean_detection_rejects_invalid_tracker_rows(values):
    assert clean_detection(*values, width=100, height=80) is None


def test_duplicate_tracks_keep_one_stable_identity_and_best_box():
    filter_ = DuplicateTrackFilter()
    first = filter_.process([
        (11, 2, (10, 10, 50, 50), 0.92),
        (12, 2, (11, 11, 51, 51), 0.81),
    ])
    assert first == [(11, 2, (10, 10, 50, 50), 0.92)]
    assert filter_.aliases == {12: 11}
    assert filter_.suppressed == 1

    # The duplicate tracker can survive after the original ID disappears,
    # but downstream counting must continue to see the canonical ID.
    assert filter_.process([(12, 2, (13, 10, 53, 50), 0.95)]) == [
        (11, 2, (13, 10, 53, 50), 0.95),
    ]


def test_duplicate_tracks_use_containment_for_nested_boxes():
    filter_ = DuplicateTrackFilter()
    result = filter_.process([
        (1, 2, (0, 0, 100, 100), 0.90),
        (2, 2, (20, 20, 80, 80), 0.80),
    ])
    assert len(result) == 1
    assert filter_.canonical(2) == 1


def test_overlapping_neighbours_and_different_classes_are_not_suppressed():
    filter_ = DuplicateTrackFilter()
    result = filter_.process([
        (1, 2, (0, 0, 60, 60), 0.90),
        (2, 2, (30, 0, 90, 60), 0.85),
        (3, 5, (0, 0, 60, 60), 0.80),
    ])
    assert {item[0] for item in result} == {1, 2, 3}
    assert filter_.suppressed == 0


def test_existing_track_wins_when_new_duplicate_is_more_confident():
    filter_ = DuplicateTrackFilter()
    assert filter_.process([(7, 2, (10, 10, 50, 50), 0.60)])[0][0] == 7
    result = filter_.process([
        (7, 2, (11, 10, 51, 50), 0.55),
        (8, 2, (10, 10, 50, 50), 0.99),
    ])
    assert result == [(7, 2, (10, 10, 50, 50), 0.99)]
    assert filter_.canonical(8) == 7
