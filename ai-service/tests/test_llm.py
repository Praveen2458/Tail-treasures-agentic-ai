import json

import httpx
import pytest
from pydantic import BaseModel, SecretStr

from app.config import Settings
from app.llm import (
    FakeLLMProvider,
    LLMConfigurationError,
    LLMProviderError,
    LLMRequest,
    OpenAICompatibleProvider,
    StructuredOutputValidationError,
    create_llm_provider,
    generate_structured_output,
)


class ExampleOutput(BaseModel):
    name: str
    count: int


async def test_fake_provider_is_deterministic_and_streams_without_network() -> None:
    provider = FakeLLMProvider()
    request = LLMRequest(
        purpose="test",
        user_role="seller",
        user_message="hello foundation",
    )

    chunks = [chunk async for chunk in provider.stream_text(request)]
    text = "".join(chunks)

    assert len(chunks) > 1
    assert "seller" in text
    assert "hello foundation" in text
    assert provider.requests[0].user_message == "hello foundation"


async def test_structured_output_validates_schema() -> None:
    provider = FakeLLMProvider(scripted_responses=['{"name":"example","count":2}'])

    result = await generate_structured_output(
        provider,
        prompt="Return the example object",
        output_model=ExampleOutput,
        user_role="seller",
    )

    assert result == ExampleOutput(name="example", count=2)


async def test_structured_output_retries_once_after_malformed_output() -> None:
    provider = FakeLLMProvider(
        scripted_responses=[
            "not json",
            '```json\n{"name":"fixed","count":3}\n```',
        ]
    )

    result = await generate_structured_output(
        provider,
        prompt="Return the example object",
        output_model=ExampleOutput,
        user_role="customer",
        max_attempts=2,
    )

    assert result.count == 3
    assert len(provider.requests) == 2


async def test_structured_output_fails_closed_after_bounded_attempts() -> None:
    provider = FakeLLMProvider(scripted_responses=["bad", "still bad"])

    with pytest.raises(StructuredOutputValidationError):
        await generate_structured_output(
            provider,
            prompt="Return the example object",
            output_model=ExampleOutput,
            user_role="customer",
            max_attempts=2,
        )


async def test_openai_compatible_provider_sends_minimal_chat_completions_request() -> None:
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["authorization"] = request.headers.get("authorization")
        captured["payload"] = json.loads(request.content.decode("utf-8"))
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": "provider reply"}}]},
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        provider = OpenAICompatibleProvider(
            base_url="http://llm.test/v1",
            model="test-model",
            api_key=SecretStr("test-key"),
            client=client,
        )
        result = await provider.complete_text(
            LLMRequest(
                purpose="test",
                user_role="seller",
                user_message="hello",
                max_output_tokens=123,
            )
        )

    assert result == "provider reply"
    assert captured["url"] == "http://llm.test/v1/chat/completions"
    assert captured["authorization"] == "Bearer test-key"
    assert captured["payload"]["model"] == "test-model"
    assert captured["payload"]["max_tokens"] == 123
    assert captured["payload"]["messages"][-1] == {"role": "user", "content": "hello"}
    assert "user_id" not in json.dumps(captured["payload"])
    assert "email" not in json.dumps(captured["payload"])


def test_llm_factory_defaults_to_fake_and_needs_no_key() -> None:
    provider = create_llm_provider(Settings(llm_provider="fake"))

    assert isinstance(provider, FakeLLMProvider)


def test_llm_factory_rejects_incomplete_real_provider_configuration() -> None:
    with pytest.raises(LLMConfigurationError):
        create_llm_provider(
            Settings(
                llm_provider="openai-compatible",
                llm_base_url="https://example.test/v1",
                llm_model="model",
                llm_api_key=None,
            )
        )


async def test_openai_compatible_timeout_is_a_sanitized_provider_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("simulated timeout", request=request)

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        provider = OpenAICompatibleProvider(
            base_url="http://llm.test/v1",
            model="test-model",
            api_key=SecretStr("secret-key-that-must-not-leak"),
            client=client,
            timeout_seconds=0.01,
        )
        with pytest.raises(LLMProviderError) as caught:
            await provider.complete_text(
                LLMRequest(
                    purpose="test",
                    user_role="customer",
                    user_message="hello",
                )
            )

    assert "timed out" in str(caught.value)
    assert "secret-key-that-must-not-leak" not in str(caught.value)
