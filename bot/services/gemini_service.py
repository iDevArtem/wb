import asyncio
import io
import logging
import re
import socket
import time
import wave
import aiohttp
from pydantic import BaseModel, Field
from google import genai
from google.genai import types

from bot.core.config import settings

logger = logging.getLogger(__name__)


class WordFormsDetail(BaseModel):
    summary: str = Field(
        ...,
        description="Concise summary string of forms, e.g. for verbs: 'take (V1) → took (V2) → taken (V3) | -ing: taking | 3rd: takes'; for nouns: 'child (sg) / children (pl)'; for adjectives: 'fast → faster → fastest'",
    )
    v1: str | None = Field(default=None, description="Infinitive / base form (for verbs)")
    v2: str | None = Field(default=None, description="Past Simple form (for verbs)")
    v3: str | None = Field(default=None, description="Past Participle form (for verbs)")
    v_ing: str | None = Field(default=None, description="Present Participle / Gerund form (for verbs)")
    v_s: str | None = Field(default=None, description="3rd person singular present form (for verbs)")
    comparative: str | None = Field(default=None, description="Comparative degree (for adjectives/adverbs)")
    superlative: str | None = Field(default=None, description="Superlative degree (for adjectives/adverbs)")
    plural: str | None = Field(default=None, description="Plural form (for nouns)")
    notes: str | None = Field(default=None, description="Grammar note in the native language, e.g. 'Неправильный глагол' or 'Исчисляемое существительное'")


class ExampleItem(BaseModel):
    target: str = Field(..., description="Example sentence in the target language")
    native: str = Field(..., description="Translation of the example sentence into the native language")


class WordFormItem(BaseModel):
    label: str = Field(description="Grammar/tense label in target language or universal term, e.g. 'Past Simple', 'V3 / Past Participle', 'Plural', 'Comparative', 'Future'")
    word: str = Field(description="The inflected word or short phrase in target language")
    translation: str = Field(description="Translation of this form into the user's native language")


class WordAnalysis(BaseModel):
    canonical_word: str = Field(
        ...,
        description="Exact target language word, phrase, or sentence as entered by the user with ONLY spelling typos fixed (never rephrase, expand contractions, or alter grammar/punctuation); or a complete, natural target-language translation if the input was in the native language.",
    )
    lemma: str = Field(
        ...,
        description="Dictionary base lemma for a single inflected word (infinitive without 'to', singular noun, etc.). For multi-word phrases or sentences, set equal to canonical_word.",
    )
    pos: str = Field(
        ...,
        description="Part of speech or expression type (noun, verb, adjective, adverb, idiom, phrasal verb, phrase, sentence)",
    )
    transcription: str = Field(
        ...,
        description="Standard IPA phonetic transcription, e.g. /ˈkæveɪˌɑːt/ or 🇬🇧 /ˈkɑːst/ | 🇺🇸 /ˈkæst/",
    )
    transcription_uk: str | None = Field(
        default=None,
        description="IPA phonetic transcription for dialect or regional variant 1 (e.g. British English, Castilian Spanish, High German) if applicable",
    )
    transcription_us: str | None = Field(
        default=None,
        description="IPA phonetic transcription for dialect or regional variant 2 (e.g. American English, Latin American Spanish) if applicable",
    )
    translation: str = Field(
        ...,
        description="Complete, accurate, natural translation of the ENTIRE input into the native language without omitting or truncating any words, clauses, or sentences.",
    )
    corrected_from: str | None = Field(
        default=None,
        description="Original user text ONLY if a genuine spelling typo was corrected in canonical_word, else null",
    )
    level: str | None = Field(
        default=None,
        description="CEFR proficiency level if applicable, e.g. 'A1', 'B2', 'C1'",
    )
    definition: str | None = Field(
        default=None,
        description="One short, simple sentence explaining the meaning in the target language (like a learner's dictionary)",
    )
    definition_native: str | None = Field(
        default=None,
        description="Translation of the definition into the native language",
    )
    grammar_notes: list[str] = Field(
        default_factory=list,
        description="Very short, critical grammar tags/forms. E.g. ['[C]', 'plural: tables'] for English nouns, ['der', 'pl: die Tische'] for German nouns, or ['[m]'] for romance languages.",
    )
    examples: list[ExampleItem] = Field(
        ...,
        description="Exactly 5 diverse example sentences using the word",
    )
    grammar_notes_native: list[str] = Field(
        default_factory=list,
        description="Translation of the grammar_notes into the native language",
    )
    pos_native: str | None = Field(
        default=None,
        description="Translation of the part of speech (pos) into the native language",
    )
    forms: list[WordFormItem] = Field(
        default_factory=list,
        description="Key grammatical/inflected forms of this word with translations if applicable. For verbs: key tenses/forms (e.g. Present, Past Simple, Future or V1/V2/V3). For nouns: singular and plural with articles if applicable. For adjectives: comparative and superlative degrees. Empty list for invariant parts of speech.",
    )


