from typing import Any, Dict, List, Optional

import httpx
from pydantic import SecretStr

from app.llm.base import LLMConfigurationError, LLMProvider, LLMProviderError, LLMRequest


class OpenAICompatibleProvider(LLMProvider):
    """Minimal non-streaming OpenAI-compatible chat-completions client.

    Streaming to the browser is still supported by the service because the base
    provider chunks the completed text. Real token-by-token upstream streaming
    can be added later without changing the public chat contract.
    """

    def __init__(
        self,
        *,
        base_url: str,
        model: str,
        api_key: SecretStr,
        timeout_seconds: float = 30.0,
        client: Optional[httpx.AsyncClient] = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.api_key = api_key
        self.timeout_seconds = timeout_seconds
        self._client = client

    async def complete_text(self, request: LLMRequest) -> str:
        messages: List[Dict[str, str]] = [
            {"role": "system", "content": request.instructions},
            *[
                {"role": message.role, "content": message.content}
                for message in request.conversation
            ],
            {"role": "user", "content": request.user_message},
        ]
        payload: Dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": 0.2,
            "max_tokens": request.max_output_tokens,
        }
        if request.expects_json:
            payload["response_format"] = {"type": "json_object"}

        headers = {
            "Authorization": f"Bearer {self.api_key.get_secret_value()}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        url = f"{self.base_url}/chat/completions"

        try:
            response = await self._post(url, payload, headers)
        except httpx.TimeoutException as exc:
            raise LLMProviderError("LLM provider request timed out") from exc
        except httpx.RequestError as exc:
            raise LLMProviderError("Could not reach the LLM provider") from exc

        if response.status_code >= 400:
            raise LLMProviderError(f"LLM provider returned HTTP {response.status_code}")

        try:
            body = response.json()
            content = body["choices"][0]["message"]["content"]
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise LLMProviderError("LLM provider returned an invalid response shape") from exc

        if not isinstance(content, str) or not content.strip():
            raise LLMProviderError("LLM provider returned empty content")
        return content

    async def _post(
        self,
        url: str,
        payload: Dict[str, Any],
        headers: Dict[str, str],
    ) -> httpx.Response:
        if self._client is not None:
            return await self._client.post(
                url,
                json=payload,
                headers=headers,
                timeout=self.timeout_seconds,
            )

        async with httpx.AsyncClient(timeout=self.timeout_seconds) as client:
            return await client.post(url, json=payload, headers=headers)


def validate_openai_compatible_configuration(
    base_url: Optional[str],
    model: Optional[str],
    api_key: Optional[SecretStr],
) -> tuple[str, str, SecretStr]:
    if not base_url or not base_url.startswith(("http://", "https://")):
        raise LLMConfigurationError("LLM_BASE_URL must be an http(s) URL")
    if not model:
        raise LLMConfigurationError("LLM_MODEL is required for the OpenAI-compatible provider")
    if api_key is None or not api_key.get_secret_value():
        raise LLMConfigurationError("LLM_API_KEY is required for the OpenAI-compatible provider")
    return base_url, model, api_key
