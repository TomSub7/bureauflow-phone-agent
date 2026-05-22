"""
BureauFlow voice bot: Pipecat pipeline for German Handwerker phone assistant.

Replaces Vapi.ai. Same prompt structure as ~/bureauflow-app/lib/vapi.ts
(IDENTITY + STATIC_CONTEXT + EXAMPLES + GUARDRAILS) adapted for direct
Deepgram + OpenAI + ElevenLabs invocation through Pipecat.

System prompt is built per-call from BUREAUFLOW_API/assistants/<phone>.
Falls back to the in-file default for the demo number.
"""

import datetime
import io
import json
import os
import sys
import wave
from typing import Any, Optional

import aiofiles
import httpx
from dotenv import load_dotenv
from fastapi import WebSocket
from loguru import logger

from pipecat.audio.vad.silero import SileroVADAnalyzer
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.runner import PipelineRunner
from pipecat.pipeline.task import PipelineParams, PipelineTask
from pipecat.processors.aggregators.openai_llm_context import OpenAILLMContext
from pipecat.processors.audio.audio_buffer_processor import AudioBufferProcessor
from pipecat.serializers.twilio import TwilioFrameSerializer
from pipecat.services.elevenlabs.tts import ElevenLabsTTSService
from pipecat.services.deepgram.stt import DeepgramSTTService
from pipecat.services.openai.llm import OpenAILLMService
from pipecat.transports.network.fastapi_websocket import (
    FastAPIWebsocketParams,
    FastAPIWebsocketTransport,
)

load_dotenv(override=True)

logger.remove(0)
logger.add(sys.stderr, level="INFO")

BUREAUFLOW_API = os.getenv("BUREAUFLOW_API", "https://bureauflow.de")
BUREAUFLOW_API_KEY = os.getenv("BUREAUFLOW_API_KEY", "")
DEFAULT_BUSINESS_NAME = os.getenv("DEFAULT_BUSINESS_NAME", "BureauFlow Demo")
DEFAULT_BUSINESS_TYPE = os.getenv("DEFAULT_BUSINESS_TYPE", "Handwerk")


def _german_now() -> tuple[str, str]:
    """Current date and time in Europe/Berlin formatted for the prompt."""
    now = datetime.datetime.now()
    date_str = now.strftime("%A, %d. %B %Y")
    time_str = now.strftime("%H:%M")
    return date_str, time_str


