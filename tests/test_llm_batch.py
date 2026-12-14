# -*- coding: utf-8 -*-
"""tests for csl_pyutil.llm_batch — all offline via injected transport."""
import json

import pytest

from csl_pyutil.llm_batch import (
    LLMRequest,
    PermanentLLMError,
    SecretsError,
    TransientLLMError,
    batch_complete,
    call_one,
    dry_run_payloads,
    load_secret_env,
    redact,
    resolve_api_key,
    selftest,
    sum_usage,
)

FAKE_KEY = "sk-test-abcdef"


def _ok(content, model="test-model", usage=None):
    body = {
        "model": model,
        "choices": [{"message": {"content": content}}],
    }
    if usage is not None:
        body["usage"] = usage
    return json.dumps(body).encode("utf-8")


def transport_always_200():
    def _t(method, url, headers, body, timeout):
        payload = json.loads(body.decode("utf-8"))
        content = payload["messages"][0]["content"]
        return 200, {}, _ok("echo:" + content, usage={"total_tokens": 7})
    return _t


def transport_500_then_200():
    attempt = {"n": 0}
    def _t(method, url, headers, body, timeout):
        attempt["n"] += 1
        payload = json.loads(body.decode("utf-8"))
        content = payload["messages"][0]["content"]
        if attempt["n"] == 1:
            return 500, {}, b'{"error":"upstream"}'
        return 200, {}, _ok("echo:" + content, usage={"total_tokens": 5})
    return _t


def transport_always_503():
    def _t(method, url, headers, body, timeout):
        return 503, {}, _ok("x", usage={"total_tokens": 1})
    return _t


def transport_malformed_json():
    def _t(method, url, headers, body, timeout):
        return 200, {}, b"<html>not json</html>"
    return _t


def transport_401_permanent():
    def _t(method, url, headers, body, timeout):
        return 401, {}, json.dumps({"error": "bad key ***"}).encode("utf-8")
    return _t


# ---------------------------------------------------------------------------
# Redaction / secrets
# ---------------------------------------------------------------------------

def test_redact_scrubs_every_secret():
    text = "key sk-test-abcdef leaked to sk-test-abcdef twice"
    assert redact(text, FAKE_KEY, "") == "key *** leaked to *** twice"


def test_load_secret_env_parses_and_strips_quotes(tmp_path):
    path = tmp_path / "llm.env"
    path.write_text(
        "# comment\n\nA=1\nB = two words\nC='quoted'\nD=\"dq\"\n",
        encoding="utf-8",
    )
    assert load_secret_env(str(path)) == {
        "A": "1",
        "B": "two words",
        "C": "quoted",
        "D": "dq",
    }


def test_load_secret_env_rejects_malformed_line(tmp_path):
    path = tmp_path / "bad.env"
    path.write_text("GOOD=1\nNOTAMAPPING\n", encoding="utf-8")
    with pytest.raises(SecretsError):
        load_secret_env(str(path))


def test_resolve_api_key_precedence(monkeypatch, tmp_path):
    secret = tmp_path / "llm.env"
    secret.write_text("LLM_BATCH_API_KEY=from-file\n", encoding="utf-8")
    monkeypatch.delenv("LLM_BATCH_API_KEY", raising=False)
    assert resolve_api_key(secret_path=str(secret)) == "from-file"
    monkeypatch.setenv("LLM_BATCH_API_KEY", "from-env")
    assert resolve_api_key(secret_path=str(secret)) == "from-env"
    assert resolve_api_key(api_key="explicit", secret_path=str(secret)) == "explicit"


def test_resolve_api_key_fails_closed(monkeypatch, tmp_path):
    monkeypatch.delenv("LLM_BATCH_API_KEY", raising=False)
    with pytest.raises(SecretsError):
        resolve_api_key(secret_path=str(tmp_path / "missing.env"))


# ---------------------------------------------------------------------------
# Payload and happy path
# ---------------------------------------------------------------------------

def test_request_payload_merges_defaults_and_extra():
    request = LLMRequest(
        [{"role": "user", "content": "hi"}],
        temperature=0.1,
        max_tokens=5,
        extra={"top_p": 0.9},
    )
    payload = request.payload("default-model")
    assert payload["model"] == "default-model"
    assert payload["temperature"] == 0.1
    assert payload["max_tokens"] == 5
    assert payload["top_p"] == 0.9


def test_request_rejects_empty_messages():
    with pytest.raises(PermanentLLMError):
        LLMRequest([])


