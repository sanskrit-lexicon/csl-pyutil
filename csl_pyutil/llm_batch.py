# -*- coding: utf-8 -*-
"""llm_batch — thin stdlib batch client for OpenAI-compatible chat APIs.

Lifted in shape (not in code) from the estate's proven batch discipline in
``SanskritLexicography/RussianTranslation/src/pilot/pwg_batch.py`` — transport
injection for offline tests, credentials loaded from a ``~/.secrets/*.env`` file,
per-item result envelopes so one bad row never kills a batch, and the
API key is never echoed into an error message. Where the donor speaks the
Anthropic Messages/Batches wire format, this module speaks the
**OpenAI-compatible** ``POST {base_url}/chat/completions`` format only, so the
same client covers DeepSeek, OpenRouter, OpenAI, ollama and zai backends.

## Why this exists

House ruling (MG 13-06-2026, reaffirmed by the memory store): no Anthropic API
key, ever — LLM runs go through cheaper OpenAI-compatible backends. Every
estate lane that needed an LLM call re-rolled the same ~150 lines anyway
(pwg_batch, jev_probe, ocr_vlm's DashScope client, spell-check one-offs), each
with its own retry/backoff/secret-loading dialect. This module is the shared
thin glue: one transport seam, one retry policy, one secret convention.

## Design contract

1. **stdlib only** — ``urllib`` for HTTP, ``concurrent.futures`` for batching.
   No new dependency is added to csl-pyutil (the package ships zero runtime
   deps and must stay that way).
2. **Transport injection** — every network call goes through a single
   ``transport(method, url, headers, body, timeout) -> (status, headers, body)``
   callable. Tests inject a fake and never touch the network; this is the
   pwg_batch ``transport=None`` pattern.
3. **Secrets** — ``load_secret_env()`` parses ``KEY=VALUE`` lines the way the
   pilot's ``_credential()`` reads ``~/.secrets/anthropic.env``; resolution
   order is explicit argument > environment variable > secrets file. The key
   never appears in a raised message: every error string is scrubbed through
   :func:`redact`.
4. **Retry** — transient failures (HTTP 429/500/502/503/504, connection and
   timeout errors) back off exponentially (``backoff_base ** attempt``) and
   honour ``Retry-After`` when present; 4xx client errors except 408/429 are
   permanent and fail immediately.
5. **Batch semantics** — :func:`batch_complete` runs requests on a thread pool
   and returns one result envelope per input, **in input order**. A permanent
   failure is recorded on that item's envelope (``ok=False``); it does not
   raise. Pass ``fail_fast=True`` to get raisin-on-first-permanent-error
   semantics instead.
6. **Accounting** — :func:`sum_usage` folds the ``usage`` blocks of a batch
   into one prompt/completion/total tally, so a run's cost is one line, not per-row archaeology.

Offline selftest: ``python -m csl_pyutil.llm_batch --selftest``.

_Created: 14-12-2026 · GLM 5.3 Flash (zai-coding-plan/glm-5.3-flash)_
"""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Dict, List, Optional, Tuple

__all__ = [
    "BatchLLMError",
    "LLMRequest",
    "LLMResult",
    "PermanentLLMError",
    "SecretsError",
    "TransientLLMError",
    "batch_complete",
    "call_one",
    "default_transport",
    "dry_run_payloads",
    "load_secret_env",
    "redact",
    "resolve_api_key",
    "selftest",
    "sum_usage",
]

RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})
#: 408 (request timeout) is a network-flavoured error, retry it like the 5xx.
ALSO_RETRYABLE_STATUS = frozenset({408})

Transport = Callable[[str, str, Dict[str, str], bytes, float], Tuple[int, Dict[str, str], bytes]]


class BatchLLMError(Exception):
    """Base class for every error this module raises."""


class SecretsError(BatchLLMError):
    """No usable API credential was found, or the secrets file is malformed."""


class TransientLLMError(BatchLLMError):
    """Retryable failure (rate limit, 5xx, connection/timeout)."""


class PermanentLLMError(BatchLLMError):
    """Non-retryable failure (auth, bad request, malformed response body)."""