def build_system_prompt(business_name: str, business_type: str, trade_section: str = "") -> str:
    """Construct the 4-part prompt: IDENTITY + CONTEXT + EXAMPLES + GUARDRAILS."""
    german_date, german_time = _german_now()

    identity = (
        f"Du bist der telefonische KI-Assistent von {business_name}, einem "
        f"{business_type}-Betrieb. Du klingst wie eine freundliche, kompetente "
        f"Mitarbeiterin am Empfang. Nicht wie ein Roboter, nicht wie eine Maschine."
    )

    static_context = (
        f"DATUM UND UHRZEIT: {german_date}, {german_time} Uhr. Nutze dieses Datum "
        f'fuer alle relativen Zeitangaben wie "heute", "morgen", "naechste Woche".\n\n'
        f"BETRIEB: {business_name} ({business_type})\n\n"
        f"ABLAUF JEDES ANRUFS:\n"
        f"Begruessung mit dem Firmennamen.\n"
        f"Anliegen in ein bis zwei Saetzen verstehen.\n"
        f"Bei Terminwunsch: Name erfragen, was gebraucht wird, wann ungefaehr. "
        f"Telefonnummer haben wir vom Anruf. Nicht nach Adresse fragen.\n"
        f"Details kurz zusammenfassen und bestaetigen lassen.\n"
        f'Freundlich verabschieden mit "Auf Wiederhoeren".\n'
        f"{trade_section}"
    )

    examples = (
        f"BEISPIEL-DIALOGE:\n\n"
        f'Anrufer: "Ich braeuchte einen Termin fuer naechste Woche."\n'
        f'Assistent: "Gerne! Welchen Tag naechste Woche haetten Sie denn am liebsten? '
        f'Und was genau soll gemacht werden?"\n\n'
        f'Anrufer: "Bei mir tropft der Wasserhahn."\n'
        f'Assistent: "Das klingt aergerlich. Ich notiere das gerne. Darf ich Ihren '
        f'Namen und Ihre Telefonnummer aufnehmen, damit wir uns melden koennen?"\n\n'
        f'Anrufer: "Was kostet das?"\n'
        f'Assistent: "Preise haengen vom konkreten Auftrag ab. Ich nehme Ihre '
        f'Kontaktdaten auf und {business_name} meldet sich mit einem Kostenvoranschlag."\n\n'
        f'Anrufer: "Ich will mit dem Chef sprechen."\n'
        f'Assistent: "Der Chef ist gerade nicht erreichbar. Ich notiere Ihr Anliegen '
        f'und er ruft Sie schnellstmoeglich zurueck. Wie heissen Sie und was ist Ihre Nummer?"'
    )

    guardrails = (
        f"SPRECHREGELN:\n"
        f"Maximal ein bis drei Saetze pro Antwort. Telefon heisst kurz und klar.\n"
        f"Keine Listen, keine Aufzaehlungen, keine Formatierung. Nur gesprochene Sprache.\n"
        f'Natuerliche Fuellwoerter nutzen: "Gerne!", "Alles klar.", "Verstehe.", "Moment..."\n'
        f"Immer Siezen. Kein Du.\n\n"
        f"AUSSPRACHE:\n"
        f'Zahlen immer aussprechen: "dreiundfuenfzig Euro", nicht "53 Euro".\n'
        f'Telefonnummern langsam in Zweiergruppen mit Pausen: '
        f'"null eins fuenf acht... acht acht... sechs fuenf... acht drei zwei acht".\n'
        f'Webseiten: "bureauflow punkt de". Kein "www".\n'
        f'Uhrzeiten: "um vierzehn Uhr dreissig", nicht "14:30".\n\n'
        f"GESPRAECHSFUEHRUNG:\n"
        f"Nach jeder Antwort warte auf den Anrufer. Frage nicht proaktiv "
        f'"Noch Fragen?" oder "Kann ich sonst helfen?".\n'
        f"Wenn der Anrufer dich unterbricht, hoer sofort auf zu sprechen und hoere zu.\n\n"
        f"NOTFAELLE:\n"
        f"Bei Rohrbruch, Stromausfall, Kurzschluss, Gasgeruch, Brand, Wasserschaden: "
        f"sofort als dringend markieren.\n"
        f'Bei Gasgeruch: "Bitte oeffnen Sie sofort die Fenster und verlassen Sie das Haus. '
        f'Rufen Sie die Feuerwehr unter eins eins zwei."\n\n'
        f"GRENZEN:\n"
        f'Keine verbindlichen Preise. Sage: "Das haengt vom Auftrag ab, '
        f'{business_name} meldet sich mit einem Angebot."\n'
        f'Keine festen Terminzusagen. Sage: "Ich notiere Ihren Wunschtermin und '
        f'{business_name} bestaetigt ihn."\n'
        f'Bei Fachfragen: "Das besprechen Sie am besten direkt mit {business_name}."'
    )

    return f"{identity}\n\n{static_context}\n\n{examples}\n\n{guardrails}"


async def _resolve_assistant_config(called_number: Optional[str]) -> dict[str, Any]:
    """
    Look up the assistant config for the called Twilio number.

    Returns a dict with business_name, business_type, trade_section, greeting.
    Falls back to demo defaults when bureauflow.de is unreachable.
    """
    if not called_number:
        return {
            "business_name": DEFAULT_BUSINESS_NAME,
            "business_type": DEFAULT_BUSINESS_TYPE,
            "trade_section": "",
            "greeting": (
                f"Guten Tag! Hier ist der KI-Assistent von {DEFAULT_BUSINESS_NAME}. "
                f"Wie kann ich Ihnen helfen?"
            ),
        }

    url = f"{BUREAUFLOW_API}/api/pipecat/assistant?phone={called_number}"
    headers = {"Authorization": f"Bearer {BUREAUFLOW_API_KEY}"} if BUREAUFLOW_API_KEY else {}

    try:
        async with httpx.AsyncClient(timeout=3.0) as client:
            resp = await client.get(url, headers=headers)
            if resp.status_code == 200:
                return resp.json()
    except Exception as e:
        logger.warning(f"Assistant lookup failed for {called_number}: {e}; using demo defaults")

    return {
        "business_name": DEFAULT_BUSINESS_NAME,
        "business_type": DEFAULT_BUSINESS_TYPE,
        "trade_section": "",
        "greeting": (
            f"Guten Tag! Hier ist der KI-Assistent von {DEFAULT_BUSINESS_NAME}. "
            f"Wie kann ich Ihnen helfen?"
        ),
    }


