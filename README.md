# Night Watch

Real-time bank rule-engine API for **Byte City AI Hackathon (RUET CSE Fest 2K27), Mission 01**.

## Stack
- **Language / Framework:** Python 3.12, FastAPI, Uvicorn (`--workers 1`), HTTPX, Pytest
- **Architecture:** Single-process, single-worker, in-memory per-session state (`app/session.py`), hand-written raw-body JSON validation (`app/validate.py`, never returning `422`), generic feature engine driven by `feature_registry.json` (`app/facts.py`), strict rule evaluator (`app/rules.py`), banking ledger/holds/freeze/verdict pipeline (`app/engine.py`), and dual deterministic+LLM rule compiler (`app/compiler/`).

## Setup & Local Run
```bash
python -m venv .venv
# Windows: .venv\Scripts\activate
# Linux/macOS: source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env  # optional: set LLM_API_KEY for LLM compiler fallback

uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 1
```

## Testing & Replay
```bash
pytest -v
python tools/replay.py --url http://127.0.0.1:8000
```

## Docker Deployment
```bash
docker build -t nightwatch .
docker run -p 8000:8000 -e PORT=8000 nightwatch
```
Always run with `--workers 1` so per-session in-memory state stays in a single process.

## AI Tools Used
- **Development assistant:** Antigravity with **Gemini 4 Hydrogen (Medium)** for architecture planning, implementation, and test generation.
- **Runtime rule-compiler fallback (optional):** Provider-agnostic REST client (`app/compiler/llm.py`) supporting `gemini`, `anthropic`, and `openai` via `LLM_PROVIDER` / `LLM_API_KEY` / `LLM_MODEL` (default `gemini-3.5-flash-lite`; degrades gracefully to deterministic parser when `LLM_API_KEY` is unset).
