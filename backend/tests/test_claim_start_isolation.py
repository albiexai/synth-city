"""State of the whole process that one test leaves behind does not reach the next test (#3647, #3724).

The file is at the root of the tests on purpose: the fixtures must cover each backend test, not only the chat tests.
"""
import pytest

from app import main
from app.services.conversation import claims
from app.services.host_time_away import RECORD_SECONDS, read_clocks, time_away


@pytest.mark.parametrize("run", ["first", "next"])
def test_no_test_gets_the_claim_flag_of_the_one_before(run):
    assert not claims.old_requests_left()
    claims._old_requests_left = True  # as a worker start that fails leaves it


@pytest.mark.parametrize("run", ["first", "next"])
def test_no_test_gets_the_clock_reading_of_the_one_before(run):
    assert main.time_away is time_away  # the app and the timers must see the same fresh state
    assert not time_away.timers_wait(1)
    now = read_clocks()
    time_away._last = now._replace(boot=now.boot - RECORD_SECONDS)  # as the start of the whole app leaves it
    assert time_away.timers_wait(1)