class WordExamplesResponse(BaseModel):
    examples: list[ExampleItem] = Field(..., description="A list of exactly 5 contextually diverse example sentences")


class VoiceQuizEvaluation(BaseModel):
    transcribed_text: str = Field(
        ...,
        description="What the user said in the voice message",
    )
    is_correct: bool = Field(
        ...,
        description="Whether the user's spoken answer matches the target word/meaning",
    )
    feedback: str = Field(
        ...,
        description="Short encouraging feedback or pronunciation tip in the native language",
    )


def get_word_analysis_prompt(native_lang: str, target_lang: str) -> str:
    return f"""
You are an expert bilingual lexicographer, {target_lang} tutor, and linguistics engine.
Your task is to analyze user input (text or audio) and output a clean, accurate structured JSON.

Rules:
1. If the input is in {native_lang} or another non-{target_lang} language, translate the ENTIRE input completely and naturally into {target_lang} in `canonical_word` (do not omit any words, clauses, or sentences). Set `corrected_from` to null.
2. If the input is already in {target_lang}:
   - Preserve the user's original wording verbatim in `canonical_word`.
   - Fix ONLY clear spelling typos (e.g. "necesary" -> "necessary", "definately" -> "definitely", "doign" -> "doing").
   - NEVER rephrase, substitute synonyms, expand or collapse contractions (keep "I'm", "don't", "won't", etc. as written), change verb tense/form, alter word order, "correct" grammar/style, or change punctuation.
   - Put the original input in `corrected_from` ONLY if a spelling typo was actually fixed; otherwise `corrected_from` MUST be null.
3. Inflected words vs. multi-word phrases and sentences:
   - If the input is a single inflected word (e.g. past tense or plural form): keep the exact inflected form in `canonical_word` (only fixing spelling typos), match that exact form in `translation`, and put its base dictionary headword (e.g. infinitive without particle, singular noun) in `lemma`.
   - If the input is a multi-word phrase or one or more sentences: keep the exact text in `canonical_word` (only fixing spelling typos) and set `lemma` equal to `canonical_word` (do not reduce a sentence to a single word).
4. Phonetics: Provide strict IPA with stress marks if applicable for {target_lang}.
5. Translation & part of speech:
   - Provide a complete, accurate, natural {native_lang} translation of the ENTIRE input in `translation`.
   - For a single word or short idiom, keep `translation` concise (without extra commentary).
   - For phrases, clauses, or multiple sentences, translate EVERY part and EVERY sentence completely — NEVER truncate, summarize, or omit any part of the input.
   - Also provide the translated part of speech or expression type (e.g. phrase/sentence) in `pos_native` (translated into {native_lang}). Do not add any explanations in these fields.
6. `level`: Determine the CEFR level (A1, A2, B1, B2, C1, C2) of the word or expression.
7. `definition`: Provide one short, simple explanation of the meaning in {target_lang}. Provide its translation in `definition_native`.
8. `grammar_notes`: Provide a minimal list of crucial grammar facts relevant to {target_lang}. Example: countability for English nouns ([C] or [U]), gender/article for German/Romance nouns, or transitivity for verbs. Provide translations of these notes in `grammar_notes_native`.
9. `forms`: Provide 2-4 key grammatical forms of this word with clear labels and native translations.
   - For verbs in {target_lang}: provide key forms/tenses (e.g. Present/Base, Past Simple, Future or V1/V2/V3) with translation of each form into {native_lang}.
   - For nouns: provide Singular and Plural forms (with articles if relevant for {target_lang}).
   - For adjectives: provide Positive/Base, Comparative, Superlative degrees.
   - For adverbs, prepositions, particles, invariant words, or full sentences: leave `forms` as an empty list [].
10. `examples`: Provide 5 diverse example sentences using the word or expression, and their translations into {native_lang}.
"""


