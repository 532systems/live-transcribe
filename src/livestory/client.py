"""Client for the transcription service on the first machine (docs/INTERFACE.md).

Listening: one WebSocket to /ws that is reopened for ever. The service sends `levels` ten times
a second, so a connection on which nothing arrives for a few seconds is dead (cable pulled,
machine frozen) even if TCP has not noticed; the watchdog drops it and connects again.

Pushing: REST calls with the stage token, tried up to three times. The server closes idle
keep-alive connections after a few seconds and a request can run into exactly that moment, so
connection errors and 5xx are retried; a 4xx is an answer and is not.
"""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Awaitable, Callable

import httpx
import websockets

log = logging.getLogger(__name__)

MAX_PROMPT_CHARS = 2000            # the prompt travels in the query string; the receiver keeps 4,000


class PushError(Exception):
    """A request to the transcription service failed for good. `status` is the HTTP status, or
    None if there was no answer at all."""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status

    @property
    def retry_later(self) -> bool:
        """True if the same request can succeed once the service is back or the token is corrected."""
        return self.status is None or self.status >= 500 or self.status == 403


class Spark1Client:
    def __init__(self, url: str, token: str = "", *, watchdog_s: float = 10.0,
                 backoff: tuple[float, float] = (1.0, 5.0), attempts: int = 3, retry_wait: float = 0.5,
                 timeout_s: float = 15.0, transport: httpx.AsyncBaseTransport | None = None):
        self.url = url.rstrip("/")
        self.ws_url = ("wss" + self.url[5:] if self.url.startswith("https") else "ws" + self.url[4:]) + "/ws"
        self.watchdog_s, self.backoff = watchdog_s, backoff
        self.attempts, self.retry_wait = attempts, retry_wait
        self.connected = False                 # a WebSocket is open and has delivered a frame
        headers = {"X-Stage-Token": token} if token else {}
        self._http = httpx.AsyncClient(base_url=self.url, headers=headers, transport=transport, trust_env=False,
                                       timeout=httpx.Timeout(timeout_s, connect=3.0))

    # ------------------------------------------------------------------ REST
    async def request(self, method: str, path: str, **kw) -> httpx.Response:
        """One request with retries; raises PushError when it finally fails."""
        error = PushError(f"{method} {path}: not tried")
        for attempt in range(self.attempts):
            if attempt:
                await asyncio.sleep(self.retry_wait * attempt)
            try:
                r = await self._http.request(method, path, **kw)
            except httpx.TransportError as e:
                error = PushError(f"{method} {path}: no answer ({type(e).__name__})")
                continue
            if r.status_code < 400:
                return r
            error = PushError(f"{method} {path}: HTTP {r.status_code} {r.text[:160]}", r.status_code)
            if r.status_code < 500:
                break                           # the service understood and refused: asking again changes nothing
        raise error

    async def programme(self) -> dict:
        # asked for while the event stream waits (see App._on_hello): a short timeout
        return (await self.request("GET", "/api/programme", timeout=5.0)).json()

    async def export_json(self, session_id: str) -> dict:
        return (await self.request("GET", "/api/export/json", params={"session": session_id})).json()

    async def image_status(self, session_id: str, n: int, status: str, detail: str | None = None) -> None:
        body = {"status": status, **({"detail": detail} if detail else {})}
        await self.request("POST", f"/api/minutes/{n}/image/status", params={"session": session_id}, json=body)

    async def post_image(self, session_id: str, n: int, png: bytes, *, prompt: str, model: str, seed: int,
                         gen_s: float, caption: str) -> None:
        params = {"session": session_id, "prompt": prompt[:MAX_PROMPT_CHARS], "model": model, "seed": str(seed),
                  "gen_s": f"{gen_s:.2f}", "caption": caption}
        await self.request("POST", f"/api/minutes/{n}/image", params=params, content=png,
                           headers={"Content-Type": "image/png"})

    async def post_summary(self, session_id: str, body: dict) -> None:
        await self.request("POST", f"/api/sessions/{session_id}/summary", json=body)

    async def summary(self, session_id: str) -> dict:
        return (await self.request("GET", f"/api/sessions/{session_id}/summary")).json()

    async def post_narration(self, session_id: str, wav: bytes, language: str, voice: str) -> None:
        await self.request("POST", f"/api/sessions/{session_id}/summary/audio",
                           params={"language": language, "voice": voice}, content=wav,
                           headers={"Content-Type": "audio/wav"})

    async def narration_status(self, session_id: str, language: str, voice: str, status: str,
                               detail: str | None = None) -> None:
        body = {"language": language, "voice": voice, "status": status, **({"detail": detail} if detail else {})}
        await self.request("POST", f"/api/sessions/{session_id}/summary/audio/status", json=body, timeout=5.0)

    # the synthesis slide (docs/INTERFACE.md, "Synthesis")
    async def synthesis(self) -> dict:
        """The current synthesis; raises PushError (404) if there is none."""
        return (await self.request("GET", "/api/synthesis")).json()

    async def synthesis_status(self, synthesis_id: str, status: str, *, step: str | None = None,
                               detail: str | None = None) -> None:
        body = {"status": status, **({"step": step} if step else {}), **({"detail": detail} if detail else {})}
        await self.request("POST", f"/api/synthesis/{synthesis_id}/status", json=body, timeout=5.0)

    async def post_synthesis(self, synthesis_id: str, body: dict) -> None:
        await self.request("POST", f"/api/synthesis/{synthesis_id}/result", json=body)

    async def synthesis_audio_status(self, synthesis_id: str, language: str, voice: str, status: str,
                                     detail: str | None = None) -> None:
        body = {"language": language, "voice": voice, "status": status, **({"detail": detail} if detail else {})}
        await self.request("POST", f"/api/synthesis/{synthesis_id}/audio/status", json=body, timeout=5.0)

    async def post_synthesis_audio(self, synthesis_id: str, wav: bytes, language: str, voice: str,
                                   marks: list[dict], hidden: list[str]) -> None:
        """`hidden`: the lines the narration left out. If the slide hides other lines by now, it is refused."""
        await self.request("POST", f"/api/synthesis/{synthesis_id}/audio",
                           params={"language": language, "voice": voice, "marks": json.dumps(marks),
                                   "hidden": json.dumps(sorted(hidden))}, content=wav,
                           headers={"Content-Type": "audio/wav"})

    # the voice library (docs/INTERFACE.md, "Voice library")
    async def voices(self) -> list[dict]:
        """The voices of the library, whatever else the answer carries."""
        data = (await self.request("GET", "/api/voices", timeout=5.0)).json()
        found = data.get("voices") if isinstance(data, dict) else None
        if not isinstance(found, list):
            raise ValueError("GET /api/voices: the answer has no list of voices")
        return [v for v in found if isinstance(v, dict)]

    async def voice_audio(self, audio_url: str) -> bytes:
        """The reference clip of a voice; `audio_url` is the path the voice object names."""
        return (await self.request("GET", audio_url)).content

    async def post_voice_sample(self, voice_id: str, language: str, wav: bytes) -> None:
        await self.request("POST", f"/api/voices/{voice_id}/sample", params={"language": language}, content=wav,
                           headers={"Content-Type": "audio/wav"})

    async def voice_status(self, voice_id: str, clone_error: str | None) -> None:
        await self.request("POST", f"/api/voices/{voice_id}/status", json={"clone_error": clone_error}, timeout=5.0)

    async def post_translation(self, session_id: str, segment_id: str, language: str, text: str, model: str) -> None:
        """A segment of the live transcript in `language` (translate.py)."""
        await self.request("POST", f"/api/segments/{segment_id}/translation",
                           json={"session_id": session_id, "language": language, "text": text, "model": model},
                           timeout=4.0)

    async def post_stage_status(self, body: dict) -> None:
        await self.request("POST", "/api/stage/status", json=body, timeout=3.0)

    # ------------------------------------------------------------------ WebSocket
    async def listen(self, on_event: Callable[[dict], Awaitable[None]]) -> None:
        """Deliver every event to `on_event`, for ever. The first event after each (re)connect is
        `hello`. Events are handled one after the other, so `on_event` should not take long."""
        wait, quiet = self.backoff[0], False
        while True:
            reason = "closed"
            try:
                # ping_interval=None: the stream of `levels` is the sign of life, checked by the watchdog.
                # proxy=None: never through a proxy from the environment.
                async with websockets.connect(self.ws_url, max_size=None, ping_interval=None, open_timeout=5,
                                              close_timeout=1, proxy=None) as ws:
                    while True:
                        try:
                            frame = await asyncio.wait_for(ws.recv(), self.watchdog_s)
                        except asyncio.TimeoutError:
                            reason = f"nothing received for {self.watchdog_s:g} s"
                            break
                        if not self.connected:
                            self.connected, wait, quiet = True, self.backoff[0], False
                            log.info("connected to %s", self.ws_url)
                        await self._deliver(frame, on_event)
            except asyncio.TimeoutError:
                reason = "no answer"
            except (OSError, websockets.WebSocketException) as e:
                reason = f"{type(e).__name__}: {e}"[:160]
            finally:
                self.connected = False
            # one line per outage, not one per attempt
            log.log(logging.DEBUG if quiet else logging.WARNING,
                    "connection to %s lost (%s); retrying every %g to %g s", self.ws_url, reason, *self.backoff)
            quiet = True
            await asyncio.sleep(wait)
            wait = min(wait * 2, self.backoff[1])

    @staticmethod
    async def _deliver(frame, on_event) -> None:
        try:
            event = json.loads(frame)
        except ValueError:
            return
        if not isinstance(event, dict):
            return
        try:
            await on_event(event)
        except Exception:                       # a bug in a handler must not cost the connection
            log.exception("could not handle a %r event", event.get("type"))

    async def aclose(self) -> None:
        await self._http.aclose()
