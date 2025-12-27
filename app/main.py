from __future__ import annotations

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from .routers.jobs import router as jobs_router


def create_app() -> FastAPI:
    app = FastAPI(title="NotesCrafter-like API", version="0.1.0")

    # Local dev: allow Vite dev server
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    app.include_router(jobs_router)

    return app


app = create_app()
