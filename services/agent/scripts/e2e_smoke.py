"""End-to-end smoke test against a running SIFT server (local or production).

Usage:
    SIFT_SMOKE_TOKEN=... uv run python scripts/e2e_smoke.py https://sift.example.com

The token comes from the environment so it never appears in shell history or `ps`.
Against the real Claude runner this sends two short messages (counts against the plan).
"""

from __future__ import annotations

import json
import os
import sys
import time
import uuid
from typing import Any

import httpx


class SmokeFailure(Exception):
    pass


def check(condition: bool, message: str) -> None:
    if not condition:
        raise SmokeFailure(message)
    print(f"  ok  {message}")


def turn_body(text: str) -> dict[str, Any]:
    return {
        "text": text,
        "client_message_id": str(uuid.uuid4()),
        "client_context": {"tz": "UTC", "now": None, "locale": "en_US"},
    }


def run_turn(http: httpx.Client, cid: str, text: str) -> tuple[dict[str, Any], list[float]]:
    """Start a turn, stream it, return (terminal event data, delta arrival times)."""
    started = http.post(f"/v1/conversations/{cid}/turns", json=turn_body(text))
    check(started.status_code == 202, f"POST turn is 202 (got {started.status_code})")
    turn_id = started.json()["turn_id"]
    delta_times: list[float] = []
    event_type, last_seq = None, 0
    terminal: dict[str, Any] | None = None
    with http.stream("GET", f"/v1/turns/{turn_id}/events", timeout=httpx.Timeout(10, read=60)) as r:
        check(r.status_code == 200, "events stream opens")
        check(r.headers.get("content-type", "").startswith("text/event-stream"), "SSE type")
        for line in r.iter_lines():
            if line.startswith("event:"):
                event_type = line[6:].strip()
            elif line.startswith("id:"):
                seq = int(line[3:].strip())
                if seq != last_seq + 1:
                    raise SmokeFailure(f"gap in seq: {last_seq} then {seq}")
                last_seq = seq
            elif line.startswith("data:"):
                data = json.loads(line[5:].strip())
                if event_type == "delta":
                    delta_times.append(time.monotonic())
                elif event_type in ("done", "error"):
                    terminal = {"type": event_type, **data}
    if terminal is None:
        raise SmokeFailure("stream ended without a terminal event")
    print(f"  ok  {last_seq} events, seq without gaps, ended with {terminal['type']}")
    return terminal, delta_times


def main() -> int:
    if len(sys.argv) != 2:
        print(__doc__)
        return 2
    base_url = sys.argv[1].rstrip("/")
    token = os.environ.get("SIFT_SMOKE_TOKEN", "")
    if not token:
        print("Set SIFT_SMOKE_TOKEN to the server's SIFT_API_TOKEN.")
        return 2
    headers = {"Authorization": f"Bearer {token}"}
    cid = str(uuid.uuid4())
    print(f"SIFT smoke test against {base_url}")
    try:
        with httpx.Client(base_url=base_url, headers=headers, timeout=30) as http:
            health = httpx.get(f"{base_url}/healthz", timeout=10)
            check(health.status_code == 200, "/healthz is 200")
            anonymous = httpx.get(f"{base_url}/v1/status", timeout=10)
            check(anonymous.status_code == 401, "/v1/status without a token is 401")
            status = http.get("/v1/status").json()
            print(
                f"      runner={status['runner']} model={status['model']}"
                f" auth={status['claude_auth']} cli={status['cli_version']}"
                f" revision={status['revision']}"
            )
            fake = status["runner"] == "fake"

            first_prompt = (
                "!slow 2" if fake else "Count from 1 to 60, one number per line. Only numbers."
            )
            done, deltas = run_turn(http, cid, first_prompt)
            check(done["type"] == "done", f"first turn ends with done ({done.get('code', 'ok')})")
            check(len(deltas) >= 5, f"at least 5 deltas streamed (got {len(deltas)})")
            spread = deltas[-1] - deltas[0] if deltas else 0
            check(spread >= 0.5, f"deltas arrive over time, not in one burst ({spread:.2f} s)")
            if not fake:
                check("60" in done["text"], "the reply counts to 60")

            second_prompt = (
                "!recall" if fake else "What was the last number you wrote? Reply with it only."
            )
            done, _ = run_turn(http, cid, second_prompt)
            check(done["type"] == "done", f"second turn ends with done ({done.get('code', 'ok')})")
            expected = "previous message" if fake else "60"
            check(expected in done["text"], f"the conversation remembers ({done['text']!r})")

            last_run = http.get("/v1/status").json()["last_run"]
            tools = last_run["tools"] if last_run is not None else None
            check(
                tools is not None and all(name.startswith("mcp__sift__") for name in tools),
                f"the agent had only SIFT's read-only tools ({len(tools or [])})",
            )
            if status["claude_auth"] == "subscription" and not fake:
                check(last_run["api_key_source"] == "none", "billed to the Claude subscription")

            detail = http.get(f"/v1/conversations/{cid}").json()
            check(len(detail["messages"]) == 4, "history has 4 messages")
            check(http.delete(f"/v1/conversations/{cid}").status_code == 204, "delete is 204")
            check(http.get(f"/v1/conversations/{cid}").status_code == 404, "deleted for good")
    except (SmokeFailure, httpx.HTTPError, KeyError, ValueError) as exc:
        print(f"FAIL {exc}")
        return 1
    print("PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
