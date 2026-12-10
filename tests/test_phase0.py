from fastapi.testclient import TestClient

from app.main import app

client = TestClient(app)


def test_health():
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json() == {"status": "ok"}


def test_decide_malformed_json():
    r = client.post("/decide", content=b"{not-json", headers={"Content-Type": "application/json"})
    assert r.status_code == 400
    assert r.json() == {"error": "MALFORMED_JSON"}


def test_decide_valid_session_start_ack():
    payload = {
        "session_id": "S-001",
        "seq": 1,
        "type": "SESSION_START",
        "ts": "2026-12-10T22:30:00+06:00",
        "config": {
            "night_start": "2026-12-10T22:30:00+06:00",
            "night_end": "2026-12-11T04:00:00+06:00",
            "hold_capacity_per_hour": 5,
            "gap_timeout_ms": 1500,
            "accounts": [{"account_id": "A-1", "customer_id": "C-1", "balance": 1000}],
            "rules": {
                "version": "R-1",
                "default": {"decision": "APPROVE", "reason": "NONE"},
                "rules": [],
            },
        },
    }
    r = client.post("/decide", json=payload)
    assert r.status_code == 200
    assert r.json() == {
        "decision": "ACK",
        "reason_codes": ["NONE"],
        "matched_rules": [],
        "actions": [],
    }