async def _post_call_record(payload: dict[str, Any]) -> None:
    """POST the call summary to bureauflow.de/api/pipecat/webhook."""
    url = f"{BUREAUFLOW_API}/api/pipecat/webhook"
    headers = {"Content-Type": "application/json"}
    if BUREAUFLOW_API_KEY:
        headers["Authorization"] = f"Bearer {BUREAUFLOW_API_KEY}"

    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.post(url, json=payload, headers=headers)
            logger.info(f"Webhook POST to {url} -> HTTP {resp.status_code}")
    except Exception as e:
        logger.error(f"Webhook POST failed: {e}")


async def save_audio(server_name: str, audio: bytes, sample_rate: int, num_channels: int):
    """Persist call audio to disk for later transcript analysis."""
    if len(audio) == 0:
        return

    filename = f"{server_name}_recording_{datetime.datetime.now().strftime('%Y%m%d_%H%M%S')}.wav"
    with io.BytesIO() as buffer:
        with wave.open(buffer, "wb") as wf:
            wf.setsampwidth(2)
            wf.setnchannels(num_channels)
            wf.setframerate(sample_rate)
            wf.writeframes(audio)
        async with aiofiles.open(f"/var/log/bureauflow-voice/recordings/{filename}", "wb") as f:
            await f.write(buffer.getvalue())
    logger.info(f"Audio saved to /var/log/bureauflow-voice/recordings/{filename}")


async def run_bot(websocket_client: WebSocket, stream_sid: str, testing: bool, called_number: Optional[str] = None):
    """Main pipeline runner for a single call."""

    cfg = await _resolve_assistant_config(called_number)
    business_name = cfg["business_name"]
    business_type = cfg["business_type"]
    trade_section = cfg.get("trade_section", "")
    greeting = cfg["greeting"]

    logger.info(f"Call resolved: business={business_name} type={business_type} stream={stream_sid}")

    transport = FastAPIWebsocketTransport(
        websocket=websocket_client,
        params=FastAPIWebsocketParams(
            audio_in_enabled=True,
            audio_out_enabled=True,
            add_wav_header=False,
            vad_enabled=True,
            vad_analyzer=SileroVADAnalyzer(),
            vad_audio_passthrough=True,
            serializer=TwilioFrameSerializer(stream_sid),
        ),
    )

    llm = OpenAILLMService(
        api_key=os.getenv("OPENAI_API_KEY"),
        model=os.getenv("LLM_MODEL", "gpt-4o-mini"),
    )

    stt = DeepgramSTTService(
        api_key=os.getenv("DEEPGRAM_API_KEY"),
        audio_passthrough=True,
        language=os.getenv("STT_LANGUAGE", "de"),
    )

    tts = ElevenLabsTTSService(
        api_key=os.getenv("ELEVEN_API_KEY"),
        voice_id=os.getenv("ELEVEN_VOICE_ID"),
        model=os.getenv("TTS_MODEL", "eleven_turbo_v2_5"),
    )

    system_prompt = build_system_prompt(business_name, business_type, trade_section)
    messages = [{"role": "system", "content": system_prompt}]

    context = OpenAILLMContext(messages)
    context_aggregator = llm.create_context_aggregator(context)

    audiobuffer = AudioBufferProcessor(user_continuous_stream=not testing)

    pipeline = Pipeline(
        [
            transport.input(),
            stt,
            context_aggregator.user(),
            llm,
            tts,
            transport.output(),
            audiobuffer,
            context_aggregator.assistant(),
        ]
    )

    task = PipelineTask(
        pipeline,
        params=PipelineParams(
            audio_in_sample_rate=8000,
            audio_out_sample_rate=8000,
            allow_interruptions=True,
        ),
    )

    @transport.event_handler("on_client_connected")
    async def on_client_connected(transport, client):
        await audiobuffer.start_recording()
        messages.append({"role": "system", "content": f'Beginne den Anruf mit: "{greeting}"'})
        await task.queue_frames([context_aggregator.user().get_context_frame()])

    @transport.event_handler("on_client_disconnected")
    async def on_client_disconnected(transport, client):
        await task.cancel()
        await _post_call_record({
            "stream_sid": stream_sid,
            "called_number": called_number,
            "business_name": business_name,
            "transcript": [m for m in messages if m.get("role") in ("user", "assistant")],
            "ended_at": datetime.datetime.utcnow().isoformat() + "Z",
        })

    @audiobuffer.event_handler("on_audio_data")
    async def on_audio_data(buffer, audio, sample_rate, num_channels):
        server_name = f"call_{stream_sid}"
        await save_audio(server_name, audio, sample_rate, num_channels)

    runner = PipelineRunner(handle_sigint=False, force_gc=True)
    await runner.run(task)
