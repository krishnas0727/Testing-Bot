"""Pytest session isolation for unit tests when local .env overrides runtime values."""
import os
from unittest.mock import MagicMock, patch
import pytest
import config
import notifier


@pytest.fixture(scope="session", autouse=True)
def _isolate_unit_test_gas_ceiling():
    """Ensure local .env MAX_GAS_PRICE_GWEI overrides (e.g. 0.5/2 Gwei) do not break default gas unit tests."""
    prev_val = getattr(config, "MAX_GAS_PRICE_GWEI", 50.0)
    prev_env = os.environ.get("MAX_GAS_PRICE_GWEI")
    config.MAX_GAS_PRICE_GWEI = 50.0
    os.environ["MAX_GAS_PRICE_GWEI"] = "50.0"
    yield
    config.MAX_GAS_PRICE_GWEI = prev_val
    if prev_env is None:
        os.environ.pop("MAX_GAS_PRICE_GWEI", None)
    else:
        os.environ["MAX_GAS_PRICE_GWEI"] = prev_env


@pytest.fixture(scope="session", autouse=True)
def _mock_notifier_smtp_globally():
    """Mock notifier.smtplib.SMTP_SSL and notifier.smtplib.SMTP across the entire test suite."""
    mock_ssl_cm = MagicMock(name="MockSMTP_SSL")
    mock_ssl_cm.__enter__.return_value = MagicMock(name="MockSMTP_SSLServer")
    mock_smtp_cm = MagicMock(name="MockSMTP")
    mock_smtp_cm.__enter__.return_value = MagicMock(name="MockSMTPServer")
    with patch.object(notifier.smtplib, "SMTP_SSL", return_value=mock_ssl_cm), \
         patch.object(notifier.smtplib, "SMTP", return_value=mock_smtp_cm):
        yield
