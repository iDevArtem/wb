import io
from unittest.mock import AsyncMock, patch, MagicMock
import pytest
from bot.services.tts_service import TTSService


@pytest.mark.asyncio
async def test_edge_tts_fallback_to_gemini_on_failure():
    """
    When tts_engine is 'edge' and edge_tts fails (e.g. 403 Forbidden),
    TTSService should seamlessly fall back to gemini_service.synthesize_speech_audio.
    """
    service = TTSService(voice="en-US-AriaNeural")
    
    with patch("bot.services.tts_service.settings") as mock_settings:
        mock_settings.tts_engine = "edge"
        mock_settings.gemini_tts_voice = "Kore"
        mock_settings.gemini_tts_model = "gemini-2.5-flash-preview-tts"
        
        # Mock edge_tts to fail with 403
        with patch("bot.services.tts_service.edge_tts.Communicate") as mock_communicate:
            mock_comm_instance = MagicMock()
            
            async def failing_stream():
                raise RuntimeError("403 Forbidden: Invalid response status")
                yield  # makes it an async generator
                
            mock_comm_instance.stream = failing_stream
            mock_communicate.return_value = mock_comm_instance
            
            # Mock gemini_service to succeed
            with patch("bot.services.gemini_service.gemini_service.synthesize_speech_audio", new_callable=AsyncMock) as mock_gemini:
                mock_gemini.return_value = b"fake-gemini-audio-bytes"
                
                result = await service.generate_audio("hello", target_lang="en")
                
                assert isinstance(result, io.BytesIO)
                assert result.getvalue() == b"fake-gemini-audio-bytes"
                mock_gemini.assert_awaited_once_with(
                    text="hello",
                    voice_name="Kore",
                    model="gemini-2.5-flash-preview-tts",
                )


@pytest.mark.asyncio
async def test_edge_tts_success_does_not_call_gemini():
    """
    When edge_tts succeeds, gemini_service should not be called.
    """
    service = TTSService(voice="en-US-AriaNeural")
    
    with patch("bot.services.tts_service.settings") as mock_settings:
        mock_settings.tts_engine = "edge"
        
        with patch("bot.services.tts_service.edge_tts.Communicate") as mock_communicate:
            mock_comm_instance = MagicMock()
            
            async def successful_stream():
                yield {"type": "audio", "data": b"fake-edge-audio"}
                
            mock_comm_instance.stream = successful_stream
            mock_communicate.return_value = mock_comm_instance
            
            with patch("bot.services.gemini_service.gemini_service.synthesize_speech_audio", new_callable=AsyncMock) as mock_gemini:
                result = await service.generate_audio("world", target_lang="en")
                
                assert isinstance(result, io.BytesIO)
                assert result.getvalue() == b"fake-edge-audio"
                mock_gemini.assert_not_called()


@pytest.mark.asyncio
async def test_both_engines_fail_raises_runtime_error():
    """
    When both edge-tts and gemini fail, generate_audio should raise RuntimeError.
    """
    service = TTSService(voice="en-US-AriaNeural")
    
    with patch("bot.services.tts_service.settings") as mock_settings:
        mock_settings.tts_engine = "edge"
        mock_settings.gemini_tts_voice = "Kore"
        mock_settings.gemini_tts_model = "gemini-2.5-flash-preview-tts"
        
        with patch("bot.services.tts_service.edge_tts.Communicate") as mock_communicate:
            mock_comm_instance = MagicMock()
            
            async def failing_stream():
                raise RuntimeError("Edge-TTS connection failed")
                yield
                
            mock_comm_instance.stream = failing_stream
            mock_communicate.return_value = mock_comm_instance
            
            with patch("bot.services.gemini_service.gemini_service.synthesize_speech_audio", new_callable=AsyncMock) as mock_gemini:
                mock_gemini.side_effect = Exception("Gemini quota exceeded")
                
                with pytest.raises(RuntimeError, match="All TTS engines failed"):
                    await service.generate_audio("testword", target_lang="en")


@pytest.mark.asyncio
async def test_gemini_tts_fallback_to_edge_on_failure():
    """
    When tts_engine is 'gemini' and gemini fails,
    TTSService should fall back to edge-tts.
    """
    service = TTSService(voice="en-US-AriaNeural")

    with patch("bot.services.tts_service.settings") as mock_settings:
        mock_settings.tts_engine = "gemini"
        mock_settings.gemini_tts_voice = "Kore"
        mock_settings.gemini_tts_model = "gemini-2.5-flash-preview-tts"

        with patch("bot.services.gemini_service.gemini_service.synthesize_speech_audio", new_callable=AsyncMock) as mock_gemini:
            mock_gemini.side_effect = Exception("Gemini API 503 unavailable")

            with patch("bot.services.tts_service.edge_tts.Communicate") as mock_communicate:
                mock_comm_instance = MagicMock()

                async def successful_stream():
                    yield {"type": "audio", "data": b"fake-edge-fallback-audio"}

                mock_comm_instance.stream = successful_stream
                mock_communicate.return_value = mock_comm_instance

                result = await service.generate_audio("world", target_lang="en")

                assert isinstance(result, io.BytesIO)
                assert result.getvalue() == b"fake-edge-fallback-audio"


def test_tts_cache_lru_eviction():
    service = TTSService(max_cache_size=2)
    service._save_to_cache("k1", b"v1")
    service._save_to_cache("k2", b"v2")
    assert "k1" in service._cache
    assert "k2" in service._cache

    # Adding a 3rd item should evict k1
    service._save_to_cache("k3", b"v3")
    assert len(service._cache) == 2
    assert "k1" not in service._cache
    assert "k2" in service._cache
    assert "k3" in service._cache


def test_default_english_voice_is_jenny():
    from bot.core.config import Settings
    from bot.services.tts_service import LANGUAGE_VOICE_MAP

    assert LANGUAGE_VOICE_MAP["en"] == "en-US-JennyNeural"
    assert Settings(_env_file=None).tts_voice == "en-US-JennyNeural"
    service = TTSService(voice="en-US-JennyNeural")
    assert service.get_voice_for_language("en") == "en-US-JennyNeural"
    assert service.get_voice_for_language("en-US") == "en-US-JennyNeural"


@pytest.mark.asyncio
async def test_edge_tts_uses_ipv4_connector_and_tight_timeouts():
    import socket

    service = TTSService(voice="en-US-JennyNeural")

    with patch("bot.services.tts_service.settings") as mock_settings:
        mock_settings.tts_engine = "edge"

        with patch("bot.services.tts_service.edge_tts.Communicate") as mock_communicate:
            mock_comm_instance = MagicMock()

            async def successful_stream():
                yield {"type": "audio", "data": b"fake-audio"}

            mock_comm_instance.stream = successful_stream
            mock_communicate.return_value = mock_comm_instance

            result = await service.generate_audio("cat", target_lang="en")
            assert result.getvalue() == b"fake-audio"

            kwargs = mock_communicate.call_args.kwargs
            assert kwargs["connect_timeout"] == 5
            assert kwargs["receive_timeout"] == 15
            connector = kwargs["connector"]
            assert connector is not None
            assert connector._family == socket.AF_INET
            assert connector.closed is True



