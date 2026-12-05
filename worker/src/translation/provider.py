"""OpenAI-compatible chat client for the translation pipeline.

Works against any self-hosted or hosted endpoint that implements
POST {base_url}/chat/completions (ollama, vLLM, llama.cpp server,
OpenAI, OpenRouter, ...).
"""

import json
import logging
import re
from typing import Optional

import requests

# Opening fence with an optional language tag: ```json, ```JSON5, ``` …
_FENCE_OPEN_RE = re.compile(r"^```[A-Za-z0-9_-]*[ \t]*")

logger = logging.getLogger(__name__)


class ProviderError(Exception):
    """Raised when the LLM endpoint fails or returns unusable output."""


class OpenAICompatibleProvider:
    def __init__(
        self,
        base_url: str,
        model: str,
        api_key: str = "",
        timeout: int = 300,
        temperature: float = 0.0,
    ):
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.api_key = api_key
        self.timeout = timeout
        self.temperature = temperature
        self._session = requests.Session()

    def chat(
        self,
        system: str,
        user: str,
        expect_json: bool = False,
        max_retries: int = 2,
    ) -> str:
        """One chat completion. Returns assistant text content.

        Retries on transport errors and (when expect_json) on responses
        that are not parseable JSON — self-hosted endpoints occasionally
        wrap or truncate JSON; a fresh ask usually fixes it.
        """
        url = f"{self.base_url}/chat/completions"
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        payload = {
            "model": self.model,
            "temperature": self.temperature,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
        }

        last_error: Optional[Exception] = None
        for attempt in range(1, max_retries + 1):
            try:
                resp = self._session.post(
                    url, headers=headers, data=json.dumps(payload), timeout=self.timeout
                )
                if resp.status_code != 200:
                    raise ProviderError(
                        f"LLM endpoint returned {resp.status_code}: {resp.text[:300]}"
                    )
                content = resp.json()["choices"][0]["message"]["content"]
                if not isinstance(content, str):
                    raise ProviderError(
                        f"unexpected content type in LLM response: {type(content).__name__}"
                    )
                if expect_json:
                    json.loads(self._strip_code_fence(content))
                return content
            except (
                requests.RequestException,
                ProviderError,
                KeyError,
                json.JSONDecodeError,
            ) as e:
                last_error = e
                logger.warning("LLM call attempt %d/%d failed: %s", attempt, max_retries, e)
        raise ProviderError(f"LLM call failed after {max_retries} attempts: {last_error}")

    @staticmethod
    def _strip_code_fence(text: str) -> str:
        """Strip markdown code fences some models wrap JSON in."""
        stripped = text.strip()
        if stripped.startswith("```"):
            # ```json{...}``` (no newline after the tag) is as common as
            # the fenced-with-newlines form — strip any language tag.
            stripped = _FENCE_OPEN_RE.sub("", stripped)
            if stripped.endswith("```"):
                stripped = stripped[:-3]
        return stripped.strip()

    def chat_json(self, system: str, user: str) -> dict:
        """Chat completion parsed as a JSON object (code-fence tolerant)."""
        content = self.chat(system, user, expect_json=True)
        parsed = json.loads(self._strip_code_fence(content))
        if not isinstance(parsed, dict):
            raise ProviderError(f"Expected a JSON object, got: {type(parsed).__name__}")
        return parsed