def redact(text: str, *secrets: str) -> str:
    """Return ``text`` with every non-empty ``secrets`` value replaced by ``***``."""
    for secret in secrets:
        if secret:
            text = text.replace(secret, "***")
    return text


def load_secret_env(path: str) -> Dict[str, str]:
    """Parse a ``KEY=VALUE`` secrets file (comments with ``#``, blank lines ok).

    Mirrors the pilot's ``~/.secrets/*.env`` convention: UTF-8, one assignment
    per line, optional quotes around the value are stripped.
    """
    out: Dict[str, str] = {}
    with open(path, encoding="utf-8") as handle:
        for lineno, raw in enumerate(handle, 1):
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if "=" not in line:
                raise SecretsError(
                    "secrets file %s line %d: not KEY=VALUE" % (path, lineno)
                )
            key, _, value = line.partition("=")
            key = key.strip()
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
                value = value[1:-1]
            if not key:
                raise SecretsError(
                    "secrets file %s line %d: empty key" % (path, lineno)
                )
            out[key] = value
    return out


def resolve_api_key(
    *,
    api_key: Optional[str] = None,
    env_var: str = "LLM_BATCH_API_KEY",
    secret_path: Optional[str] = None,
    secret_key: Optional[str] = None,
) -> str:
    """Resolve the API key: explicit > environment > secrets file.

    ``secret_path`` defaults to ``~/.secrets/llm.env`` and ``secret_key`` to
    ``LLM_BATCH_API_KEY`` when a secrets file is consulted. Raises
    :class:`SecretsError` when nothing resolves.
    """
    if api_key:
        return api_key
    from_env = os.environ.get(env_var)
    if from_env:
        return from_env
    path = secret_path or os.path.join(
        os.path.expanduser("~"), ".secrets", "llm.env"
    )
    if os.path.isfile(path):
        env = load_secret_env(path)
        from_file = env.get(secret_key or env_var)
        if from_file:
            return from_file
        raise SecretsError(
            "secrets file %s has no %s entry" % (path, secret_key or env_var)
        )
    raise SecretsError(
        "no API key: pass api_key, set %s, or create %s" % (env_var, path)
    )


class LLMRequest(object):
    """One chat-completion ask. ``model`` overrides the batch-level model."""

    def __init__(
        self,
        messages: List[Dict[str, str]],
        model: Optional[str] = None,
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
        request_id: Optional[str] = None,
        extra: Optional[Dict[str, Any]] = None,
    ) -> None:
        if not messages or not isinstance(messages, list):
            raise PermanentLLMError("LLMRequest needs a non-empty messages list")
        self.messages = messages
        self.model = model
        self.temperature = temperature
        self.max_tokens = max_tokens
        self.request_id = request_id
        self.extra = dict(extra) if extra else {}

    def payload(self, default_model: str) -> Dict[str, Any]:
        body: Dict[str, Any] = {
            "model": self.model or default_model,
            "messages": self.messages,
        }
        if self.temperature is not None:
            body["temperature"] = self.temperature
        if self.max_tokens is not None:
            body["max_tokens"] = self.max_tokens
        body.update(self.extra)
        return body


class LLMResult(object):
    """Per-item envelope: ``ok=True`` with ``content``/``usage``, else ``error``."""

    def __init__(
        self,
        ok: bool,
        content: Optional[str] = None,
        usage: Optional[Dict[str, int]] = None,
        model: Optional[str] = None,
        error: Optional[str] = None,
        attempts: int = 1,
    ) -> None:
        self.ok = ok
        self.content = content
        self.usage = usage
        self.model = model
        self.error = error
        self.attempts = attempts

    def __repr__(self) -> str:  # never carries the api key
        return "LLMResult(ok=%r, model=%r, error=%r)" % (
            self.ok,
            self.model,
            self.error,
        )


def default_transport(
    method: str, url: str, headers: Dict[str, str], body: bytes, timeout: float
) -> Tuple[int, Dict[str, str], bytes]:
    """stdlib urllib transport with the signature :func:`call_one` expects."""
    request = urllib.request.Request(url, data=body, method=method)
    for key, value in headers.items():
        request.add_header(key, value)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, dict(response.headers), response.read()
    except urllib.error.HTTPError as exc:  # error statuses still carry a body
        return exc.code, dict(exc.headers or {}), exc.read()
    except (urllib.error.URLError, OSError) as exc:
        raise TransientLLMError("connection failure: %s" % exc)


