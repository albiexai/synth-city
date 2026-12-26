"""Required sign-in for tests that use ``signin_config`` (#2660, SI-C8).

``signin_config`` replaces the settings that ``user_sessions`` reads, and leaves the switch off. A test file that is
ready for the new mode imports this fixture and asks for it:

    pytestmark = pytest.mark.usefixtures("required_signin")

A file that uses only ``signin_config`` keeps the old mode. After the last such file has moved, ``signin_config`` can
turn the switch on itself, and this file can go.
"""
import pytest


@pytest.fixture
def required_signin(signin_config):
    signin_config.signin_required = True
