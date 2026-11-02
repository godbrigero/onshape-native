"""Browser-session transport. No Onshape keys, cookies, or HMAC in this package."""
from dataclasses import dataclass, field
from pathlib import Path
import base64
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import json

import httpx

from .config import load_config, runtime_dir


class OnshapeError(Exception):
    def __init__(self, message, *, status=None, rate_limit=None, response_excerpt=""):
        super().__init__(message)
        self.status = status
        self.rate_limit = rate_limit
        self.response_excerpt = response_excerpt


def rate_metadata(headers):
    headers = {k.lower(): v for k, v in headers.items()}
    raw = headers.get("retry-after")
    seconds = None
    if isinstance(raw, str):
        if raw.strip().isdigit():
            seconds = int(raw.strip())
        else:
            try:
                date = parsedate_to_datetime(raw)
                if date.tzinfo is not None:
                    seconds = max(0, (date - datetime.now(timezone.utc)).total_seconds())
            except (ValueError, TypeError, OverflowError):
                pass
    return {"retry_after": raw, "retry_after_seconds": seconds,
            "reset_known": seconds is not None,
            "remaining": headers.get("x-ratelimit-remaining")}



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

    async def request(self, method, path, query=None, body=None, *, read_only=False):
        self.calls += 1
        data = await self.command({"kind": "rest", "method": method, "path": path,
                                   "query": query or {}, "body": body})
        status = data.get("status", 0)
        self.rate = rate_metadata(data.get("response_headers", {}))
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
