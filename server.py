#
# Copyright (c) 2025, Daily
#
# SPDX-License-Identifier: BSD 2-Clause License
#

import argparse
import json
import os

import uvicorn
from dotenv import load_dotenv
from fastapi import FastAPI, WebSocket
from fastapi.middleware.cors import CORSMiddleware
from starlette.responses import HTMLResponse

from bot import run_bot

load_dotenv(override=True)

app = FastAPI()


def _browser_cors_origins() -> list[str]:
    """Origins allowed to make credentialed browser requests.

    Twilio's webhook and media stream are server-to-server and do not use
    CORS, so the default is no browser access. A wildcard is rejected because
    credentialed CORS must not reflect an arbitrary Origin.
    """
    configured = os.getenv("CORS_ALLOWED_ORIGINS", "")
    origins = []
    for part in configured.split(","):
        origin = part.strip().rstrip("/")
        if not origin:
            continue
        if "*" in origin:
            raise ValueError(
                "CORS_ALLOWED_ORIGINS must list explicit origins "
                "(for example https://app.example.com). "
                "Wildcards are not allowed when credentials are enabled."
            )
        origins.append(origin)
    return origins


# Credentialed responses are limited to this list. Never pair "*" with
# allow_credentials: that combination echoes whatever Origin the browser sends.
_cors_origins = _browser_cors_origins()
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_credentials=bool(_cors_origins),
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.post("/")
async def start_call():
    print("POST TwiML")
    return HTMLResponse(content=open("templates/streams.xml").read(), media_type="application/xml")


@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    await websocket.accept()
    start_data = websocket.iter_text()
    await start_data.__anext__()
    call_data = json.loads(await start_data.__anext__())
    print(call_data, flush=True)
    stream_sid = call_data["start"]["streamSid"]
    print("WebSocket connection accepted")
    await run_bot(websocket, stream_sid, app.state.testing)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Pipecat Twilio Chatbot Server")
    parser.add_argument(
        "-t", "--test", action="store_true", default=False, help="set the server in testing mode"
    )
    args, _ = parser.parse_known_args()

    app.state.testing = args.test

    uvicorn.run(app, host="0.0.0.0", port=8765)