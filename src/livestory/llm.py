"""The language model: a client for an OpenAI-compatible server on this machine, and a fake for running without one.

Both have the same three coroutines, which is all the jobs use:

    await llm.complete_json(messages, schema, name="minute", tag="minute 7", max_tokens=600)  -> str
    await llm.health()                                                        -> "ok" | "loading" | "down"
    await llm.aclose()

`complete_json` returns the model's text, which should be a JSON object matching `schema`; the
caller still validates it (parse_json_object, then its own repair).
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from typing import Callable, Collection

import httpx

from . import prompts

log = logging.getLogger(__name__)


class LLMError(Exception):
    """The model could not be asked or gave nothing usable."""


def parse_json_object(raw) -> dict:
    """The JSON object in a model's answer. Tolerates a code fence or words around it; raises
    LLMError if there is no object."""
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str) or not raw.strip():
        raise LLMError("empty answer")
    text = raw.strip()
    try:
        value = json.loads(text)
    except ValueError:
        start, end = text.find("{"), text.rfind("}")
        if start < 0 or end <= start:
            raise LLMError("answer is not JSON") from None
        try:
            value = json.loads(text[start:end + 1])
        except ValueError:
            raise LLMError("answer is not valid JSON") from None
    if not isinstance(value, dict):
        raise LLMError("answer is not a JSON object")
    return value


async def _post_once_more(http: httpx.AsyncClient, path: str, body: dict, **kw) -> httpx.Response:
    """POST; if the connection breaks before an answer (the server had just closed an idle one, or is
    restarting), try once more on a new connection. A timeout is not retried: the time is spent."""
    try:
        return await http.post(path, json=body, **kw)
    except (httpx.RemoteProtocolError, httpx.ConnectError, httpx.ReadError, httpx.WriteError):
        await asyncio.sleep(0.5)
        return await http.post(path, json=body, **kw)


class ChatServer:
    """Client for the language-model server: an OpenAI-compatible one on localhost.

    The server it is run against is vLLM (scripts/serve_llm.sh). POST
    {url}/v1/chat/completions with `response_format` of type `json_schema` (the server constrains
    the answer to valid JSON of that shape), and GET {url}/health (200 when ready, 503 while the
    model loads). Everything that is specific to the server is in this class: it is the only place
    to change for another one.
    """

    def __init__(self, url: str, model: str = "", temperature: float = 0.4, timeout_s: float = 60.0,
                 transport: httpx.AsyncBaseTransport | None = None, thinking: bool = False):
        self.model = model
        self.temperature = temperature
        self.thinking = thinking
        self.last: dict = {}                       # of the latest answer: reasoning (text), usage, finish_reason
        # trust_env=False: never route a localhost call through a proxy from the environment
        self._http = httpx.AsyncClient(base_url=url.rstrip("/"), timeout=httpx.Timeout(timeout_s, connect=5.0),
                                       transport=transport, trust_env=False)

    async def complete_json(self, messages: list[dict], schema: dict, *, name: str, tag: str = "",
                            max_tokens: int = 600, thinking: bool | None = None, temperature: float | None = None,
                            timeout_s: float | None = None) -> str:
        """`thinking`, `temperature` and `timeout_s` override, for this call, what the client was made
        with. With thinking on, `max_tokens` has to hold the reasoning as well as the answer."""
        think = self.thinking if thinking is None else thinking
        body = {
            "messages": messages,
            "temperature": self.temperature if temperature is None else temperature,
            "max_tokens": max_tokens,
            "response_format": {"type": "json_schema",
                                "json_schema": {"name": name, "strict": True, "schema": schema}},
        }
        if self.model:
            body["model"] = self.model
        if not think:
            # models with a reasoning mode (Qwen, gpt-oss) would spend most of the time budget thinking
            body["chat_template_kwargs"] = {"enable_thinking": False}
        elif thinking:
            body["chat_template_kwargs"] = {"enable_thinking": True}        # asked for by this call: say so
        return await self._ask(body, tag or name, max_tokens, timeout_s)

    async def complete(self, messages: list[dict], *, max_tokens: int = 200, temperature: float | None = None,
                       timeout_s: float | None = None, tag: str = "") -> str:
        """An answer in plain text, never with reasoning: for the live translation (translate.py), where
        a second counts and the answer is one sentence."""
        body = {"messages": messages, "temperature": self.temperature if temperature is None else temperature,
                "max_tokens": max_tokens, "chat_template_kwargs": {"enable_thinking": False}}
        if self.model:
            body["model"] = self.model
        return await self._ask(body, tag or "text", max_tokens, timeout_s)

    async def _ask(self, body: dict, label: str, max_tokens: int, timeout_s: float | None) -> str:
        kw = {} if timeout_s is None else {"timeout": httpx.Timeout(timeout_s, connect=5.0)}
        try:
            r = await _post_once_more(self._http, "/v1/chat/completions", body, **kw)
        except httpx.TimeoutException:
            raise LLMError("timeout") from None
        except httpx.HTTPError as e:
            raise LLMError(f"no connection ({type(e).__name__})") from None
        if r.status_code != 200:
            raise LLMError(f"HTTP {r.status_code}: {r.text[:120]}")
        try:
            data = r.json()
            choice = data["choices"][0]
            message = choice["message"]
            content = message["content"]
        except (ValueError, KeyError, IndexError, TypeError):
            raise LLMError("unexpected response shape") from None
        self.last = {"reasoning": message.get("reasoning_content") or message.get("reasoning") or "",
                     "usage": data.get("usage") if isinstance(data.get("usage"), dict) else {},
                     "finish_reason": choice.get("finish_reason")}
        if choice.get("finish_reason") == "length":
            log.warning("%s: answer was cut off at max_tokens=%d", label, max_tokens)
        if not isinstance(content, str) or not content.strip():
            raise LLMError("empty answer")
        return content

    async def health(self) -> str:
        try:
            r = await self._http.get("/health", timeout=2.0, headers={"Connection": "close"})
        except httpx.HTTPError:
            return "down"
        return "ok" if r.status_code == 200 else "loading" if r.status_code == 503 else "down"

    async def aclose(self) -> None:
        await self._http.aclose()


class FakeLLM:
    """Stands in for the language model: no network, no model, the same answer for the same input.

    The answers are assembled from the prompt (first sentences of the transcript), so a test can
    assert on their content and a person sees at once that no model wrote them.

    delay    seconds every call takes
    fail     which calls raise LLMError: a collection of tags ("minute 3", "summary en") or a
             function (name, tag) -> bool
    answers  tag -> the raw text to return for that call instead (to try broken output)
    calls    what was asked, as (name, tag, messages), for tests
    """

    model = "fake-llm"

    def __init__(self, delay: float = 0.0, fail: Collection[str] | Callable[[str, str], bool] = (),
                 answers: dict[str, str] | None = None):
        self.delay = delay
        self.fail = fail
        self.answers = dict(answers or {})
        self.calls: list[tuple[str, str, list[dict]]] = []
        self.asked: dict[str, dict] = {}           # tag -> the per-call options of the latest call with it

    async def complete_json(self, messages: list[dict], schema: dict, *, name: str, tag: str = "",
                            max_tokens: int = 600, **options) -> str:
        """`options`: thinking, temperature, timeout_s of the real client; kept in `asked` for tests."""
        self.calls.append((name, tag, messages))
        self.asked[tag or name] = options
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.fail(name, tag) if callable(self.fail) else tag in self.fail:
            raise LLMError("simulated failure")
        if tag in self.answers:
            return self.answers[tag]
        user = next((m["content"] for m in reversed(messages) if m.get("role") == "user"), "")
        return self._made(name, user)

    async def complete(self, messages: list[dict], *, max_tokens: int = 200, tag: str = "", **options) -> str:
        """The live translation: the piece itself, marked, so that a test sees what was asked for."""
        self.calls.append(("live", tag, messages))
        self.asked[tag or "live"] = options
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.fail("live", tag) if callable(self.fail) else tag in self.fail:
            raise LLMError("simulated failure")
        if tag in self.answers:
            return self.answers[tag]
        user = next((m["content"] for m in reversed(messages) if m.get("role") == "user"), "")
        return "[fake translation] " + user.rsplit("Next piece:\n", 1)[-1].strip()

    def _made(self, name: str, user: str) -> str:
        make = {"summary": self._summary, "digest": self._digest, "argue": self._argue,
                "synthesis": self._synthesis, "headline": lambda user: {"headline": "Fake-Frage?"}, "check": self._check,
                "follows": lambda user: {"first": "was folgt", "second": "was folgt", "same": True, "new": "ein Schluss",
                                         "missing": "", "across": "", "verdict": "follows"},
                "jury": lambda user: {"best": [1]}, "repair": self._repair, "translate": self._translate,
                "compare": lambda user: {"differs": "", "same": True}}.get(name, self._minute)
        return json.dumps(make(user), ensure_ascii=False)

    # ---- the calls of the synthesis (synthesis.py), each assembled from its prompt
    def _digest(self, user: str) -> dict:
        """One claim per line of the transcript, its quote the line's own words (so they are found there)."""
        lines = [line.split(": ", 1)[-1] for line in self._body(user).splitlines() if line.strip()]
        return {"claims": [{"statement": f"[fake claim] {prompts.first_sentence(text, 120)}",
                            "quote": " ".join(text.split()[:20])} for text in lines[:12]]}

    @staticmethod
    def _claim_ids(user: str) -> dict[str, list[str]]:
        ids = re.findall(r"^\[([A-Z]\d+)\]", user, flags=re.MULTILINE)
        return {letter: [x for x in ids if x[0] == letter] for letter in dict.fromkeys(x[0] for x in ids)}

    def _argue(self, user: str) -> dict:
        first = [ids[0] for ids in self._claim_ids(user).values()][:2]
        return {"candidates": [{"move": "together", "first": first[0], "second": first[-1],
                                "given": "Fake-Grundlage (kein Sprachmodell)", "so": "Fake-Schluss (kein Sprachmodell)"}]}

    def _synthesis(self, user: str) -> dict:
        return {"talks": [{"talk": letter, "bullets": [{"text": f"Fake-Punkt {i + 1} [{letter}]", "sources": [cid]}
                                                       for i, cid in enumerate((ids * 3)[:3])]}
                          for letter, ids in self._claim_ids(user).items()]}

    @staticmethod
    def _check(user: str) -> dict:
        return {"uncovered": "", "supported": True}

    @staticmethod
    def _repair(user: str) -> dict:
        m = re.search(r"^Line \([a-z]+\): (.*)$", user, flags=re.MULTILINE)
        return {"text": f"(rewritten) {m.group(1) if m else ''}".strip()}

    @staticmethod
    def _translate(user: str) -> dict:
        return {"lines": [{"line": x, "text": f"(translated) {text}"}
                          for x, text in re.findall(r"^Line (\S+): (.*)$", user, flags=re.MULTILINE)]}

    @staticmethod
    def _body(user: str) -> str:
        """What stands between the text markers of the prompt."""
        start, end = user.find(prompts.TEXT_OPEN), user.rfind(prompts.TEXT_CLOSE)
        return user[start + len(prompts.TEXT_OPEN):end].strip() if 0 <= start < end else ""

    @staticmethod
    def _sentences(text: str) -> list[str]:
        return [s.strip() for s in re.split(r"(?<=[.!?])\s+", " ".join(text.split())) if s.strip()]

    def _minute(self, user: str) -> dict:
        text = self._body(user)
        sentences = self._sentences(text)
        return {"scene": f"[fake scene, no model] A picture about: {prompts.first_sentence(text, 200)}",
                "caption": prompts.short_caption(text),
                "notes": [prompts.one_line(s, prompts.MAX_NOTE_CHARS) for s in sentences[:prompts.MAX_NOTES]]}

    def _summary(self, user: str) -> dict:
        def after(label: str) -> str:
            m = re.search(rf"^{re.escape(label)}\s*(.*)$", user, flags=re.MULTILINE)
            return m.group(1).strip() if m else ""

        language = (re.search(r"\((\w+)\)\s*$", after(prompts.SUMMARY_LANGUAGE_LABEL)) or [None, "und"])[1]
        title = after("Talk title:")
        pictures = [int(x) for x in re.findall(r"\d+", after(prompts.PICTURES_LABEL))]
        lines = [re.sub(r"^\[\d+:\d+\]\s*", "", line) for line in self._body(user).splitlines() if line.strip()]
        spoken = [prompts.first_sentence(line.split(": ", 1)[-1]) for line in lines]
        half = max(1, -(-len(spoken) // 2))
        paragraphs = [" ".join(spoken[:half]), " ".join(spoken[half:])]
        intro = f"Fake summary ({language}): assembled from the transcript, no language model was involved."
        return {"title": f"{title} (fake summary, {language})",
                "text": "\n\n".join([intro] + [p for p in paragraphs if p]),
                "highlights": [{"minute": n, "caption": f"Minute {n} ({language})"}
                               for n in pictures[:prompts.MAX_HIGHLIGHTS]]}

    async def health(self) -> str:
        return "ok"

    async def aclose(self) -> None:
        return None