def test_call_one_happy_path_returns_content_and_usage():
    transport = transport_always_200()
    result = call_one(
        LLMRequest([{"role": "user", "content": "hi"}]),
        base_url="http://fake/v1",
        api_key=FAKE_KEY,
        default_model="m",
        transport=transport,
        sleep=lambda _: None,
    )
    assert result.ok is True
    assert result.content == "echo:hi"
    assert result.usage == {"total_tokens": 7}
    assert result.model == "test-model"


def test_call_one_per_item_model_override():
    seen = {}

    def transport(method, url, headers, body, timeout):
        payload = json.loads(body.decode("utf-8"))
        seen["model"] = payload["model"]
        return 200, {}, _ok("x")

    call_one(
        LLMRequest([{"role": "user", "content": "hi"}], model="override-model"),
        base_url="http://fake/v1",
        api_key=FAKE_KEY,
        default_model="m",
        transport=transport,
        sleep=lambda _: None,
    )
    assert seen["model"] == "override-model"


# ---------------------------------------------------------------------------
# Retry taxonomy
# ---------------------------------------------------------------------------

def test_transient_500_is_retried_then_succeeds():
    transport = transport_500_then_200()
    result = call_one(
        LLMRequest([{"role": "user", "content": "flaky"}]),
        base_url="http://fake/v1",
        api_key=FAKE_KEY,
        default_model="m",
        transport=transport,
        max_retries=3,
        backoff_base=2.0,
        sleep=lambda _: None,
    )
    assert result.ok is True, f"expected ok, got {result}"
    assert result.attempts == 2, f"expected 2 attempts, got {result.attempts}"
    assert result.content == "echo:flaky"


def test_retry_after_header_beats_backoff_when_larger():
    attempts = {"n": 0}

    def limited_transport(method, url, headers, body, timeout):
        attempts["n"] += 1
        if attempts["n"] == 1:
            return 429, {"Retry-After": "9.0"}, _ok("rate", usage={"total_tokens": 1})
        return 200, {}, _ok("recovered", usage={"total_tokens": 1})

    sleeps = []
    call_one(
        LLMRequest([{"role": "user", "content": "limited"}]),
        base_url="http://fake/v1",
        api_key=FAKE_KEY,
        default_model="m",
        transport=limited_transport,
        max_retries=2,
        backoff_base=2.0,
        sleep=_sleep_recorder(sleeps),
    )
    assert any(abs(t - 9.0) < 1e-9 for t in sleeps), (
        f"Expected Retry-After 9.0 in sleeps, got {sleeps}"
    )


def test_retry_honours_retry_after():
    attempts = {"n": 0}

    def two_fails_then_ok(method, url, headers, body, timeout):
        attempts["n"] += 1
        if attempts["n"] == 1:
            return 429, {"Retry-After": "9.0"}, _ok("rate", usage={"total_tokens": 1})
        return 200, {}, _ok("recovered", usage={"total_tokens": 1})

    sleeps = []
    call_one(
        LLMRequest([{"role": "user", "content": "limited2"}]),
        base_url="http://fake/v1",
        api_key=FAKE_KEY,
        default_model="m",
        transport=two_fails_then_ok,
        max_retries=2,
        backoff_base=2.0,
        sleep=_sleep_recorder(sleeps),
    )
    assert 9.0 in sleeps


def test_exhausted_retries_return_error_envelope_not_raise():
    transport = transport_always_503()
    result = call_one(
        LLMRequest([{"role": "user", "content": "down"}]),
        base_url="http://fake/v1",
        api_key=FAKE_KEY,
        default_model="m",
        transport=transport,
        max_retries=1,
        backoff_base=1.0,
        sleep=lambda _: None,
    )
    assert result.ok is False
    assert result.attempts == 2
    assert "503" in result.error


def test_permanent_401_raises_and_redacts_key():
    def transport(method, url, headers, body, timeout):
        return 401, {}, json.dumps({"error": "bad key ***"}).encode("utf-8")

    with pytest.raises(PermanentLLMError) as excinfo:
        call_one(
            LLMRequest([{"role": "user", "content": "noauth"}]),
            base_url="http://fake/v1",
            api_key=FAKE_KEY,
            default_model="m",
            transport=transport,
            sleep=_noop_sleep,
        )
    assert FAKE_KEY not in str(excinfo.value)
    assert "***" in str(excinfo.value)


def test_malformed_json_body_is_permanent():
    transport = transport_malformed_json()
    with pytest.raises(PermanentLLMError):
        call_one(
            LLMRequest([{"role": "user", "content": "junk"}]),
            base_url="http://fake/v1",
            api_key=FAKE_KEY,
            default_model="m",
            transport=transport,
            sleep=_noop_sleep,
        )


