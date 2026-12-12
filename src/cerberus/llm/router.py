"""Talking to the llama.cpp router on the LAN.

One-model rule: nothing is ever loaded next to Flash-Next. Before (and during) a batch Cerberus checks
the router's model list; if any other model is loaded or loading (a small CPU embedding model is
tolerated, except when the target is Flash-Next), it waits. It unloads only what it loaded itself.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request

OCCUPYING = {"loaded", "loading"}


class LLMError(RuntimeError):
    pass


class Router:
    def __init__(self, base_url: str, timeout: float = 600):
        if not base_url:
            raise LLMError("LLAMA_CPP_URL is not set")
        self.base = base_url.rstrip("/")
        self.timeout = timeout

    def _req(self, path: str, body: dict | None = None, timeout: float | None = None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as r:
                return json.loads(r.read() or b"null")
        except urllib.error.HTTPError as e:
            raise LLMError(f"{path}: HTTP {e.code} {e.read()[:200]!r}") from e
        except (urllib.error.URLError, TimeoutError) as e:
            raise LLMError(f"{path}: {e}") from e

    def states(self) -> dict[str, str]:
        data = self._req("/models", timeout=15)
        return {m["id"]: (m.get("status") or {}).get("value") or "unknown" for m in data.get("data", [])}

    def blockers(self, model: str) -> list[str]:
        out = []
        for mid, st in self.states().items():
            if mid == model or st not in OCCUPYING:
                continue
            low = mid.lower()
            if "embed" in low and "cpu" in low and "flash" not in model.lower():
                continue
            out.append(f"{mid} ({st})")
        return out

    def is_loaded(self, model: str) -> bool:
        return self.states().get(model) in OCCUPYING

    def unload(self, model: str, wait_s: float = 60) -> None:
        """Unload a model and wait until the router reports it gone."""
        import time
        self._req("/models/unload", {"model": model}, timeout=60)
        deadline = time.monotonic() + wait_s
        while time.monotonic() < deadline:
            if self.states().get(model) not in OCCUPYING:
                return
            time.sleep(1)
        raise LLMError(f"{model} still loaded after {wait_s:.0f}s")

    def chat_json(self, model: str, system: str, user: str, schema: dict, max_tokens: int = 900) -> dict:
        """A chat completion constrained to a JSON schema (no tools, temperature 0, no thinking)."""
        body = {"model": model, "temperature": 0, "max_tokens": max_tokens,
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
                "response_format": {"type": "json_schema", "json_schema": {"name": "extract", "schema": schema}},
                "chat_template_kwargs": {"enable_thinking": False}}
        res = self._req("/v1/chat/completions", body)
        try:
            content = res["choices"][0]["message"].get("content") or ""
            return json.loads(content)
        except (KeyError, IndexError, TypeError, ValueError) as e:
            raise LLMError(f"unexpected answer from the chat endpoint: {str(res)[:200]}") from e

    def chat_parts(self, model: str, content: list[dict], system: str | None = None, schema: dict | None = None,
                   max_tokens: int = 900) -> str:
        """A chat completion whose user message has parts (text and images, OpenAI style); no tools,
        temperature 0, no thinking. Returns the answer's text (JSON text when a schema is given)."""
        msgs = ([{"role": "system", "content": system}] if system else []) + [{"role": "user", "content": content}]
        body = {"model": model, "temperature": 0, "max_tokens": max_tokens, "messages": msgs,
                "chat_template_kwargs": {"enable_thinking": False}}
        if schema is not None:
            body["response_format"] = {"type": "json_schema", "json_schema": {"name": "extract", "schema": schema}}
        res = self._req("/v1/chat/completions", body)
        try:
            return res["choices"][0]["message"].get("content") or ""
        except (KeyError, IndexError, TypeError) as e:
            raise LLMError(f"unexpected answer from the chat endpoint: {str(res)[:200]}") from e

    def systemone(self, model: str, state: str, questions: dict) -> dict:
        res = self._req("/v1/systemone", {"model": model, "state": state, "questions": questions})
        if not isinstance(res, dict) or "answers" not in res:
            raise LLMError(f"unexpected answer from /v1/systemone: {str(res)[:200]}")
        return res["answers"]
