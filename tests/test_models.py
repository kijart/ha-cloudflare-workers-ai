"""Tests for model families and runtime discovery."""

import asyncio
import json
import logging
from pathlib import Path
from typing import Any

import pytest
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.cloudflare_workers_ai.api import CloudflareClient
from custom_components.cloudflare_workers_ai.const import (
    API_BASE,
    DEFAULT_STT_MODEL,
    DEFAULT_TTS_VOICE,
)
from custom_components.cloudflare_workers_ai.models import (
    FALLBACK_AURA_2_ES_VOICES,
    TASK_ASR,
    TASK_TTS,
    async_discover,
    fallback_catalog,
    family_for,
    tts_language,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

FIXTURES = Path(__file__).parent / "fixtures"
ASR_BODY = json.loads((FIXTURES / "models_search_asr.json").read_text())
TTS_BODY = json.loads((FIXTURES / "models_search_tts.json").read_text())
SCHEMA_BODY = json.loads((FIXTURES / "schema_aura_2_es.json").read_text())
API_TOKEN = "test-api-token-secret"
SEARCH_URL = f"{API_BASE}/accounts/acc/ai/models/search"
SCHEMA_URL = f"{API_BASE}/accounts/acc/ai/models/schema"
AURA_ES = "@cf/deepgram/aura-2-es"
AURA_EN = "@cf/deepgram/aura-2-en"
AURA_1 = "@cf/deepgram/aura-1"


def _client(hass: HomeAssistant, **kwargs: str) -> CloudflareClient:
    return CloudflareClient(async_get_clientsession(hass), "acc", API_TOKEN, **kwargs)


def _mock_search(mock: AiohttpClientMocker) -> None:
    mock.get(f"{SEARCH_URL}?task={TASK_ASR}", json=ASR_BODY)
    mock.get(f"{SEARCH_URL}?task={TASK_TTS}", json=TTS_BODY)


def _mock_schema(mock: AiohttpClientMocker, model: str, **kwargs: Any) -> None:
    mock.get(f"{SCHEMA_URL}?model={model}", **kwargs)


def _schema_with_voices(voices: list[str]) -> dict[str, Any]:
    body: dict[str, Any] = json.loads(json.dumps(SCHEMA_BODY))
    body["result"]["input"]["properties"]["speaker"]["enum"] = voices
    return body


def test_family_for_matches_only_known_cf_models() -> None:
    """Only Whisper and Aura models of Workers AI belong to a family."""
    whisper = family_for("@cf/openai/whisper-large-v3-turbo")
    aura = family_for(AURA_ES)
    assert whisper is not None
    assert whisper.key == "whisper"
    assert aura is not None
    assert aura.key == "aura"
    assert family_for("@cf/openai/whisper") is None
    assert family_for("@cf/openai/whisper-tiny-en") is None
    assert family_for("@cf/deepgram/nova-3") is None
    assert family_for("openai/tts-1") is None
    assert family_for("@cf/myshell-ai/melotts") is None


def test_tts_language() -> None:
    """The language comes from the Aura model name."""
    assert tts_language(AURA_ES) == "es"
    assert tts_language(AURA_1) == "en"
    assert tts_language("@cf/openai/whisper") is None


def test_fallback_catalog() -> None:
    """The fallback catalog offers the default models and the Spanish Aura voices."""
    catalog = fallback_catalog()
    assert catalog.stt_models == ["@cf/openai/whisper-large-v3-turbo"]
    assert catalog.tts_models == ["@cf/deepgram/aura-2-es"]
    voices = catalog.voices["@cf/deepgram/aura-2-es"]
    assert list(catalog.voices) == ["@cf/deepgram/aura-2-es"]
    assert voices == list(FALLBACK_AURA_2_ES_VOICES)
    assert len(voices) == len(set(voices)) == 10
    assert voices[0] == DEFAULT_TTS_VOICE
    assert catalog.discovered is False


async def test_discover_filters_and_reads_voices(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Models are filtered by family and voices come from the schema."""
    _mock_search(aioclient_mock)
    _mock_schema(aioclient_mock, AURA_ES, json=SCHEMA_BODY)
    _mock_schema(aioclient_mock, AURA_EN, json=_schema_with_voices(["andromeda"]))
    _mock_schema(aioclient_mock, AURA_1, json=_schema_with_voices(["luna", "orion"]))
    catalog = await async_discover(_client(hass))
    assert catalog.discovered is True
    assert catalog.voices[AURA_EN] == ["andromeda"]
    assert catalog.voices[AURA_1] == ["luna", "orion"]
    assert catalog.stt_models == [DEFAULT_STT_MODEL]
    assert "@cf/openai/whisper" not in catalog.stt_models
    assert "@cf/deepgram/nova-3" not in catalog.stt_models
    assert catalog.tts_models == [AURA_ES, AURA_1, AURA_EN]
    assert "aquila" in catalog.voices[AURA_ES]
    assert set(catalog.voices) == set(catalog.tts_models)


async def test_discover_schema_failure_keeps_listed_models(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """A listed model stays when its schema fails, with fallback or no voices."""
    _mock_search(aioclient_mock)
    _mock_schema(aioclient_mock, AURA_ES, status=500)
    _mock_schema(aioclient_mock, AURA_EN, status=500)
    _mock_schema(aioclient_mock, AURA_1, json={"success": True, "result": {}})
    catalog = await async_discover(_client(hass))
    assert catalog.discovered is True
    assert catalog.tts_models == [AURA_ES, AURA_1, AURA_EN]
    assert catalog.voices == {
        AURA_ES: list(FALLBACK_AURA_2_ES_VOICES),
        AURA_1: [],
        AURA_EN: [],
    }


async def test_discover_empty_speaker_enum_keeps_model(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """An empty speaker list does not drop the model."""
    _mock_search(aioclient_mock)
    _mock_schema(aioclient_mock, AURA_ES, json=SCHEMA_BODY)
    _mock_schema(aioclient_mock, AURA_EN, json=_schema_with_voices([]))
    _mock_schema(aioclient_mock, AURA_1, json=SCHEMA_BODY)
    catalog = await async_discover(_client(hass))
    assert AURA_EN in catalog.tts_models
    assert catalog.voices[AURA_EN] == []


async def test_discover_without_stt_or_tts_models_falls_back(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """No listed STT model or no listed TTS model yields the fallback catalog."""
    aioclient_mock.get(
        f"{SEARCH_URL}?task={TASK_ASR}", json={"success": True, "result": []}
    )
    aioclient_mock.get(f"{SEARCH_URL}?task={TASK_TTS}", json=TTS_BODY)
    for model in (AURA_ES, AURA_EN, AURA_1):
        _mock_schema(aioclient_mock, model, status=500)
    assert await async_discover(_client(hass)) == fallback_catalog()
    aioclient_mock.clear_requests()
    aioclient_mock.get(f"{SEARCH_URL}?task={TASK_ASR}", json=ASR_BODY)
    aioclient_mock.get(
        f"{SEARCH_URL}?task={TASK_TTS}", json={"success": True, "result": []}
    )
    assert await async_discover(_client(hass)) == fallback_catalog()


async def test_discover_empty_search_falls_back(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Empty search results yield the fallback catalog."""
    aioclient_mock.get(SEARCH_URL, json={"success": True, "result": []})
    assert await async_discover(_client(hass)) == fallback_catalog()


@pytest.mark.parametrize("failure", [403, 500, asyncio.TimeoutError])
async def test_discover_falls_back_on_any_error(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    failure: int | type[Exception],
) -> None:
    """Any Cloudflare error yields the fallback catalog."""
    if isinstance(failure, int):
        aioclient_mock.get(SEARCH_URL, status=failure)
    else:
        aioclient_mock.get(SEARCH_URL, exc=failure)
    assert await async_discover(_client(hass)) == fallback_catalog()


async def test_discovery_calls_bypass_the_gateway(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Model listing and schema calls go direct, without the gateway header."""
    _mock_search(aioclient_mock)
    _mock_schema(aioclient_mock, AURA_ES, json=SCHEMA_BODY)
    client = _client(hass, gateway_id="gw", gateway_token="gt")
    assert await client.list_models(TASK_TTS)
    assert await client.get_input_schema(AURA_ES)
    assert len(aioclient_mock.mock_calls) == 2
    for call in aioclient_mock.mock_calls:
        assert str(call[1]).startswith(API_BASE)
        assert "cf-aig-authorization" not in call[3]
        assert call[3]["Authorization"] == f"Bearer {API_TOKEN}"


async def test_discovery_debug_log(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Discovery logs what it found, missing voices and fallbacks."""
    caplog.set_level(logging.DEBUG, logger="custom_components.cloudflare_workers_ai")
    _mock_search(aioclient_mock)
    _mock_schema(aioclient_mock, AURA_ES, json=SCHEMA_BODY)
    _mock_schema(aioclient_mock, AURA_EN, status=500)
    _mock_schema(aioclient_mock, AURA_1, json=_schema_with_voices([]))
    await async_discover(_client(hass))
    assert f"No voices in the schema of {AURA_EN}; using the fallback" in caplog.text
    assert f"No voices in the schema of {AURA_1}; using the fallback" in caplog.text
    assert (
        f"Discovered STT models ['{DEFAULT_STT_MODEL}'] and TTS models "
        f"['{AURA_ES}', '{AURA_1}', '{AURA_EN}']"
    ) in caplog.text
    assert f"'{AURA_ES}': 10" in caplog.text

    caplog.clear()
    aioclient_mock.clear_requests()
    aioclient_mock.get(SEARCH_URL, json={"success": True, "result": []})
    await async_discover(_client(hass))
    assert "Model discovery found 0 STT and 0 TTS models; using the defaults" in (
        caplog.text
    )

    caplog.clear()
    aioclient_mock.clear_requests()
    aioclient_mock.get(SEARCH_URL, status=500)
    await async_discover(_client(hass))
    assert "Model discovery failed (Cloudflare API returned HTTP 500)" in caplog.text
