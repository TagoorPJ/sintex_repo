"""Tests for WhatsApp voice input and replies on the existing chat route."""

import base64
import json
import os
import ssl
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import FastAPI

from app.api.routes import chat
from app.database import get_db
from app.schemas import ChatResponse
from app.voice_audio import _speech_text, summarize_product_voice_reply


OPUS = b"OggS\x00" + bytes(21) + b"\x01\x13OpusHead\x01\x01" + bytes(9)
CONFIG = {
    "SARVAM_API_KEY": "fake-sarvam", "WATI_LINK": "https://wati.example/1234/", "BEARER_TOKEN": "fake-wati",
    "SSL_CERT_FILE": "", "SSL_CERT_DIR": "",
    "SARVAM_STT_MODEL": "", "SARVAM_STT_MODE": "", "SARVAM_STT_LANGUAGE_CODE": "",
    "SARVAM_TTS_MODEL": "", "SARVAM_TTS_SAMPLE_RATE": "", "SARVAM_TTS_ENABLE_PREPROCESSING": "",
    "SARVAM_TTS_LANGUAGE_CODE_ENGLISH": "", "SARVAM_TTS_LANGUAGE_CODE_HINDI": "",
    "SARVAM_TTS_SPEAKER_ENGLISH": "", "SARVAM_TTS_SPEAKER_HINDI": "",
}
REPLY = "*टैंक* विवरण। https://app.example/catalog"
ETERNO_REPLY = (
    "The Eterno series includes water tanks with various capacities and dimensions. For example, there are tanks "
    "with capacities of 500L, 750L, 1000L, 1500L, and 2000L. The diameters range from 900 mm to 1350 mm, and "
    "heights vary accordingly. All tanks have a hatch diameter of 407 mm.\n\nNeed anything else about Sintex products?"
)


