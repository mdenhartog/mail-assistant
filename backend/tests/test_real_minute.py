"""U-integration-health-08: the start of the test clock fits the event window of the database (migration 0013).

The database takes a window only within one of its own minute. The clock of the container can differ a little from the
clock of the computer, so a test that starts at the real minute and moves one minute ahead must still be accepted.
"""

from datetime import UTC, datetime, timedelta

import pytest

from tests.fakes import start_minute

MINUTE = timedelta(minutes=1)
START = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


def _window(moment: datetime) -> int:
    return int(moment.timestamp() // 60)


@pytest.mark.parametrize("difference", [timedelta(seconds=-10), timedelta(0), timedelta(seconds=10)])
def test_given_any_second_and_a_clock_difference_when_started_then_this_and_the_next_minute_are_accepted(
    difference: timedelta,
) -> None:
    for second in range(60):
        now = START + timedelta(seconds=second)
        begin, database = start_minute(now), _window(now + difference)

        assert begin.second == 0
        assert abs(_window(begin) - database) <= 1, second
        assert abs(_window(begin + MINUTE) - database) <= 1, second