def test_malformed_choices_is_permanent():
    def transport(method, url, headers, body, timeout):
        return 200, {}, b'{"choices": []}'

    with pytest.raises(PermanentLLMError):
        call_one(
            LLMRequest([{"role": "user", "content": "empty"}]),
            base_url="http://fake/v1",
            api_key=FAKE_KEY,
            default_model="m",
            transport=transport,
            sleep=_noop_sleep,
        )


def test_connection_error_is_transient():
    def transport(method, url, headers, body, timeout):
        raise TransientLLMError("connection reset")

    result = call_one(
        LLMRequest([{"role": "user", "content": "hi"}]),
        base_url="http://fake/v1",
        api_key=FAKE_KEY,
        default_model="m",
        transport=transport,
        max_retries=1,
        backoff_base=1.0,
        sleep=_noop_sleep,
    )
    assert result.ok is False
    assert "connection reset" in result.error


# ---------------------------------------------------------------------------
# Batch
# ---------------------------------------------------------------------------

def test_batch_preserves_input_order_under_concurrency():
    transport = transport_always_200()
    asks = [
        LLMRequest([{"role": "user", "content": "row-%d" % i}]) for i in range(8)
    ]
    results = batch_complete(
        asks,
        base_url="http://fake/v1",
        api_key=FAKE_KEY,
        default_model="m",
        max_workers=4,
        transport=transport,
        sleep=lambda _: None,
    )
    assert [r.content for r in results] == ["echo:row-%d" % i for i in range(8)]
    assert all(r.ok for r in results)


def test_batch_empty_input_returns_empty():
    assert batch_complete(
        [],
        base_url="http://fake/v1",
        api_key=FAKE_KEY,
        default_model="m",
        transport=lambda *a: (_ for _ in ()).throw(AssertionError("no calls")),
        sleep=_noop_sleep,
    ) == []


def test_batch_failure_marks_item_not_batch():
    def transport(method, url, headers, body, timeout):
        payload = json.loads(body.decode("utf-8"))
        if payload["messages"][0]["content"] == "bad":
            return 400, {}, json.dumps({"error": "bad request"}).encode("utf-8")
        return 200, {}, _ok("fine")

    asks = [
        LLMRequest([{"role": "user", "content": "good1"}]),
        LLMRequest([{"role": "user", "content": "bad"}]),
        LLMRequest([{"role": "user", "content": "good2"}]),
    ]
    results = batch_complete(
        asks,
        base_url="http://fake/v1",
        api_key=FAKE_KEY,
        default_model="m",
        max_workers=2,
        transport=transport,
        sleep=_noop_sleep,
    )
    assert [r.ok for r in results] == [True, False, True]
    assert "400" in results[1].error


def test_batch_fail_fast_raises_on_first_permanent():
    def transport(method, url, headers, body, timeout):
        payload = json.loads(body.decode("utf-8"))
        if payload["messages"][0]["content"] == "bad":
            return 401, {}, json.dumps({"error": "auth"}).encode("utf-8")
        return 200, {}, _ok("fine")

    asks = [
        LLMRequest([{"role": "user", "content": "bad"}]),
        LLMRequest([{"role": "user", "content": "never"}]),
    ]
    with pytest.raises(PermanentLLMError):
        batch_complete(
            asks,
            base_url="http://fake/v1",
            api_key=FAKE_KEY,
            default_model="m",
            max_workers=1,
            transport=transport,
            fail_fast=True,
            sleep=_noop_sleep,
        )


# ---------------------------------------------------------------------------
# Accounting and dry-run
# ---------------------------------------------------------------------------

def test_sum_usage_tallies_and_ignores_failures():
    from csl_pyutil.llm_batch import LLMResult

    results = [
        LLMResult(True, usage={"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}),
        LLMResult(True, usage={"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}),
        LLMResult(False, error="x"),
        LLMResult(True, usage=None),
    ]
    tally = sum_usage(results)
    assert tally == {"prompt_tokens": 4, "completion_tokens": 3, "total_tokens": 7}


def test_dry_run_builds_payloads_without_transport():
    asks = [LLMRequest([{"role": "user", "content": "q%d" % i}]) for i in range(3)]
    payloads = dry_run_payloads(asks, "m-default")
    assert len(payloads) == 3
    assert payloads[1]["messages"][0]["content"] == "q1"
    assert payloads[0]["model"] == "m-default"


# ---------------------------------------------------------------------------
# Selftest
# ---------------------------------------------------------------------------

def test_module_selftest_green():
    ok, log = selftest()
    assert ok, "\n".join(log)


def _noop_sleep(_seconds):
    pass


def _sleep_recorder(sleeps):
    return sleeps.append
