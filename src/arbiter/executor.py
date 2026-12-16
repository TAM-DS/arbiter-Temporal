"""Model execution for each tier's workers.

Every executor is bound to a *network class* and refuses an endpoint outside it, so a
misconfigured URL cannot move a payload to a place its tier does not allow:

* ``loopback``: this machine only (``local-ollama``, ``local-ollama-14b``). v1's rule.
* ``private``: loopback or RFC 1918 / ULA addresses, checked after DNS resolution, so a
  hostname cannot point a "VPC" tier at the public internet (``enterprise-vpc``).
* ``allowlist``: HTTPS to hosts named in config, nothing else (``frontier-approved``).

Executors stream. Each chunk calls ``on_progress``, which the Temporal activity turns
into a heartbeat: if a GPU worker dies mid-generation, Temporal notices within the
heartbeat timeout instead of waiting out the whole start-to-close timeout.

They also take a ``budget_s``: if the model is still generating when it runs out, they
stop and raise ``GenerationOverBudget``. Unlike a dropped connection, that is not worth
retrying: the same prompt on the same model at temperature 0 takes as long again.
"""

from __future__ import annotations

import ipaddress
import json
import os
import socket
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol
from urllib.parse import urlparse

DEFAULT_MODEL = "qwen2.5-coder:7b"
DEFAULT_HOST = "http://localhost:11434"
# Ollama's default context window is small and truncates silently. Set it explicitly so
# payloads up to classify.LARGE_PAYLOAD_TOKENS fit with room for the answer.
DEFAULT_NUM_CTX = 8192

NETWORK_CLASSES = ("loopback", "private", "allowlist")

Progress = Callable[[int], None]


class ExecutorUnavailable(RuntimeError):
    """The model could not be reached or did not answer in time. Safe to retry."""


class GenerationOverBudget(RuntimeError):
    """The model was still generating when its time budget ran out. Not safe to retry."""


def _check_budget(start: float, budget_s: float | None, chunks: int) -> None:
    if budget_s is not None and time.monotonic() - start > budget_s:
        raise GenerationOverBudget(
            f"still generating after {budget_s:.0f}s ({chunks} chunks streamed)"
        )


@dataclass
class Generation:
    text: str
    model: str
    output_tokens: int | None
    seconds: float


class Executor(Protocol):
    model: str

    def generate(
        self, prompt: str, on_progress: Progress | None = None, budget_s: float | None = None
    ) -> Generation: ...


def _is_loopback(host_url: str) -> bool:
    hostname = urlparse(host_url).hostname or ""
    if hostname == "localhost":
        return True
    try:
        return ipaddress.ip_address(hostname).is_loopback
    except ValueError:
        return False


def _resolve(hostname: str) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    try:
        return [ipaddress.ip_address(hostname)]
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(hostname, None)
    except socket.gaierror:
        return []
    return [ipaddress.ip_address(str(info[4][0]).split("%")[0]) for info in infos]


def _is_private(host_url: str) -> bool:
    if _is_loopback(host_url):
        return True
    addrs = _resolve(urlparse(host_url).hostname or "")
    return bool(addrs) and all(
        (a.is_private or a.is_loopback) and not a.is_link_local and not a.is_unspecified
        for a in addrs
    )


def check_endpoint(url: str, network: str, allowed_hosts: tuple[str, ...] = ()) -> None:
    """Raise ``ValueError`` unless ``url`` is inside ``network``."""
    if network not in NETWORK_CLASSES:
        raise ValueError(f"unknown network class {network!r}; expected one of {NETWORK_CLASSES}")
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"refusing endpoint {url!r}: scheme must be http or https")
    if network == "loopback" and not _is_loopback(url):
        raise ValueError(f"tier is loopback-only; refusing non-loopback host {url}")
    if network == "private" and not _is_private(url):
        raise ValueError(f"tier is private-network-only; refusing public host {url}")
    if network == "allowlist":
        if parsed.scheme != "https":
            raise ValueError(f"allowlisted tiers require https; refusing {url}")
        if (parsed.hostname or "") not in allowed_hosts:
            raise ValueError(f"host {parsed.hostname!r} is not in this tier's allowed_hosts")


