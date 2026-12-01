"""Model families and runtime model discovery."""

from dataclasses import dataclass
import logging
import re

from .api import CloudflareClient, CloudflareError
from .const import DEFAULT_STT_MODEL, DEFAULT_TTS_MODEL

_LOGGER = logging.getLogger(__name__)

TASK_ASR = "Automatic Speech Recognition"
TASK_TTS = "Text-to-Speech"

FALLBACK_AURA_2_ES_VOICES: tuple[str, ...] = (
    "aquila",
    "alvaro",
    "carina",
    "celeste",
    "diana",
    "estrella",
    "javier",
    "nestor",
    "selena",
    "sirio",
)

AURA_1_LANGUAGE = "en"
_AURA_LANGUAGE = re.compile(r"^@cf/deepgram/aura-2-([a-z]{2})$")


@dataclass(frozen=True)
class ModelFamily:
    """A group of models that share a task and request format."""

    key: str
    task: str
    pattern: re.Pattern[str]


FAMILIES: tuple[ModelFamily, ...] = (
    ModelFamily(
        "whisper", TASK_ASR, re.compile(r"^@cf/openai/whisper-large-v3-turbo$")
    ),
    ModelFamily("aura", TASK_TTS, re.compile(r"^@cf/deepgram/aura-(1|2-[a-z]{2})$")),
)


def family_for(model: str) -> ModelFamily | None:
    """Return the family of a model, or None if unsupported."""
    return next((f for f in FAMILIES if f.pattern.match(model)), None)


def tts_language(model: str) -> str | None:
    """Return the language code of an Aura model."""
    if model == "@cf/deepgram/aura-1":
        return AURA_1_LANGUAGE
    match = _AURA_LANGUAGE.match(model)
    return match.group(1) if match else None


@dataclass
class ModelCatalog:
    """Models and voices offered by the integration."""

    stt_models: list[str]
    tts_models: list[str]
    voices: dict[str, list[str]]
    discovered: bool


def fallback_catalog() -> ModelCatalog:
    """Return the catalog made of the default models."""
    return ModelCatalog(
        stt_models=[DEFAULT_STT_MODEL],
        tts_models=[DEFAULT_TTS_MODEL],
        voices={DEFAULT_TTS_MODEL: list(FALLBACK_AURA_2_ES_VOICES)},
        discovered=False,
    )


def _ordered(models: set[str], default: str) -> list[str]:
    return sorted(models, key=lambda model: (model != default, model))


async def _family_models(
    client: CloudflareClient, family: ModelFamily, default: str
) -> list[str]:
    found = {
        name
        for model in await client.list_models(family.task)
        if isinstance(name := model.get("name"), str) and family_for(name) == family
    }
    return _ordered(found, default)


async def _voices(client: CloudflareClient, model: str) -> list[str]:
    fallback = list(FALLBACK_AURA_2_ES_VOICES) if model == DEFAULT_TTS_MODEL else []
    try:
        schema = await client.get_input_schema(model)
        voices = schema["properties"]["speaker"]["enum"]
    except CloudflareError, KeyError, TypeError:
        _LOGGER.debug("No voices in the schema of %s; using the fallback", model)
        return fallback
    if not isinstance(voices, list) or not voices:
        _LOGGER.debug("No voices in the schema of %s; using the fallback", model)
        return fallback
    return [str(voice) for voice in voices]


async def async_discover(client: CloudflareClient) -> ModelCatalog:
    """Discover models and voices, falling back to the defaults on error."""
    asr, tts = FAMILIES
    try:
        stt_models = await _family_models(client, asr, DEFAULT_STT_MODEL)
        tts_models = await _family_models(client, tts, DEFAULT_TTS_MODEL)
        voices = {model: await _voices(client, model) for model in tts_models}
    except CloudflareError as err:
        _LOGGER.debug("Model discovery failed (%s); using the default models", err)
        return fallback_catalog()
    if not stt_models or not tts_models:
        _LOGGER.debug(
            "Model discovery found %d STT and %d TTS models; using the defaults",
            len(stt_models),
            len(tts_models),
        )
        return fallback_catalog()
    _LOGGER.debug(
        "Discovered STT models %s and TTS models %s (voices: %s)",
        stt_models,
        tts_models,
        {model: len(names) for model, names in voices.items()},
    )
    return ModelCatalog(
        stt_models=stt_models,
        tts_models=tts_models,
        voices=voices,
        discovered=True,
    )
