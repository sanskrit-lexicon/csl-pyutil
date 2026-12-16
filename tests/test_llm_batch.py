"""Exercise the documented offline selftest in the standard test suite."""
from unittest.mock import patch

from csl_pyutil import llm_batch


def test_selftest_offline():
    with patch.object(llm_batch, "default_transport", side_effect=AssertionError("network")), \
            patch.object(llm_batch, "resolve_api_key", side_effect=AssertionError("credentials")):
        passed, lines = llm_batch.selftest()
    assert passed, "\n".join(lines)
    assert "PASS batch usage tally" in lines
    assert "PASS dry-run builds payloads offline" in lines


def test_selftest_reports_broken_usage():
    with patch.object(llm_batch, "sum_usage", return_value={}):
        passed, lines = llm_batch.selftest()
    assert not passed
    assert "FAIL batch usage tally" in lines
