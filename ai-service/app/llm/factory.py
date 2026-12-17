from typing import Optional

import httpx

from app.config import Settings
from app.llm.base import LLMConfigurationError, LLMProvider
from app.llm.fake import FakeLLMProvider
from app.llm.openai_compatible import (
    OpenAICompatibleProvider,
    validate_openai_compatible_configuration,
)


def create_llm_provider(
    settings: Settings,
    *,
    client: Optional[httpx.AsyncClient] = None,
) -> LLMProvider:
    provider_name = settings.llm_provider.strip().lower().replace("_", "-")

    if provider_name == "fake":
        return FakeLLMProvider()

    if provider_name in {"openai", "openai-compatible"}:
        base_url, model, api_key = validate_openai_compatible_configuration(
            settings.llm_base_url,
            settings.llm_model,
            settings.llm_api_key,
        )
        return OpenAICompatibleProvider(
            base_url=base_url,
            model=model,
            api_key=api_key,
            timeout_seconds=settings.llm_timeout_seconds,
            client=client,
        )

    raise LLMConfigurationError(
        "LLM_PROVIDER must be 'fake' or 'openai-compatible'"
    )
