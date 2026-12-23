"""Reconciler service — Phase 0 health stub."""

import os
import time

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

STARTED_AT = time.monotonic()
NODE_NAME = os.environ.get("NODE_NAME", "reconciler")
MODE = os.environ.get("MODE", "resilient")

app = FastAPI(title="payrecon-reconciler")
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
        "service": "reconciler",
        "node": NODE_NAME,
        "mode": MODE,
        "pid": os.getpid(),
        "uptime": round(time.monotonic() - STARTED_AT, 3),
    }