def _open(req: urllib.request.Request, timeout: float):
    try:
        return urllib.request.urlopen(req, timeout=timeout)  # noqa: S310 - endpoint checked
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise ExecutorUnavailable(f"model unavailable: {exc}") from exc


class OllamaExecutor:
    """Ollama's native API, streamed. Used by the loopback tiers."""

    def __init__(
        self,
        model: str = DEFAULT_MODEL,
        host: str = DEFAULT_HOST,
        timeout: float = 120.0,
        num_ctx: int = DEFAULT_NUM_CTX,
        network: str = "loopback",
        allowed_hosts: tuple[str, ...] = (),
    ):
        check_endpoint(host, network, allowed_hosts)
        self.model = model
        self.host = host.rstrip("/")
        self.timeout = timeout
        self.num_ctx = num_ctx

    def generate(
        self, prompt: str, on_progress: Progress | None = None, budget_s: float | None = None
    ) -> Generation:
        body = json.dumps(
            {
                "model": self.model,
                "prompt": prompt,
                "stream": True,
                "options": {"temperature": 0, "num_ctx": self.num_ctx},
            }
        ).encode()
        req = urllib.request.Request(
            f"{self.host}/api/generate",
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        start = time.monotonic()
        parts: list[str] = []
        eval_count = None
        try:
            with _open(req, self.timeout) as resp:
                for raw in resp:
                    if not raw.strip():
                        continue
                    data = json.loads(raw)
                    if "error" in data:
                        raise ExecutorUnavailable(f"model error: {data['error']}")
                    parts.append(str(data.get("response", "")))
                    if on_progress:
                        on_progress(len(parts))
                    if data.get("done"):
                        eval_count = data.get("eval_count")
                        break
                    _check_budget(start, budget_s, len(parts))
        except (TimeoutError, OSError) as exc:
            raise ExecutorUnavailable(f"model stream interrupted: {exc}") from exc
        return Generation(
            text="".join(parts),
            model=self.model,
            output_tokens=eval_count,
            seconds=round(time.monotonic() - start, 3),
        )


class OpenAICompatExecutor:
    """``/v1/chat/completions`` with server-sent events.

    Speaks to vLLM, TGI, LiteLLM, an internal gateway, or Ollama's compatibility
    endpoint. The API key, if any, is read from the environment variable the tier
    config names; it is never stored in config, history or the ledger.
    """

    def __init__(
        self,
        model: str,
        endpoint: str,
        network: str,
        allowed_hosts: tuple[str, ...] = (),
        timeout: float = 300.0,
        api_key_env: str | None = None,
    ):
        check_endpoint(endpoint, network, allowed_hosts)
        self.model = model
        self.endpoint = endpoint.rstrip("/")
        self.timeout = timeout
        self.api_key_env = api_key_env

    def generate(
        self, prompt: str, on_progress: Progress | None = None, budget_s: float | None = None
    ) -> Generation:
        headers = {"Content-Type": "application/json", "Accept": "text/event-stream"}
        if self.api_key_env:
            key = os.environ.get(self.api_key_env)
            if not key:
                raise ExecutorUnavailable(f"{self.api_key_env} is not set on this worker")
            headers["Authorization"] = f"Bearer {key}"
        body = json.dumps(
            {
                "model": self.model,
                "messages": [{"role": "user", "content": prompt}],
                "temperature": 0,
                "stream": True,
                "stream_options": {"include_usage": True},
            }
        ).encode()
        req = urllib.request.Request(
            f"{self.endpoint}/v1/chat/completions", data=body, headers=headers, method="POST"
        )
        start = time.monotonic()
        parts: list[str] = []
        usage = None
        try:
            with _open(req, self.timeout) as resp:
                for raw in resp:
                    line = raw.decode().strip()
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        break
                    event = json.loads(data)
                    for choice in event.get("choices") or []:
                        parts.append((choice.get("delta") or {}).get("content") or "")
                    usage = event.get("usage") or usage
                    if on_progress:
                        on_progress(len(parts))
                    _check_budget(start, budget_s, len(parts))
        except (TimeoutError, OSError) as exc:
            raise ExecutorUnavailable(f"model stream interrupted: {exc}") from exc
        return Generation(
            text="".join(parts),
            model=self.model,
            output_tokens=(usage or {}).get("completion_tokens"),
            seconds=round(time.monotonic() - start, 3),
        )