def _sanitize_word_analysis(analysis: WordAnalysis) -> WordAnalysis:
    if analysis.corrected_from is not None:
        if analysis.corrected_from.strip() == analysis.canonical_word.strip():
            analysis.corrected_from = None
    return analysis

def get_voice_quiz_prompt(native_lang: str, target_lang: str) -> str:
    return f"""
You are a {target_lang} language examiner evaluating a student's voice response.
The target {target_lang} word is provided. The student records a voice message in {target_lang}.
Transcribe what the student said, check if their pronunciation and word match the target word
(or acceptable variant/synonym), and provide concise constructive feedback in {native_lang}.
"""


class GeminiServiceError(Exception):
    """Base exception for Gemini service errors."""
    pass


class GeminiQuotaExhaustedError(GeminiServiceError):
    """Raised when all models and API keys have exhausted their quota (429 RESOURCE_EXHAUSTED)."""
    def __init__(self, message: str = "Лимит запросов к ИИ исчерпан", retry_delay: float | None = None):
        super().__init__(message)
        self.retry_delay = retry_delay


def is_rate_limit_error(e: Exception) -> bool:
    code = getattr(e, "code", None)
    if code == 429:
        return True
    err_str = str(e).upper()
    return (
        "429" in err_str
        or "RESOURCE_EXHAUSTED" in err_str
        or "QUOTA EXCEEDED" in err_str
        or "RATE_LIMIT" in err_str
        or "RATE LIMIT" in err_str
    )


def is_model_unavailable_error(e: Exception) -> bool:
    code = getattr(e, "code", None)
    if code == 404:
        return True
    err_str = str(e).upper()
    return (
        "404" in err_str
        or "NOT_FOUND" in err_str
        or "NOT FOUND" in err_str
        or "NO LONGER AVAILABLE" in err_str
    )


def is_transient_server_error(e: Exception) -> bool:
    code = getattr(e, "code", None)
    if code in (500, 502, 503, 504):
        return True
    err_str = str(e).upper()
    return (
        "503" in err_str
        or "UNAVAILABLE" in err_str
        or "HIGH DEMAND" in err_str
        or "TEMPORARILY UNAVAILABLE" in err_str
    )


def is_transient_network_error(e: Exception) -> bool:
    if isinstance(e, (TimeoutError, asyncio.TimeoutError, aiohttp.ClientError, ConnectionError, OSError)):
        return True
    err_str = str(e).upper()
    return (
        "TIMED OUT" in err_str
        or "TIMEOUT" in err_str
        or "SERVER DISCONNECTED" in err_str
        or "CONNECTION RESET" in err_str
    )


_MINIMAL_THINKING_MODELS = (
    "gemini-3.6-flash",
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
    "gemini-3-flash-preview",
)


def build_thinking_config(model_name: str) -> types.ThinkingConfig:
    """Return the lowest-latency supported ThinkingConfig for the given Gemini model."""
    name = (model_name or "").lower()
    if name.startswith("gemini-2.5"):
        return types.ThinkingConfig(thinking_budget=0)
    if any(m in name for m in _MINIMAL_THINKING_MODELS):
        return types.ThinkingConfig(thinking_level=types.ThinkingLevel.MINIMAL)
    return types.ThinkingConfig(thinking_level=types.ThinkingLevel.LOW)


