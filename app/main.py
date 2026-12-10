"""Night Watch FastAPI entrypoint."""

from __future__ import annotations

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.validate import ValidationError, parse_and_validate

app = FastAPI(title="Night Watch", docs_url=None, redoc_url=None, openapi_url=None)

ACK_RESPONSE = {
    "decision": "ACK",
    "reason_codes": ["NONE"],
    "matched_rules": [],
    "actions": [],
}


@app.exception_handler(RequestValidationError)
async def _validation_exc_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    return JSONResponse(status_code=400, content={"error": "MALFORMED_JSON"})


@app.exception_handler(StarletteHTTPException)
async def _http_exc_handler(request: Request, exc: StarletteHTTPException) -> JSONResponse:
    return JSONResponse(status_code=exc.status_code, content={"error": str(exc.detail)})


@app.get("/health")
async def health() -> JSONResponse:
    return JSONResponse(status_code=200, content={"status": "ok"})


@app.post("/decide")
async def decide(request: Request) -> JSONResponse:
    raw = await request.body()
    try:
        _event = parse_and_validate(raw)
    except ValidationError as exc:
        return JSONResponse(status_code=exc.status, content={"error": exc.code})

    # Phase 0: return plain ACK for every valid event.
    return JSONResponse(status_code=200, content=ACK_RESPONSE)
