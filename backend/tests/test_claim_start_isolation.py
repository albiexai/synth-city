"""A claim flag that one test leaves true does not reach the next test (#3647).

The file is at the root of the tests on purpose: the fixture must cover each backend test, not only the chat tests.
"""
import pytest

from app.services.conversation import claims


@pytest.mark.parametrize("run", ["first", "next"])
def test_no_test_gets_the_claim_flag_of_the_one_before(run):
    assert not claims.old_requests_left()
    claims._old_requests_left = True  # as a worker start that fails leaves it