class GeminiService:
    def __init__(
        self,
        api_key: str | None = None,
        model: str | None = None,
        models_pool: list[str] | None = None,
        api_keys: list[str] | None = None,
        request_timeout_s: int | None = None,
        force_ipv4: bool | None = None,
    ):
        self._single_key = api_key
        self._primary_model = model
        self._custom_pool = models_pool
        self._custom_keys = api_keys
        self._request_timeout_s = request_timeout_s
        self._force_ipv4 = force_ipv4
        self._clients: list[genai.Client] = []
        self._aiohttp_session: aiohttp.ClientSession | None = None

    def _get_api_keys(self) -> list[str]:
        if self._custom_keys:
            return self._custom_keys
        if self._single_key:
            return [self._single_key]
        keys = settings.all_gemini_api_keys
        if not keys and settings.gemini_api_key:
            keys = [settings.gemini_api_key]
        return [k for k in keys if k]

    def _get_models_pool(self) -> list[str]:
        if self._custom_pool:
            pool = list(self._custom_pool)
        else:
            pool = list(settings.effective_models_pool)

        # If a primary model was explicitly given and is not first, place it first
        primary = self._primary_model or (pool[0] if pool else "gemini-3.6-flash")
        if primary in pool:
            pool.remove(primary)
            pool.insert(0, primary)
        elif primary:
            pool.insert(0, primary)
        return pool

    def _effective_timeout_s(self) -> int:
        if self._request_timeout_s is not None:
            return self._request_timeout_s
        val = getattr(settings, "gemini_request_timeout_s", 20)
        return int(val) if isinstance(val, (int, float)) else 20

    def _effective_force_ipv4(self) -> bool:
        if self._force_ipv4 is not None:
            return self._force_ipv4
        val = getattr(settings, "gemini_force_ipv4", True)
        return bool(val) if isinstance(val, bool) else True

    def _ensure_clients(self) -> list[genai.Client]:
        if self._clients and (self._aiohttp_session is None or not self._aiohttp_session.closed):
            return self._clients

        keys = self._get_api_keys()
        if not keys:
            raise ValueError("GEMINI_API_KEY is not configured in settings or environment.")

        http_kwargs: dict[str, object] = {}
        timeout_s = self._effective_timeout_s()
        if timeout_s > 0:
            http_kwargs["timeout"] = int(timeout_s * 1000)

        if self._effective_force_ipv4():
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                pass
            else:
                if self._aiohttp_session is None or self._aiohttp_session.closed:
                    self._aiohttp_session = aiohttp.ClientSession(
                        connector=aiohttp.TCPConnector(family=socket.AF_INET, limit=0),
                        trust_env=True,
                    )
                http_kwargs["aiohttp_client"] = self._aiohttp_session

        http_options = types.HttpOptions(**http_kwargs) if http_kwargs else None
        self._clients = [genai.Client(api_key=k, http_options=http_options) for k in keys]
        return self._clients

    async def close(self) -> None:
        """Close the shared IPv4 aiohttp session and reset cached clients."""
        session = self._aiohttp_session
        self._aiohttp_session = None
        self._clients = []
        if session is not None and not session.closed:
            await session.close()

    async def _generate_content_with_fallback(
        self,
        contents: any,
        config: types.GenerateContentConfig,
        custom_pool: list[str] | None = None,
        disable_thinking: bool = True,
    ) -> types.GenerateContentResponse:
        clients = self._ensure_clients()
        models = custom_pool or self._get_models_pool()
        timeout_s = self._effective_timeout_s()

        is_audio_only = bool(config.response_modalities and "AUDIO" in config.response_modalities)
        should_set_thinking = disable_thinking and not is_audio_only and config.thinking_config is None

        last_error: Exception | None = None
        hit_quota = False

        for client_idx, client in enumerate(clients):
            for model_name in models:
                attempt_config = (
                    config.model_copy(update={"thinking_config": build_thinking_config(model_name)})
                    if should_set_thinking
                    else config
                )
                t0 = time.monotonic()
                try:
                    logger.debug("Attempting Gemini call with model: %s (key index: %d)", model_name, client_idx)
                    coro = client.aio.models.generate_content(
                        model=model_name,
                        contents=contents,
                        config=attempt_config,
                    )
                    if timeout_s > 0:
                        response = await asyncio.wait_for(coro, timeout=timeout_s + 2)
                    else:
                        response = await coro
                    elapsed_ms = int((time.monotonic() - t0) * 1000)
                    usage = getattr(response, "usage_metadata", None)
                    raw_thoughts = getattr(usage, "thoughts_token_count", None) if usage is not None else None
                    thoughts_tokens = raw_thoughts if isinstance(raw_thoughts, int) else None
                    logger.info(
                        "Gemini call ok: model=%s key=#%d elapsed_ms=%d thoughts_tokens=%s",
                        model_name,
                        client_idx,
                        elapsed_ms,
                        thoughts_tokens,
                    )
                    return response
                except Exception as e:
                    elapsed_ms = int((time.monotonic() - t0) * 1000)
                    last_error = e
                    if is_rate_limit_error(e):
                        hit_quota = True
                        logger.warning(
                            "Gemini model '%s' (key #%d) hit rate limit (429 RESOURCE_EXHAUSTED) after %dms. Failing over to next model...",
                            model_name,
                            client_idx,
                            elapsed_ms,
                        )
                        await asyncio.sleep(0.5)
                        continue
                    elif is_model_unavailable_error(e):
                        logger.warning(
                            "Gemini model '%s' (key #%d) is unavailable (404 NOT_FOUND) after %dms. Failing over to next model...",
                            model_name,
                            client_idx,
                            elapsed_ms,
                        )
                        continue
                    elif is_transient_server_error(e):
                        logger.warning(
                            "Gemini model '%s' (key #%d) returned transient server error (503/5xx) after %dms. Retrying...",
                            model_name,
                            client_idx,
                            elapsed_ms,
                        )
                        await asyncio.sleep(0.5)
                        continue
                    elif is_transient_network_error(e):
                        logger.warning(
                            "Gemini model '%s' (key #%d) failed with timeout/network error (%s) after %dms. Failing over to next model...",
                            model_name,
                            client_idx,
                            type(e).__name__,
                            elapsed_ms,
                        )
                        continue
                    else:
                        logger.exception(
                            "Gemini API call failed with unrecoverable error on model '%s' after %dms",
                            model_name,
                            elapsed_ms,
                        )
                        raise GeminiServiceError(f"Ошибка Gemini API: {e}") from e

        # All models & keys exhausted
        if hit_quota:
            logger.error("All Gemini models in pool (%s) have exhausted their quotas (429).", models)
            raise GeminiQuotaExhaustedError(
                "Все модели Gemini в пуле исчерпали квоту запросов (429 RESOURCE_EXHAUSTED)."
            ) from last_error

        raise GeminiServiceError(f"Не удалось выполнить запрос к Gemini: {last_error}") from last_error

    async def analyze_text(self, text: str, native_lang: str = "ru", target_lang: str = "en") -> WordAnalysis:
        """
        Analyze a text input (native translation, target language with typos,
        or inflected word forms) and return a structured WordAnalysis.
        """
        prompt = (
            f"Analyze the following user input verbatim (keep exact wording and contractions, "
            f"fix only spelling typos, and translate the entire input completely): \"{text.strip()}\""
        )
        config = types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=WordAnalysis,
            system_instruction=get_word_analysis_prompt(native_lang, target_lang),
            automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
        )

        response = await self._generate_content_with_fallback(contents=prompt, config=config)
        if not response.text:
            raise GeminiServiceError("Gemini API returned an empty response")

        return _sanitize_word_analysis(WordAnalysis.model_validate_json(response.text))

    async def analyze_voice(self, audio_bytes: bytes, native_lang: str = "ru", target_lang: str = "en", mime_type: str = "audio/ogg") -> WordAnalysis:
        """
        Transcribe and analyze a voice message (in-memory audio bytes)
        and return a structured WordAnalysis.
        """
        audio_part = types.Part.from_bytes(data=audio_bytes, mime_type=mime_type)
        instruction = (
            f"Listen to this audio recording. The speaker is saying a word, phrase, or sentence in {target_lang} or "
            f"{native_lang}. Transcribe what the speaker said faithfully word-for-word (keeping contractions and phrasing), "
            "follow the system instructions, and return the structured WordAnalysis."
        )
        config = types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=WordAnalysis,
            system_instruction=get_word_analysis_prompt(native_lang, target_lang),
            automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
        )

        response = await self._generate_content_with_fallback(
            contents=[audio_part, instruction],
            config=config,
        )
        if not response.text:
            raise GeminiServiceError("Gemini API returned an empty response for voice message")

        return _sanitize_word_analysis(WordAnalysis.model_validate_json(response.text))

    async def evaluate_quiz_voice(
        self,
        audio_bytes: bytes,
        target_canonical: str,
        target_lemma: str,
        native_lang: str = "ru",
        target_lang: str = "en",
        mime_type: str = "audio/ogg",
    ) -> VoiceQuizEvaluation:
        """
        Evaluate a user's spoken answer for a quiz question against the target word.
        """
        audio_part = types.Part.from_bytes(data=audio_bytes, mime_type=mime_type)
        prompt = (
            f"The target word is: '{target_canonical}' (lemma: '{target_lemma}').\n"
            "Listen to the user's spoken voice and evaluate if they pronounced this word "
            "correctly and accurately."
        )
        config = types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=VoiceQuizEvaluation,
            system_instruction=get_voice_quiz_prompt(native_lang, target_lang),
            automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
        )

        response = await self._generate_content_with_fallback(
            contents=[audio_part, prompt],
            config=config,
        )
        if not response.text:
            raise GeminiServiceError("Gemini API returned an empty response for quiz voice evaluation")

        return VoiceQuizEvaluation.model_validate_json(response.text)

    async def get_word_examples(
        self,
        word: str,
        lemma: str,
        pos: str,
        translation: str,
        native_lang: str = "ru",
        target_lang: str = "en",
    ) -> WordExamplesResponse:
        prompt = (
            f"Generate 5 distinct and useful example sentences for the word '{word}'. "
            f"Context: lemma='{lemma}', pos='{pos}', translation in native language='{translation}'. "
            f"Target language code: {target_lang}. Native language code: {native_lang}. "
            "Ensure the examples cover different contexts or common collocations. "
            "Return JSON matching the schema."
        )
        config = types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=WordExamplesResponse,
            system_instruction="You are an expert linguist. Generate 5 contextually diverse example sentences.",
            automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
        )
        response = await self._generate_content_with_fallback(contents=prompt, config=config)
        if not response.text:
            raise GeminiServiceError("Gemini API returned an empty response for examples")
        return WordExamplesResponse.model_validate_json(response.text)

    @staticmethod
    def _wrap_pcm_as_wav(audio_bytes: bytes, mime_type: str | None) -> bytes:
        """Wrap raw linear PCM audio (e.g. audio/L16;codec=pcm;rate=24000) into a playable WAV container."""
        if audio_bytes.startswith((b"RIFF", b"ID3", b"\xff\xfb", b"\xff\xf3", b"\xff\xf2", b"OggS", b"fLaC")):
            return audio_bytes

        mime_lower = (mime_type or "").lower()
        if "pcm" not in mime_lower and "l16" not in mime_lower:
            return audio_bytes

        rate_match = re.search(r"rate=(\d+)", mime_lower)
        sample_rate = int(rate_match.group(1)) if rate_match else 24000

        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(sample_rate)
            wf.writeframes(audio_bytes)
        return buf.getvalue()

    async def synthesize_speech_audio(
        self,
        text: str,
        voice_name: str | None = None,
        model: str | None = None,
    ) -> bytes:
        """
        Synthesize neural speech using Gemini TTS model (e.g. gemini-2.5-flash-preview-tts).
        Returns playable audio bytes (wrapping raw PCM in WAV if needed).
        """
        chosen_voice = voice_name or settings.gemini_tts_voice
        chosen_model = model or settings.gemini_tts_model
        prompt = f"Please pronounce the following clearly with natural articulation: {text.strip()}"
        config = types.GenerateContentConfig(
            response_modalities=["AUDIO"],
            speech_config=types.SpeechConfig(
                voice_config=types.VoiceConfig(
                    prebuilt_voice_config=types.PrebuiltVoiceConfig(
                        voice_name=chosen_voice,
                    )
                )
            ),
        )

        tts_pool = list(dict.fromkeys([
            chosen_model,
            "gemini-2.5-flash-preview-tts",
            "gemini-3.1-flash-tts-preview",
        ]))
        response = await self._generate_content_with_fallback(
            contents=prompt,
            config=config,
            custom_pool=tts_pool,
            disable_thinking=False,
        )

        if response.candidates and response.candidates[0].content and response.candidates[0].content.parts:
            for part in response.candidates[0].content.parts:
                if getattr(part, "inline_data", None) and getattr(part.inline_data, "data", None):
                    mime_type = getattr(part.inline_data, "mime_type", None)
                    return self._wrap_pcm_as_wav(part.inline_data.data, mime_type)

        raise GeminiServiceError("No audio stream returned from Gemini TTS")


gemini_service = GeminiService()
