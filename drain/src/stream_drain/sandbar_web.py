"""A Firebase-authenticated client for Sandbar's web backend.

Sandbar's web and mobile apps talk to a Modal service that is separate from the MCP server the
rest of stream-inbox uses, and it holds the things the MCP cannot reach or cannot delete:
dictations, and a real delete for notes. It is authenticated with a Firebase ID token rather than
the MCP's OAuth token. This module signs in with a stored Firebase refresh token, mints ID tokens
as needed, and makes calls to that backend.

This is Sandbar's own web API, which is unofficial and may change when the app updates.
"""

from __future__ import annotations

import json
import os
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import click

BACKEND = "https://elide-interfacees-alpha--info-info-asgi-app.modal.run"
SECURETOKEN = "https://securetoken.googleapis.com/v1/token"
ORIGIN = "https://stream.sandbar.com"


class FirebaseError(click.ClickException):
    """A sign-in or Sandbar web-API call that came back wrong."""


def state_dir() -> Path:
    """Where the sign-in and ledgers live: $XDG_CONFIG_HOME/stream-inbox/sandbar."""
    base = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    return base / "stream-inbox" / "sandbar"


class Creds:
    """The Firebase sign-in for Sandbar's web backend, kept in one private JSON file.

    Only the refresh token is a secret; the web API key is the app's own public key. The refresh
    token can rotate on refresh, so a new one is written straight back to the file.
    """

    def __init__(self, path: Path) -> None:
        self.path = path

    def load(self) -> dict:
        try:
            return json.loads(self.path.read_text())
        except (OSError, ValueError) as exc:
            raise FirebaseError(
                f"No Sandbar web sign-in at {self.path}. Run 'dictation-sweep login' first."
            ) from exc

    def save(self, api_key: str, refresh_token: str) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".fb-")
        with os.fdopen(fd, "w") as f:
            json.dump({"api_key": api_key, "refresh_token": refresh_token}, f)
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.path)


def _read_json(response) -> dict:
    """Decode a response body as JSON, treating an empty body as an empty object."""
    body = response.read()
    if not body:
        return {}
    return json.loads(body)


def mint_id_token(api_key: str, refresh_token: str) -> tuple[str, str, int]:
    """Trade a Firebase refresh token for a short-lived ID token through Google's securetoken API.

    Returns the ID token, the refresh token to keep (Google may hand back a new one), and how many
    seconds the ID token is good for.
    """
    data = urllib.parse.urlencode(
        {"grant_type": "refresh_token", "refresh_token": refresh_token}
    ).encode()
    request = urllib.request.Request(
        f"{SECURETOKEN}?key={urllib.parse.quote(api_key)}",
        data=data,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            payload = _read_json(response)
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:200]
        raise FirebaseError(f"Firebase sign-in failed ({exc.code}): {detail}") from exc
    token = payload.get("id_token") or payload.get("access_token")
    if not token:
        raise FirebaseError("Firebase did not return an ID token.")
    return token, payload.get("refresh_token", refresh_token), int(payload.get("expires_in", 3600))


class Session:
    """A signed-in connection to Sandbar's web backend that refreshes its ID token as needed."""

    def __init__(self, creds: Creds, backend: str = BACKEND) -> None:
        self.creds = creds
        self.backend = backend.rstrip("/")
        data = creds.load()
        self.api_key = data["api_key"]
        self.refresh_token = data["refresh_token"]
        self.id_token = ""
        self.expires_at = 0.0

    def _ensure_token(self, force: bool = False) -> None:
        if not force and self.id_token and time.time() < self.expires_at - 60:
            return
        self.id_token, refresh_token, ttl = mint_id_token(self.api_key, self.refresh_token)
        self.expires_at = time.time() + ttl
        if refresh_token != self.refresh_token:
            self.refresh_token = refresh_token
            self.creds.save(self.api_key, refresh_token)

    def request(self, method: str, path: str, body: dict | None = None) -> dict:
        """One call to the backend, refreshing the token once if it is rejected."""
        for attempt in range(2):
            self._ensure_token(force=attempt == 1)
            data = json.dumps(body).encode() if body is not None else None
            headers = {
                "Authorization": f"Bearer {self.id_token}",
                "client": "web",
                "Accept": "application/json",
                "Origin": ORIGIN,
                "Referer": ORIGIN + "/",
            }
            if data is not None:
                headers["Content-Type"] = "application/json"
            request = urllib.request.Request(self.backend + path, data=data, headers=headers, method=method)
            try:
                with urllib.request.urlopen(request, timeout=60) as response:
                    return _read_json(response)
            except urllib.error.HTTPError as exc:
                if exc.code in (401, 403) and attempt == 0:
                    continue
                detail = exc.read().decode("utf-8", "replace")[:200]
                raise FirebaseError(f"Sandbar {method} {path} failed ({exc.code}): {detail}") from exc
        raise FirebaseError(f"Sandbar {method} {path} failed after a token refresh.")

    def dictations(self, limit: int = 200) -> list[dict]:
        """Every dictation, following the backend's cursor paging to the end, oldest first."""
        out: list[dict] = []
        cursor: str | None = None
        while True:
            query = {"limit": limit}
            if cursor:
                query["cursor"] = cursor
            page = self.request("GET", "/dictations?" + urllib.parse.urlencode(query))
            out.extend(page.get("items", []))
            cursor = page.get("nextCursor")
            if not cursor:
                break
        out.sort(key=lambda d: d.get("createdUnixTs", 0))
        return out

    def dictation_counts(self) -> dict:
        return self.request("GET", "/dictations/counts")

    def notes(self, limit: int = 500) -> list[dict]:
        """Every active (non-archived) Note. The backend returns them in one page."""
        notes = self.request("GET", f"/notes?limit={limit}").get("notes", [])
        return [n for n in notes if not n.get("archived")]

    def delete_dictation(self, dictation_id: str) -> None:
        self.request("DELETE", f"/dictations/{urllib.parse.quote(dictation_id)}")

    def delete_entry(self, note_id: str) -> None:
        """Permanently delete a Note (an 'entry'); the web app's own 'Delete Note' call."""
        self.request("DELETE", f"/captures/entries/{urllib.parse.quote(note_id)}")
