"""One small client for the optional model behind depth=deep. Any OpenAI-compatible endpoint works."""

import asyncio
import json
import logging
from collections import Counter

import httpx2 as httpx

from .config import Settings

log = logging.getLogger("retrieval.llm")


class LLM:
    def __init__(self, s: Settings):
        self.s = s
        self.sem = asyncio.Semaphore(max(1, s.llm_concurrency))
        # A model on the host is reached through a socket, so the app's network jail stays closed.
        transport = httpx.AsyncHTTPTransport(uds=s.llm_socket) if s.llm_socket else None
        self.client = httpx.AsyncClient(proxy=None if transport else s.llm_proxy or None, transport=transport, trust_env=False)
        self.stats: Counter = Counter()
        self.running = 0  # including calls waiting for a slot

    @property
    def busy(self) -> bool:
        """Half the model's slots are taken: leave the rest to steps that matter more."""
        return self.running >= max(1, self.s.llm_concurrency // 2)

    @property
    def enabled(self) -> bool:
        return bool(self.s.llm_base_url and self.s.llm_model)

    async def close(self):
        await self.client.aclose()

    async def json(self, system: str, user: str, *, max_tokens: int, effort: str, timeout: float) -> dict | None:
        """The JSON object in the model's answer, or None. Callers must cope with None: the model only chooses and
        orders, so search still works without it. No forced schema: it makes small models skip their reasoning."""
        body = {
            "model": self.s.llm_model, "max_tokens": max_tokens, "reasoning_effort": effort,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        }
        if effort == "none":
            body["response_format"] = {"type": "json_object"}
        headers = {"Authorization": f"Bearer {self.s.llm_api_key}"} if self.s.llm_api_key else {}
        self.stats["calls"] += 1
        self.running += 1
        try:
            async with asyncio.timeout(timeout), self.sem:
                r = await self.client.post(f"{self.s.llm_base_url.rstrip('/')}/chat/completions", json=body,
                                           headers=headers, timeout=timeout)
            r.raise_for_status()
            data = r.json()
            usage = data.get("usage") or {}
            self.stats["prompt_tokens"] += usage.get("prompt_tokens") or 0
            self.stats["completion_tokens"] += usage.get("completion_tokens") or 0
            text = data["choices"][0]["message"]["content"] or ""
            out = json.loads(text[text.index("{"):text.rindex("}") + 1])
            if isinstance(out, dict):
                return out
        except (httpx.HTTPError, TimeoutError, ValueError, KeyError, IndexError, TypeError) as e:
            log.warning("model call failed: %s", type(e).__name__)
        finally:
            self.running -= 1
        self.stats["errors"] += 1
        return None
