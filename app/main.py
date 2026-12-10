"""Night Watch FastAPI entrypoint."""

from __future__ import annotations

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.compiler import compile_ruleset
from app.engine import make_processor
from app.session import SessionManager
from app.validate import ValidationError, parse_and_validate

app = FastAPI(title="Night Watch", docs_url=None, redoc_url=None, openapi_url=None)
session_manager = SessionManager(processor=make_processor(compile_ruleset))


@app.exception_handler(RequestValidationError)
async def _validation_exc_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    return JSONResponse(status_code=400, content={"error": "MALFORMED_JSON"})


@app.exception_handler(StarletteHTTPException)
async def _http_exc_handler(request: Request, exc: StarletteHTTPException) -> JSONResponse:
    return JSONResponse(status_code=exc.status_code, content={"error": str(exc.detail)})


@app.api_route("/health", methods=["GET", "HEAD"])
async def health() -> JSONResponse:
    return JSONResponse(status_code=200, content={"status": "ok"})


@app.post("/decide")
async def decide(request: Request) -> JSONResponse:
    raw = await request.body()
    try:
        event = parse_and_validate(raw)
        status, body = await session_manager.handle_event(event)
    except ValidationError as exc:
        return JSONResponse(status_code=exc.status, content={"error": exc.code})

    return JSONResponse(status_code=status, content=body)
