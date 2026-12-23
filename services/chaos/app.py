"""Chaos service — Phase 0 health stub."""

import os
import time

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

STARTED_AT = time.monotonic()
NODE_NAME = os.environ.get("NODE_NAME", "chaos")
MODE = os.environ.get("MODE", "resilient")

app = FastAPI(title="payrecon-chaos")
app.add_middleware(
    CORSMiddleware,
    allow_origin_regex=r"^https?://(localhost|127\.0\.0\.1)(:\d+)?$",
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/health")
def health() -> dict[str, object]:
    return {
        "status": "ok",
        "service": "chaos",
        "node": NODE_NAME,
        "mode": MODE,
        "pid": os.getpid(),
        "uptime": round(time.monotonic() - STARTED_AT, 3),
    }
