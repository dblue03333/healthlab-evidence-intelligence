from datetime import date

import pytest

from healthlab.data.weekly import weekly_window


def test_weekly_window_is_anchored_to_the_last_completed_sunday():
    expected = date(2026, 11, 9), date(2026, 11, 22)
    assert weekly_window(date(2026, 11, 23)) == expected
    assert weekly_window(date(2026, 11, 25)) == expected
    assert weekly_window(date(2026, 11, 30), date(2026, 11, 22)) == expected
    with pytest.raises(ValueError, match="completed Sunday"):
        weekly_window(date(2026, 11, 22), date(2026, 11, 22))
    with pytest.raises(ValueError, match="completed Sunday"):
        weekly_window(date(2026, 11, 25), date(2026, 11, 21))
