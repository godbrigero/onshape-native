"""Browser-session transport. No Onshape keys, cookies, or HMAC in this package."""
from dataclasses import dataclass, field
from pathlib import Path
import base64
import fnmatch
import os
from urllib.parse import urlsplit
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import json
from collections.abc import Mapping
from typing import Any

import httpx

from .config import load_config, runtime_dir
from .diagnostics import DiagnosticError


class OnshapeError(DiagnosticError):
    def __init__(self, message, *, status=None, rate_limit=None, response_excerpt=""):
        super().__init__(message)
        self.status = status
        self.rate_limit = rate_limit
        self.response_excerpt = response_excerpt


def rate_metadata(headers: Mapping[str, str | None], *, method: str | None = None,
                  resource: str | None = None) -> dict[str, Any]:
    headers = {k.lower(): v for k, v in headers.items()}
    raw = headers.get("retry-after")
    observed = datetime.now(timezone.utc)
    seconds, resume = None, None
    if isinstance(raw, str):
        try:
            if raw.strip().isdigit():
                seconds = int(raw.strip())
                resume = observed + timedelta(seconds=seconds)
            else:
                date = parsedate_to_datetime(raw)
                if date.tzinfo is not None:
                    seconds = max(0, (date - observed).total_seconds())
                    resume = observed + timedelta(seconds=seconds)
        except (ValueError, TypeError, OverflowError):
            seconds, resume = None, None
    result = {"retry_after": raw, "retry_after_seconds": seconds,
              "reset_known": resume is not None,
              "remaining": headers.get("x-ratelimit-remaining"),
              "observed_at": observed.isoformat(),
              "resume_at": resume.isoformat() if resume is not None else None}
    if method is not None:
        result["method"] = method
    if resource is not None:
        result["resource"] = resource
    return result



@dataclass
class Settings:
    base_url: str = "https://cad.onshape.com"
    cache_dir: Path = field(default_factory=lambda: runtime_dir() / "artifacts")

    @classmethod
    def load(cls):
        return cls()


class Client:
    def __init__(self, settings=None, transport=None):
        self.settings = settings or Settings.load()
        config = load_config()
        self.http = httpx.AsyncClient(base_url=f"http://127.0.0.1:{config['port']}",
                                      headers={"Authorization": "Bearer " + config["token"]},
                                      timeout=110, follow_redirects=False, trust_env=False, transport=transport)
        self.calls = 0
        self.rate = {}

    async def close(self):
        await self.http.aclose()

    async def command(self, job):
        try:
            response = await self.http.post("/command", json=job)
            data = response.json()
        except (httpx.HTTPError, ValueError):
            raise OnshapeError("Local bridge unavailable or command outcome unknown. Inspect state before retrying.") from None
        if not isinstance(data, dict):
            raise OnshapeError("Page returned no structured result; outcome unknown. Inspect state before retrying.")
        if response.status_code != 200 or data.get("error"):
            raise OnshapeError(data.get("error", "Bridge rejected the command."))
        return data

    async def status(self):
        try:
            response = await self.http.get("/health")
            response.raise_for_status()
            return response.json()
        except httpx.HTTPError:
            return {"bridge_connected": False, "extension_connected": False}

    def check_backoff(self, method: str, path: str) -> None:
        """Respect explicit operator holds locally, without inferring an account outage."""
        raw = os.environ.get("ONSHAPE_NATIVE_BACKOFFS")
        if not raw:
            return
        try:
            holds = json.loads(raw)
            if not isinstance(holds, list):
                raise ValueError("expected a list")
            active = []
            for hold in holds:
                verb, resource, until = hold["method"], hold["resource"], hold["until"]
                if (not isinstance(verb, str) or verb != verb.upper() or not verb.isalpha()
                        or not isinstance(resource, str) or not resource.startswith("/")
                        or "?" in resource or "#" in resource):
                    raise ValueError("invalid operation scope")
                deadline = None
                if until is not None:
                    if not isinstance(until, str):
                        raise ValueError("invalid deadline")
                    deadline = datetime.fromisoformat(until.replace("Z", "+00:00"))
                    if deadline.tzinfo is None:
                        raise ValueError("deadline requires a timezone")
                if deadline is None or deadline > datetime.now(timezone.utc):
                    active.append((verb, resource, until))
        except (ValueError, TypeError, KeyError) as error:
            raise OnshapeError(f"Invalid ONSHAPE_NATIVE_BACKOFFS: {error}; no request sent.") from None
        for verb, resource, until in active:
            if method.upper() == verb and fnmatch.fnmatchcase(urlsplit(path).path, resource):
                evidence = {"source": "operator", "method": verb, "resource": resource,
                            "resume_at": until, "request_sent": False}
                raise OnshapeError("Operation held by operator backoff; no request sent. " + json.dumps(evidence),
                                   rate_limit=evidence)

    async def request(self, method, path, query=None, body=None, *, read_only=False):
        self.check_backoff(method, path)
        self.calls += 1
        data = await self.command({"kind": "rest", "method": method, "path": path,
                                   "query": query or {}, "body": body})
        status = data.get("status", 0)
        self.rate = rate_metadata(data.get("response_headers", {}), method=method, resource=path)
        if not 200 <= status < 300:
            message = f"Onshape browser HTTP {status}."
            error_body = data.get("body")
            if data.get("encoding") == "base64" and isinstance(error_body, str):
                # Plain-text server errors use the same binary envelope as files.
                # Decode only a bounded prefix; never fetch or replay anything.
                try:
                    error_body = base64.b64decode(error_body[:3200], validate=True).decode("utf-8", errors="replace")
                except ValueError:
                    pass  # Preserve the original HTTP failure if encoding is bad.
            excerpt = json.dumps(error_body, ensure_ascii=False)[:600] if error_body is not None else ""
            if excerpt:
                message += " Response: " + excerpt
            if status == 429:
                message += " Rate limit: " + json.dumps(self.rate, separators=(",", ":"))
                message += " Stop requests to this endpoint; do not guess a reset deadline or replay writes."
            else:
                message += " Inspect state before retrying writes."
            raise OnshapeError(message, status=status, rate_limit=self.rate if status == 429 else None,
                               response_excerpt=excerpt)
        if data.get("encoding") == "base64":
            return base64.b64decode(data["body"])
        return data.get("body", {})