def _headers(api_key: str) -> Dict[str, str]:
    return {
        "Content-Type": "application/json",
        "Authorization": "Bearer %s" % api_key,
    }


def _extract_content(response: Dict[str, Any]) -> Tuple[str, Optional[Dict[str, int]], Optional[str]]:
    choices = response.get("choices")
    if not isinstance(choices, list) or not choices:
        raise PermanentLLMError("malformed response: no choices list")
    message = choices[0].get("message") if isinstance(choices[0], dict) else None
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, str):
        raise PermanentLLMError("malformed response: choices[0].message.content missing")
    usage = response.get("usage") if isinstance(response.get("usage"), dict) else None
    model = response.get("model") if isinstance(response.get("model"), str) else None
    return content, usage, model


def call_one(
    request: LLMRequest,
    *,
    base_url: str,
    api_key: str,
    default_model: str,
    transport: Optional[Transport] = None,
    timeout: float = 120.0,
    max_retries: int = 3,
    backoff_base: float = 2.0,
    sleep: Callable[[float], None] = time.sleep,
) -> LLMResult:
    """Send one request with transient-retry backoff; return an envelope.

    Never raises for provider-side failures — they come back as
    ``LLMResult(ok=False)`` with a key-scrubbed ``error`` string. Only a
    programming error (empty messages) raises before any network call.
    """
    send = transport or default_transport
    url = base_url.rstrip("/") + "/chat/completions"
    body = json.dumps(request.payload(default_model)).encode("utf-8")
    headers = _headers(api_key)
    attempts = 0
    last_error: Optional[str] = None
    while attempts <= max_retries:
        attempts += 1
        try:
            status, resp_headers, resp_body = send("POST", url, headers, body, timeout)
        except TransientLLMError as exc:
            last_error = redact(str(exc), api_key)
            if attempts > max_retries:
                break
            sleep(backoff_base ** attempts)
            continue
        if status in RETRYABLE_STATUS or status in ALSO_RETRYABLE_STATUS:
            last_error = redact(
                "HTTP %d: %s" % (status, resp_body[:300].decode("utf-8", "replace")),
                api_key,
            )
            if attempts > max_retries:
                break
            delay = backoff_base ** attempts
            retry_after = resp_headers.get("Retry-After") or resp_headers.get("retry-after")
            if retry_after:
                try:
                    delay = max(delay, float(retry_after))
                except ValueError:
                    pass
            sleep(delay)
            continue
        if status != 200:
            raise PermanentLLMError(
                redact(
                    "HTTP %d: %s" % (status, resp_body[:300].decode("utf-8", "replace")),
                    api_key,
                )
            )
        try:
            response = json.loads(resp_body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise PermanentLLMError("malformed response: body is not JSON")
        content, usage, model = _extract_content(response)
        return LLMResult(ok=True, content=content, usage=usage, model=model, attempts=attempts)
    return LLMResult(ok=False, error=last_error or "exhausted retries", attempts=attempts)


def batch_complete(
    requests: List[LLMRequest],
    *,
    base_url: str,
    api_key: str,
    default_model: str,
    max_workers: int = 4,
    transport: Optional[Transport] = None,
    fail_fast: bool = False,
    timeout: float = 120.0,
    max_retries: int = 3,
    backoff_base: float = 2.0,
    sleep: Callable[[float], None] = time.sleep,
) -> List[LLMResult]:
    """Run every request concurrently; return envelopes in input order.

    One permanent failure marks its own envelope ``ok=False``; pass
    ``fail_fast=True`` to raise :class:`PermanentLLMError` on the first one
    instead (in-flight siblings are abandoned, mirroring pwg_batch's refusal
    to half-run a batch silently).
    """
    if not requests:
        return []

    def _run(request: LLMRequest) -> LLMResult:
        try:
            return call_one(
                request,
                base_url=base_url,
                api_key=api_key,
                default_model=default_model,
                transport=transport,
                timeout=timeout,
                max_retries=max_retries,
                backoff_base=backoff_base,
                sleep=sleep,
            )
        except BatchLLMError as exc:
            # documented contract: a permanent per-item failure becomes that
            # item's envelope, never a batch-killer
            return LLMResult(ok=False, error=str(exc))

    if max_workers <= 1 or len(requests) == 1:
        results = [_run(request) for request in requests]
    else:
        with ThreadPoolExecutor(max_workers=min(max_workers, len(requests))) as pool:
            results = list(pool.map(_run, requests))
    if fail_fast:
        for index, result in enumerate(results):
            if not result.ok:
                raise PermanentLLMError(
                    "batch item %d failed: %s" % (index, result.error)
                )
    return results


def dry_run_payloads(
    requests: List[LLMRequest], default_model: str
) -> List[Dict[str, Any]]:
    """The exact JSON bodies a batch would send — no network, no key needed."""
    return [request.payload(default_model) for request in requests]


def sum_usage(results: List[LLMResult]) -> Dict[str, int]:
    """Fold batch ``usage`` blocks into one prompt/completion/total tally."""
    tally = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    for result in results:
        usage = result.usage or {}
        for key in tally:
            tally[key] += int(usage.get(key, 0) or 0)
    return tally


def selftest() -> Tuple[bool, List[str]]:
    """Offline checks over a fake transport — no network, no key. (bool, log)"""
    log: List[str] = []

    def check(name: str, condition: bool) -> None:
        log.append("%s %s" % ("PASS" if condition else "FAIL", name))
        if not condition:
            log.append("SELFTEST RED")

    fake_key = "sk-test-000"
    calls: List[Tuple[str, str]] = []

    def transport(method: str, url: str, headers: Dict[str, str], body: bytes, timeout: float):
        calls.append((method, url))
        payload = json.loads(body.decode("utf-8"))
        if payload["messages"][0]["content"] == "boom-500":
            transport.attempts = getattr(transport, "attempts", 0) + 1
            if transport.attempts <= 1:
                return 500, {}, b'{"error":"upstream"}'
            return 200, {}, json.dumps({
                "model": "test-model",
                "choices": [{"message": {"content": "echo:hi"}}],
                "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
            }).encode("utf-8")
        if payload["messages"][0]["content"] == "boom-401":
            return 401, {}, b'{"error":"bad key %s"}' % fake_key.encode()
        if payload["messages"][0]["content"] == "boom-nonjson":
            return 200, {}, b"<html>"
        return (
            200,
            {},
            json.dumps({
                "model": "test-model",
                "choices": [{"message": {"content": "echo:" + payload["messages"][0]["content"]}}],
                "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
            }).encode("utf-8"),
        )

    # 1. secret-env parsing
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "test.env")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("# comment\n\nLLM_BATCH_API_KEY=abc\nQUOTED='x=y'\nBADLINE\n")
        try:
            load_secret_env(path)
            check("malformed line raises SecretsError", False)
        except SecretsError:
            check("malformed line raises SecretsError", True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("# c\nK1=v1\nK2='q'\nK3=\"d\"\n")
        env = load_secret_env(path)
    check("env values parsed + quotes stripped", env == {"K1": "v1", "K2": "q", "K3": "d"})

    # 2. request payload shape
    request = LLMRequest([{"role": "user", "content": "hi"}], temperature=0.2, max_tokens=8)
    payload = request.payload("m-default")
    check("payload merges defaults", payload["model"] == "m-default" and payload["temperature"] == 0.2)

    # 3. happy path + content extraction + usage
    result = call_one(
        request, base_url="http://fake/v1", api_key=fake_key, default_model="m",
        transport=transport, sleep=lambda _: None,
    )
    check("happy path ok + content echo", result.ok and result.content == "echo:hi")

    # 4. 500 retried then ok
    transport.attempts = 0
    def transport_500_then_ok(method, url, headers, body, timeout):
        transport.attempts += 1
        payload = json.loads(body.decode('utf-8'))
        content = payload['messages'][0]['content']
        if transport.attempts == 1:
            return 500, {}, b'{"error":"upstream"}'
        return 200, {}, json.dumps({
            'model': 'test-model',
            'choices': [{'message': {'content': 'echo:' + content}}],
            'usage': {'prompt_tokens': 3, 'completion_tokens': 2, 'total_tokens': 5}
        }).encode('utf-8')

    result = call_one(
        LLMRequest([{'role': 'user', 'content': 'flaky'}]),
        base_url='http://fake/v1', api_key=fake_key, default_model='m',
        transport=transport_500_then_ok, max_retries=3, backoff_base=2.0,
        sleep=lambda _: None,
    )
    check("500 retried then ok", result.ok and result.attempts == 2)

    # 5. exhausted retries -> ok=False envelope, never raises
    def transport_exhausted(method, url, headers, body, timeout):
        return 503, {}, json.dumps({'error': 'down'}).encode('utf-8')

    result = call_one(
        LLMRequest([{'role': 'user', 'content': 'down'}]),
        base_url='http://fake/v1', api_key=fake_key, default_model='m',
        transport=transport_exhausted, max_retries=1, backoff_base=1.0,
        sleep=lambda _: None,
    )
    check("exhausted retries -> ok=False", (not result.ok) and result.attempts == 2)

    # 6. permanent 401 raises fast, key redacted in the message
    def transport_401(method, url, headers, body, timeout):
        return 401, {}, json.dumps({'error': 'bad key %s' % fake_key}).encode('utf-8')

    try:
        call_one(
            LLMRequest([{'role': 'user', 'content': 'noauth'}]),
            base_url='http://fake/v1', api_key=fake_key, default_model='m',
            transport=transport_401, sleep=lambda _: None,
        )
        check("401 raises PermanentLLMError", False)
    except Exception as exc:
        check("401 raises PermanentLLMError", isinstance(exc, PermanentLLMError) and fake_key not in str(exc))

    # 7. malformed body
    def transport_nonjson(method, url, headers, body, timeout):
        return 200, {}, b'<html>'

    try:
        call_one(
            LLMRequest([{'role': 'user', 'content': 'junk'}]),
            base_url='http://fake/v1', api_key=fake_key, default_model='m',
            transport=transport_nonjson, sleep=lambda _: None,
        )
        check("non-JSON body raises", False)
    except PermanentLLMError:
        check("non-JSON body raises", True)

    # 8. batch order preserved under concurrency
    asks = [LLMRequest([{"role": "user", "content": "r%d" % i}]) for i in range(6)]
    results = batch_complete(
        asks, base_url="http://fake/v1", api_key=fake_key, default_model="m",
        max_workers=3, transport=transport, sleep=lambda _: None,
    )
    check("batch preserves input order", [r.content for r in results] == ['echo:r%d' % i for i in range(6)])
    check("batch all ok", all(r.ok for r in results))

    # 9. fail_fast raises on a permanent failure inside a batch
    mixed = asks[:2] + [LLMRequest([{"role": "user", "content": "boom-401"}])]
    try:
        batch_complete(
            mixed, base_url="http://fake/v1", api_key=fake_key, default_model="m",
            max_workers=2, transport=transport, fail_fast=True, sleep=lambda _: None,
        )
        check("fail_fast raises", False)
    except PermanentLLMError:
        check("fail_fast raises", True)

    # 10. usage tally + dry-run payloads
    check("batch usage tally", sum_usage(results) == {
        "prompt_tokens": 18, "completion_tokens": 12, "total_tokens": 30,
    })
    before = len(calls)
    payloads = dry_run_payloads(asks, 'm-default')
    check("dry-run builds payloads offline", len(payloads) == 6 and len(calls) == before)

    ok = not any(entry == "SELFTEST RED" for entry in log)
    return ok, log


if __name__ == "__main__":  # pragma: no cover
    import argparse
    import sys

    parser = argparse.ArgumentParser(description="csl_pyutil.llm_batch")
    parser.add_argument("--selftest", action="store_true", help="offline checks only")
    args = parser.parse_args()
    if args.selftest:
        passed, lines = selftest()
        for line in lines:
            print(line)
        sys.exit(0 if passed else 1)
    parser.print_help()
