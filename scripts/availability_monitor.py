"""Public, read-only JARVIS readiness probe; never log response bodies."""
import http.client
import json
import math
import os
from pathlib import Path
import socket
import ssl
import statistics
import time
import urllib.error
import urllib.request
from dataclasses import dataclass

DELAYS = (5, 15)
TIMEOUT = 60
REMINDER = 3600
MAX_AGE = 24 * 3600
LIMIT = 65536
CATEGORIES = {
    "ready", "configuration", "storage_permission", "storage_unreachable",
    "storage", "contact_memory", "not_ready", "invalid_response",
    "http_4xx", "http_5xx", "http_other", "dns", "timeout", "tls", "network",
}


@dataclass(frozen=True)
class Result:
    category: str
    elapsed_ms: int
    status: int | None = None

    @property
    def ok(self):
        return self.category == "ready"


def classify(status, payload):
    """Read only known readiness flags; do not expose raw values."""
    if status not in (200, 503):
        if 400 <= status < 500:
            return "http_4xx"
        if 500 <= status < 600:
            return "http_5xx"
        return "http_other"
    if not isinstance(payload, dict):
        return "invalid_response" if status == 200 else "http_5xx"
    if payload.get("configured") is False:
        return "configuration"
    if payload.get("storage_available") is False:
        error = payload.get("storage_error")
        if error == "authentication_or_permission_failed":
            return "storage_permission"
        if error == "database_unreachable":
            return "storage_unreachable"
        return "storage"
    if payload.get("contact_memory_ready") is False:
        return "contact_memory"
    if (status == 200 and payload.get("configured") is True
            and payload.get("storage_available") is True):
        return "ready"
    return "not_ready" if status == 503 else "invalid_response"


def read_payload(response):
    try:
        return decode_payload(response.read(LIMIT + 1))
    except (ValueError, UnicodeError, RecursionError):
        return None


def decode_payload(raw):
    if len(raw) > LIMIT:
        return None
    return json.loads(raw)


def network_category(error):
    reason = error.reason if isinstance(error, urllib.error.URLError) else error
    if isinstance(reason, socket.gaierror):
        return "dns"
    if isinstance(reason, (TimeoutError, socket.timeout)):
        return "timeout"
    if isinstance(reason, ssl.SSLError):
        return "tls"
    return "network"


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def probe(url):
    start = time.monotonic()
    status = None
    try:
        request = urllib.request.Request(url, headers={"Accept": "application/json",
                                                        "User-Agent": "JARVIS-availability/2"})
        opener = urllib.request.build_opener(NoRedirect)
        try:
            with opener.open(request, timeout=TIMEOUT) as response:
                status = response.status
                category = classify(status, read_payload(response))
        except urllib.error.HTTPError as error:
            with error:
                status = error.code
                category = classify(status, read_payload(error) if status == 503 else None)
    except (urllib.error.URLError, OSError, http.client.HTTPException) as error:
        category = network_category(error)
    return Result(category, round((time.monotonic() - start) * 1000), status)


def check(url, probe_fn=probe, sleep_fn=time.sleep):
    attempts = []
    for attempt in range(len(DELAYS) + 1):
        result = probe_fn(url)
        attempts.append(result)
        print(f"Attempt {attempt + 1}: {result.category}; HTTP {result.status or '-'}; "
              f"{result.elapsed_ms} ms", flush=True)
        if result.ok:
            break
        if attempt < len(DELAYS):
            sleep_fn(DELAYS[attempt])
    return attempts


def number(value):
    return type(value) in (int, float) and -1e100 < value < 1e100 and math.isfinite(value)


def clean_state(raw, now):
    """Treat cache as optional and untrusted, never as proof of readiness."""
    empty = {"samples": [], "incident": None}
    if not isinstance(raw, dict):
        return empty
    updated = raw.get("updated")
    if not number(updated) or not 0 <= now - updated <= MAX_AGE:
        return empty
    samples = raw.get("samples")
    if isinstance(samples, list):
        empty["samples"] = [int(v) for v in samples[-12:]
                            if number(v) and 0 <= v <= 360000]
    incident = raw.get("incident")
    if isinstance(incident, dict):
        started, last = incident.get("started"), incident.get("last_alert")
        category = incident.get("category")
        if (number(started) and number(last) and 0 <= started <= last <= now
                and isinstance(category, str) and category in CATEGORIES - {"ready"}):
            empty["incident"] = {"started": started, "last_alert": last,
                                 "category": category}
    return empty


def evaluate(previous, attempts, now):
    state = clean_state(previous, now)
    result = attempts[-1]
    incident = state["incident"]
    samples = state["samples"]
    baseline = statistics.median(samples) if samples else None
    alert = False
    slow = False
    if result.ok:
        slow = result.elapsed_ms >= 3000 or (
            len(samples) >= 3 and result.elapsed_ms >= 1000
            and result.elapsed_ms >= 2 * baseline)
        if incident:
            message = f"RECOVERED after {int((now - incident['started']) / 60)} min since first failed check"
        elif len(attempts) > 1:
            message = "READY after retry (transient failure)"
        else:
            message = "READY"
        state["incident"] = None
        samples.append(result.elapsed_ms)
        state["samples"] = samples[-12:]
    else:
        if not incident:
            message, alert = "OUTAGE: first failed check", True
            incident = {"started": now, "last_alert": now, "category": result.category}
        elif result.category != incident["category"] or now - incident["last_alert"] >= REMINDER:
            message, alert = "OUTAGE: changed cause or hourly reminder", True
            incident.update(last_alert=now, category=result.category)
        else:
            message = "OUTAGE: ongoing; duplicate notification suppressed"
        state["incident"] = incident
    state["updated"] = now
    return state, message, alert, slow, baseline


def load_state(path):
    try:
        raw = path.read_bytes()
        return json.loads(raw) if len(raw) <= LIMIT else None
    except (OSError, ValueError):
        return None


def main():
    path = Path(os.environ["MONITOR_STATE"])
    attempts = check(os.environ["READY_URL"])
    state, message, alert, slow, baseline = evaluate(load_state(path), attempts, time.time())
    result = attempts[-1]
    saved = False
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_suffix(".tmp")
        temp.write_text(json.dumps(state), encoding="utf-8")
        temp.replace(path)
        saved = True
    except OSError:
        print("::warning::Monitor state could not be written; deduplication unavailable.")
        alert = not result.ok
    lines = [
        "## JARVIS availability",
        f"**{message}**",
        f"- Final diagnosis: {result.category}",
        f"- HTTP status: {result.status or 'none'}",
        f"- Attempts: {len(attempts)}",
        f"- Final response latency: {result.elapsed_ms} ms",
        f"- Median of previous successful samples: {round(baseline) if baseline is not None else 'n/a'} ms",
        f"- Latency warning: {'yes' if slow else 'no'}",
    ]
    for i, attempt in enumerate(attempts, 1):
        lines.append(f"- Attempt {i}: {attempt.category}, HTTP {attempt.status or 'none'}, {attempt.elapsed_ms} ms")
    if not result.ok:
        lines.append("- Readiness is FAILED even if a duplicate alert was suppressed.")
        print(f"::warning::{message}; {result.category}")
    elif slow or len(attempts) > 1 or message.startswith("RECOVERED"):
        print(f"::notice::{message}; latency {result.elapsed_ms} ms; slow={slow}")
    print("\n".join(lines))
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as out:
        out.write("\n".join(lines) + "\n")
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
        out.write(f"alert={str(alert).lower()}\nready={str(result.ok).lower()}\nstate_written={str(saved).lower()}\n")


if __name__ == "__main__":
    main()