class VoiceReplyTests(unittest.IsolatedAsyncioTestCase):
    async def post_chat(
        self, *, voice, provider, reply_text=REPLY, product_lookup=False, language="hindi",
        request_fields=None, transcript=None, env_overrides=None,
    ):
        api = FastAPI()
        api.include_router(chat.router, prefix="/api/v1")
        db = AsyncMock()
        api.dependency_overrides[get_db] = lambda: db
        reply = ChatResponse(conversation_id=1, response=reply_text, history=[], status="active")
        reply._used_product_lookup = product_lookup
        payload = {"mobile_number": "9876543210", "message": "Tank details", "language": "english"}
        payload.update(request_fields or {})
        if voice:
            payload["reply_with_audio"] = True

        client_class = httpx.AsyncClient

        def provider_client(**kwargs):
            return client_class(transport=httpx.MockTransport(provider), **kwargs)

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=api), base_url="https://app.example",
        ) as client:
            with (
                patch.dict(os.environ, {**CONFIG, **(env_overrides or {})}),
                patch("app.voice_audio.httpx.AsyncClient", side_effect=provider_client) as provider_factory,
                patch.object(chat, "process_chat", new=AsyncMock(return_value=reply)) as process_chat,
                patch.object(chat.crud, "get_conversation_by_id", new=AsyncMock(return_value=SimpleNamespace(language=language))) as lookup,
            ):
                response = await client.post("/api/v1/chat", json=payload)
        self.assertEqual(response.status_code, 200)
        body = response.json()
        if body["status"] == "voice_input_error":
            process_chat.assert_not_awaited()
            lookup.assert_not_awaited()
            return body
        process_chat.assert_awaited_once()
        if transcript is not None:
            chat_request = process_chat.await_args.args[0]
            self.assertEqual(chat_request.message, transcript)
            self.assertEqual(chat_request.language, "hindi")
            self.assertIsNone(chat_request.attachment)
            self.assertTrue(process_chat.await_args.kwargs["voice_input"])
        elif request_fields and "attachment" in request_fields:
            self.assertEqual(process_chat.await_args.args[0].attachment, request_fields["attachment"])
        if not voice:
            if transcript is None:
                provider_factory.assert_not_called()
            else:
                provider_factory.assert_called_once()
            lookup.assert_not_awaited()
        else:
            db.close.assert_awaited_once()
            tls_context = provider_factory.call_args.kwargs["verify"]
            self.assertIsInstance(tls_context, ssl.SSLContext)
            self.assertEqual(tls_context.verify_mode, ssl.CERT_REQUIRED)
            self.assertTrue(tls_context.check_hostname)
        self.assertEqual(body["response"], reply_text)
        return body

    async def test_wati_voice_input_respects_existing_reply_preference(self):
        file_name = "data/audios/voice A&B.opus"
        spoken = "मुझे टंकी की जानकारी चाहिए।"
        cases = ((False, "message", spoken, spoken), (True, "message", "२।", "2"), (True, "attachment", "२।", "2"))
        for voice, media_field, recognized, transcript in cases:
            with self.subTest(voice=voice):
                paths = []

                async def provider(request):
                    paths.append(request.url.path)
                    if request.method == "GET":
                        self.assertEqual(request.url.params["fileName"], file_name)
                        self.assertEqual(request.headers["authorization"], "Bearer fake-wati")
                        self.assertNotIn("api-subscription-key", request.headers)
                        return httpx.Response(200, content=OPUS)
                    if request.url.path == "/speech-to-text":
                        body = await request.aread()
                        self.assertEqual(request.headers["api-subscription-key"], "fake-sarvam")
                        self.assertNotIn("authorization", request.headers)
                        self.assertIn(b"saaras:v4", body)
                        self.assertIn(b'filename="voice.opus"', body)
                        self.assertIn(OPUS, body)
                        return httpx.Response(200, json={"transcript": recognized, "language_code": "hi-IN"})
                    if request.url.path == "/text-to-speech":
                        return httpx.Response(200, json={"audios": [base64.b64encode(OPUS).decode()]})
                    self.assertEqual(request.url.params["voice"], "true")
                    return httpx.Response(200, json={"result": True})

                response = await self.post_chat(
                    voice=voice, provider=provider, request_fields={media_field: file_name, "language": None},
                    transcript=transcript,
                )
                expected = ["/1234/api/v1/getMedia", "/speech-to-text"]
                if voice:
                    expected += ["/text-to-speech", "/1234/api/v1/sendSessionFile/919876543210"]
                self.assertEqual(paths, expected)
                self.assertIs(response["audio_reply_accepted"], True if voice else None)

    async def test_sarvam_request_parameters_use_environment_settings(self):
        async def provider(request):
            if request.method == "GET":
                return httpx.Response(200, content=OPUS)
            body = await request.aread()
            if request.url.path == "/speech-to-text":
                self.assertIn(b'saaras:v3', body)
                self.assertIn(b'codemix', body)
                self.assertIn(b'hi-IN', body)
                return httpx.Response(200, json={"transcript": "Tank details", "language_code": "hi-IN"})
            if request.url.path == "/text-to-speech":
                self.assertEqual(json.loads(body), {
                    "text": "टैंक विवरण।", "language_code": "mr-IN", "model": "bulbul:v3",
                    "speaker": "ritu", "output_audio_codec": "opus", "speech_sample_rate": 16000,
                    "enable_preprocessing": False,
                })
                return httpx.Response(200, json={"audios": [base64.b64encode(OPUS).decode()]})
            return httpx.Response(200, json={"result": True})

        response = await self.post_chat(
            voice=True, provider=provider, request_fields={"message": "voice.opus", "language": None},
            transcript="Tank details", env_overrides={
                "SARVAM_STT_MODEL": "saaras:v3", "SARVAM_STT_MODE": "codemix", "SARVAM_STT_LANGUAGE_CODE": "hi-IN",
                "SARVAM_TTS_MODEL": "bulbul:v3", "SARVAM_TTS_SPEAKER_HINDI": "ritu",
                "SARVAM_TTS_LANGUAGE_CODE_HINDI": "mr-IN", "SARVAM_TTS_SAMPLE_RATE": "16000",
                "SARVAM_TTS_ENABLE_PREPROCESSING": "false",
            },
        )
        self.assertTrue(response["audio_reply_accepted"])

    async def test_invalid_tts_configuration_keeps_the_text_response(self):
        def provider(request):
            self.fail("Invalid settings reached an external service")

        response = await self.post_chat(
            voice=True, provider=provider, env_overrides={"SARVAM_TTS_SAMPLE_RATE": "22050"},
        )
        self.assertFalse(response["audio_reply_accepted"])

    async def test_invalid_or_silent_voice_does_not_start_a_chat_turn(self):
        for audio in (b"not an audio file", OPUS):
            with self.subTest(valid_container=audio == OPUS):
                paths = []

                def provider(request):
                    paths.append(request.url.path)
                    if request.method == "GET":
                        return httpx.Response(200, content=audio)
                    self.assertEqual(request.url.path, "/speech-to-text")
                    return httpx.Response(200, json={"transcript": "..."})

                response = await self.post_chat(
                    voice=True, provider=provider, request_fields={"message": "voice.opus"},
                )
                self.assertEqual(response["status"], "voice_input_error")
                self.assertIsNone(response["conversation_id"])
                self.assertFalse(response["audio_reply_accepted"])
                self.assertIn("30 seconds", response["response"])
                self.assertEqual(len(paths), 2 if audio == OPUS else 1)

    async def test_image_attachment_continues_through_existing_chat_flow(self):
        def provider(request):
            self.fail("An image request called a voice provider")

        await self.post_chat(voice=False, provider=provider, request_fields={"attachment": "receipt.jpg", "message": None})

    async def test_text_mentioning_opus_continues_through_existing_chat_flow(self):
        def provider(request):
            self.fail("A text question called a voice provider")

        await self.post_chat(voice=False, provider=provider, request_fields={"message": "How do I open voice.opus"})

    def test_spoken_language_selection_accepts_words_and_punctuation(self):
        self.assertEqual(chat._parse_language_reply("दोन।", voice_input=True), "hindi")
        self.assertEqual(chat._parse_language_reply("English.", voice_input=True), "english")
        self.assertIsNone(chat._parse_language_reply("English."))

    async def test_opt_in_sends_generated_opus_directly_to_wati(self):
        paths = []

        async def provider(request):
            paths.append(request.url.path)
            body = await request.aread()
            if request.url.host == "api.sarvam.ai":
                self.assertEqual(request.headers["api-subscription-key"], "fake-sarvam")
                self.assertNotIn("authorization", request.headers)
                self.assertEqual(json.loads(body), {
                    "text": "टैंक विवरण।", "language_code": "hi-IN", "model": "bulbul:v4-flash",
                    "speaker": "aparna_hi_customer", "output_audio_codec": "opus", "speech_sample_rate": 24000,
                    "enable_preprocessing": True,
                })
                return httpx.Response(200, json={"audios": [base64.b64encode(OPUS).decode()]})

            self.assertEqual(request.headers["authorization"], "Bearer fake-wati")
            self.assertNotIn("api-subscription-key", request.headers)
            self.assertEqual(request.url.params["voice"], "true")
            self.assertIn(b'filename="reply.ogg"', body)
            self.assertIn(b"Content-Type: audio/ogg", body)
            self.assertIn(OPUS, body)
            return httpx.Response(200, json={"result": True})

        response = await self.post_chat(voice=True, provider=provider)
        self.assertTrue(response["audio_reply_accepted"])
        self.assertEqual(paths, ["/text-to-speech", "/1234/api/v1/sendSessionFile/919876543210"])

    async def test_text_request_leaves_voice_providers_unused(self):
        def provider(request):
            self.fail("A text request called a voice provider")

        summary_model = AsyncMock()
        with patch.object(chat.chatbot_orchestrator, "llm", summary_model):
            response = await self.post_chat(voice=False, provider=provider, reply_text=ETERNO_REPLY, product_lookup=True)
        self.assertIsNone(response["audio_reply_accepted"])
        summary_model.ainvoke.assert_not_awaited()

    async def test_rag_audio_is_shortened_while_full_text_is_returned(self):
        summary = "Eterno tanks come in sizes from 500 to 2,000L. They are available in several capacities."
        summary_model = AsyncMock()
        summary_model.ainvoke.return_value = SimpleNamespace(content=summary + " The hatch diameter is 407 mm.")

        async def provider(request):
            if request.url.host == "api.sarvam.ai":
                body = json.loads(await request.aread())
                self.assertEqual(body["text"], summary.replace("2,000L", "2,000 litres"))
                return httpx.Response(200, json={"audios": [base64.b64encode(OPUS).decode()]})
            self.assertEqual(request.url.params["voice"], "true")
            return httpx.Response(200, json={"result": True})

        with patch.object(chat.chatbot_orchestrator, "llm", summary_model):
            response = await self.post_chat(
                voice=True, provider=provider, reply_text=ETERNO_REPLY, product_lookup=True, language="english",
            )
        summary_model.ainvoke.assert_awaited_once()
        self.assertTrue(response["audio_reply_accepted"])
        self.assertNotIn("_used_product_lookup", response)

    async def test_product_summary_preserves_requested_measurement_and_rejects_invented_value(self):
        summary_model = AsyncMock()
        summary_model.ainvoke.return_value = SimpleNamespace(
            content="The hatch diameter is 407 mm. The other diameters range from 900 mm to 1350 mm.",
        )
        result = await summarize_product_voice_reply(
            summary_model, question="What is the hatch diameter?", reply=ETERNO_REPLY, language="english",
        )
        self.assertEqual(result, "The hatch diameter is 407 millimetres.")

        summary_model.ainvoke.return_value = SimpleNamespace(content="Eterno tanks are 999 litres.")
        result = await summarize_product_voice_reply(
            summary_model, question="What capacities are available?", reply=ETERNO_REPLY, language="english",
        )
        self.assertIn("500 litres", result)
        self.assertNotIn("999", result)
        self.assertLess(len(result), len(ETERNO_REPLY))

        summary_model.ainvoke.side_effect = TimeoutError()
        result = await summarize_product_voice_reply(
            summary_model, question="What is the Eterno hatch diameter?", reply=ETERNO_REPLY, language="english",
        )
        self.assertEqual(result, "All tanks have a hatch diameter of 407 millimetres.")

    def test_speech_preserves_pauses_and_number_grouping(self):
        text = "Thanks for asking,\nlet me help.\n\n- Capacity: 1,000L\n- Pipe size: 16x20 mm\n- Height: 1.5 m"
        self.assertEqual(
            _speech_text(text, "english"),
            "Thanks for asking, let me help.\n\nCapacity: 1,000 litres. Pipe size: 16 by 20 millimetres. Height: 1.5 m.",
        )

    async def test_failed_synthesis_keeps_the_chat_response(self):
        def provider(request):
            self.assertEqual(request.url.host, "api.sarvam.ai")
            return httpx.Response(200, json={"audios": [base64.b64encode(b"RIFF").decode()]})

        response = await self.post_chat(voice=True, provider=provider)
        self.assertFalse(response["audio_reply_accepted"])

    async def test_hindi_synthesis_retries_once_before_wati_upload(self):
        calls = []

        async def provider(request):
            calls.append(request.url.host)
            if request.url.host == "api.sarvam.ai":
                payload = json.loads(await request.aread())
                self.assertEqual(payload["language_code"], "hi-IN")
                self.assertEqual(payload["speaker"], "aparna_hi_customer")
                if len(calls) == 1:
                    raise httpx.ReadTimeout("First synthesis timed out", request=request)
                return httpx.Response(200, json={"audios": [base64.b64encode(OPUS).decode()]})
            return httpx.Response(200, json={"result": True})

        response = await self.post_chat(voice=True, provider=provider, reply_text="आपका क्या सवाल है?")
        self.assertTrue(response["audio_reply_accepted"])
        self.assertEqual(calls, ["api.sarvam.ai", "api.sarvam.ai", "wati.example"])

    async def test_repeated_sarvam_timeout_leaves_the_text_response_available(self):
        calls = []

        def provider(request):
            calls.append(request.url.host)
            raise httpx.ReadTimeout("Sarvam timed out", request=request)

        response = await self.post_chat(voice=True, provider=provider)
        self.assertFalse(response["audio_reply_accepted"])
        self.assertEqual(calls, ["api.sarvam.ai", "api.sarvam.ai"])

    async def test_wati_upload_timeout_is_reported_as_unknown(self):
        def provider(request):
            if request.url.host == "api.sarvam.ai":
                return httpx.Response(200, json={"audios": [base64.b64encode(OPUS).decode()]})
            raise httpx.ReadTimeout("No acknowledgement from WATI", request=request)

        response = await self.post_chat(voice=True, provider=provider)
        self.assertIsNone(response["audio_reply_accepted"])
