"""
BureauFlow voice server.

FastAPI app for Twilio Media Streams + Pipecat. Routes:
- GET  /health               -> liveness probe
- POST /incoming             -> Twilio voice webhook returns streams.xml
- WS   /ws                   -> bidirectional Twilio Media Stream
"""

import argparse
import json
import os
from pathlib import Path

import uvicorn
from bot import run_bot
from fastapi import FastAPI, Request, WebSocket
from fastapi.middleware.cors import CORSMiddleware
from starlette.responses import HTMLResponse, JSONResponse, Response

app = FastAPI(title="BureauFlow voice")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/health")
async def health():
    """Liveness probe used by Helper's uptime watcher and Hetzner monitoring."""
    return JSONResponse({"status": "ok", "service": "bureauflow-voice"})


@app.post("/incoming")
async def incoming_call(request: Request):
    """
    Twilio voice webhook. Returns TwiML that opens a Media Stream to /ws.

    The Twilio number's voice URL must be set to https://voice.bureauflow.de/incoming.
    """
    form = await request.form()
    called_number = form.get("Called", "")
    caller_number = form.get("From", "")
    public_host = os.getenv("PUBLIC_HOST", "voice.bureauflow.de")

    twiml = f"""<?xml version="1.0" encoding="UTF-8"?>
<Response>
  <Connect>
    <Stream url="wss://{public_host}/ws">
      <Parameter name="called_number" value="{called_number}"/>
      <Parameter name="caller_number" value="{caller_number}"/>
    </Stream>
  </Connect>
</Response>"""

    return Response(content=twiml, media_type="application/xml")


# Backward-compat with the upstream Pipecat template that POSTs to /
@app.post("/")
async def start_call_root():
    template_path = Path(__file__).parent / "templates" / "streams.xml"
    if template_path.exists():
        return HTMLResponse(content=template_path.read_text(), media_type="application/xml")
    # Fall back to the /incoming TwiML
    public_host = os.getenv("PUBLIC_HOST", "voice.bureauflow.de")
    twiml = f'<?xml version="1.0" encoding="UTF-8"?><Response><Connect><Stream url="wss://{public_host}/ws"/></Connect></Response>'
    return Response(content=twiml, media_type="application/xml")


@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    await websocket.accept()
    start_data = websocket.iter_text()
    await start_data.__anext__()
    call_data = json.loads(await start_data.__anext__())
    stream_sid = call_data["start"]["streamSid"]

    # Twilio passes custom <Parameter> values inside start.customParameters
    custom_params = call_data["start"].get("customParameters", {})
    called_number = custom_params.get("called_number") or call_data["start"].get("to")

    await run_bot(websocket, stream_sid, app.state.testing, called_number=called_number)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="BureauFlow voice server")
    parser.add_argument("-t", "--test", action="store_true", default=False, help="testing mode")
    args, _ = parser.parse_known_args()

    app.state.testing = args.test

    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("PORT", "8765")))
