"""Controlled offline execution: scripted model replies and OCR (#518, S8).

For walkthroughs, demonstrations and tests on *synthetic* datasets. The
production classifier, extractor, OCR path and Bescheid-Check view run
unchanged; only the two external services are replaced:

- the language model: ``LlmApiClient.chat_prompt`` returns the reply the
  *offline script* defines for the call (matched by the production stage that
  makes the call, text contained in the prompt and, optionally, the model);
- the OCR engine: ``ocr.convert_page`` reads the text layer of the synthetic
  PDF page and applies the script's OCR rules (substitutions or a failure).

Every other network connection (for example the CMS explanation lookup or the
region-name lookup) is refused: only loopback addresses can be resolved or
connected. Nothing leaves the machine and no credential is sent.

A run executed this way records ``offline`` (script path and sha256) in its
``plan.json``; ``eval_runner`` refuses to resume it without the same script
and refuses to resume a real run with a script. Never use offline execution
to produce figures about a real model.

Script format (``bescheidcheck-evaluation-offline-script`` v1)::

    {"format": "bescheidcheck-evaluation-offline-script", "format_version": 1,
     "description": "...",
     "llm": [  # first matching rule wins
       {"purpose": "classification" | "extraction" | ... (see eval_llm_trace),
        "contains": "<text in the prompt>",       # optional
        "model": "<model name in the request>",   # optional
        "times": 1,                               # optional: use only N times
        "reply": {...} | "reply_text": "..." |    # JSON reply or raw text
        "error": {"kind": "http_error", "status": 500} | {"kind": "timeout"}
                 | {"kind": "unsent"}}],
     "ocr": [  # applied to the text layer of each page
       {"contains": "<text on the page>",
        "replace": [["old", "new"], ...] | "text": "..." | "error": "message"}]}

A call without a matching rule fails loudly (technical failure ``unknown``).
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import socket
import sys
from pathlib import Path

import eval_llm_trace as trace

FORMAT = "bescheidcheck-evaluation-offline-script"
FORMAT_VERSION = 1
LLM_KEYS = {"purpose", "contains", "model", "times", "reply", "reply_text", "error"}
OCR_KEYS = {"contains", "replace", "text", "error"}
_STATE: dict = {}


class OfflineScriptError(RuntimeError):
    pass


def load_script(path: Path) -> dict:
    """Read and check an offline script; raises OfflineScriptError."""
    try:
        script = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise OfflineScriptError(f"{path}: {exc}") from exc
    problems = []
    if script.get("format") != FORMAT or script.get("format_version") != FORMAT_VERSION:
        problems.append(f"format must be {FORMAT} v{FORMAT_VERSION}")
    for n, rule in enumerate(script.get("llm") or []):
        if set(rule) - LLM_KEYS:
            problems.append(f"llm[{n}]: unknown keys {sorted(set(rule) - LLM_KEYS)}")
        if not rule.get("purpose"):
            problems.append(f"llm[{n}]: purpose is required")
        if sum(k in rule for k in ("reply", "reply_text", "error")) != 1:
            problems.append(f"llm[{n}]: exactly one of reply, reply_text, error")
        kind = (rule.get("error") or {}).get("kind")
        if "error" in rule and kind not in ("http_error", "timeout", "unsent"):
            problems.append(f"llm[{n}]: error kind must be http_error, timeout or unsent")
    for n, rule in enumerate(script.get("ocr") or []):
        if set(rule) - OCR_KEYS:
            problems.append(f"ocr[{n}]: unknown keys {sorted(set(rule) - OCR_KEYS)}")
        if sum(k in rule for k in ("replace", "text", "error")) != 1:
            problems.append(f"ocr[{n}]: exactly one of replace, text, error")
    if problems:
        raise OfflineScriptError(f"{path}: " + "; ".join(problems))
    return script


def script_identity(path: Path) -> dict:
    return {"script": Path(path).name,
            "sha256": hashlib.sha256(Path(path).read_bytes()).hexdigest(),
            "note": "scripted model replies and OCR; no model or OCR request was made"}


# --------------------------------------------------------------------------
# Network guard
# --------------------------------------------------------------------------

def _loopback(host: object) -> bool:
    if host in (None, "localhost"):
        return True
    try:
        return ipaddress.ip_address(str(host).split("%")[0]).is_loopback
    except ValueError:
        return False


def install_network_guard() -> None:
    """Refuse name resolution and connections to anything but loopback."""
    if _STATE.get("guard"):
        return
    real_gai, real_connect = socket.getaddrinfo, socket.socket.connect
    real_connect_ex = socket.socket.connect_ex

    def getaddrinfo(host, *args, **kwargs):
        if not _loopback(host):
            raise socket.gaierror(socket.EAI_NONAME,
                                  f"offline execution: no network access to {host}")
        return real_gai(host, *args, **kwargs)

    def _allowed(sock, address) -> bool:
        return sock.family == getattr(socket, "AF_UNIX", None) or (
            isinstance(address, tuple) and _loopback(address[0]))

    def connect(sock, address):
        if not _allowed(sock, address):
            raise OSError(101, "offline execution: network unreachable")
        return real_connect(sock, address)

    def connect_ex(sock, address):
        if not _allowed(sock, address):
            return 101
        return real_connect_ex(sock, address)

    socket.getaddrinfo = getaddrinfo
    socket.socket.connect = connect
    socket.socket.connect_ex = connect_ex
    _STATE["guard"] = (real_gai, real_connect, real_connect_ex)


# --------------------------------------------------------------------------
# Scripted language model and OCR
# --------------------------------------------------------------------------

def _prompt_text(body: dict) -> str:
    parts = []
    for m in body.get("messages") or []:
        content = m.get("content")
        parts.append(content if isinstance(content, str) else json.dumps(content))
    return "\n".join(parts)


def scripted_reply(script: dict, used: dict, purpose: str, body: dict) -> dict:
    """The chat-completions reply for one call (or raise the scripted error)."""
    text = _prompt_text(body)
    for n, rule in enumerate(script.get("llm") or []):
        if rule["purpose"] != purpose:
            continue
        if rule.get("contains") and rule["contains"] not in text:
            continue
        if rule.get("model") and rule["model"] != body.get("model"):
            continue
        if rule.get("times") is not None and used.get(n, 0) >= rule["times"]:
            continue
        used[n] = used.get(n, 0) + 1
        if "error" in rule:
            return _raise(rule["error"])
        reply = (rule["reply_text"] if "reply_text" in rule
                 else json.dumps(rule["reply"], ensure_ascii=False))
        return {"choices": [{"message": {"content": reply}, "finish_reason": "stop"}],
                "model": body.get("model"), "offline": True}
    raise OfflineScriptError(f"offline script has no reply for a {purpose} call "
                             f"(model {body.get('model')!r})")


def _raise(error: dict):
    import aiohttp

    from integreat_chat.chatanswers.services.llmapi import LlmClientError

    if error["kind"] == "http_error":
        raise LlmClientError(f"LLM server returned HTTP {error.get('status', 500)} "
                             "(offline script)", status=error.get("status", 500))
    if error["kind"] == "timeout":
        raise TimeoutError("offline script: timeout")
    raise aiohttp.ConnectionTimeoutError("offline script: connection not established")


def ocr_text(script: dict, text: str) -> str:
    for rule in script.get("ocr") or []:
        if rule["contains"] not in text:
            continue
        if "error" in rule:
            raise OSError(f"offline script: {rule['error']}")
        if "text" in rule:
            return rule["text"]
        for old, new in rule["replace"]:
            text = text.replace(old, new)
        return text
    return text


def _setup_django() -> None:
    import os

    project = str(Path(__file__).resolve().parents[2])
    if project not in sys.path:
        sys.path.insert(0, project)
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "integreat_chat.core.settings")
    import django

    django.setup()


def install(script_path: Path) -> dict:
    """Install the scripted model, scripted OCR and the network guard.

    Must be called before Django is set up and before any adapter is built.
    Returns the script identity recorded in ``plan.json``.
    """
    script = load_script(script_path)
    identity = script_identity(script_path)
    if _STATE.get("identity"):
        raise OfflineScriptError("an offline script is already installed")
    install_network_guard()
    _setup_django()
    from integreat_chat.bescheidcheck.services import ocr
    from integreat_chat.chatanswers.services import llmapi

    used: dict = {}  # rule -> uses; one execution per install
    _STATE["originals"] = (llmapi.LlmApiClient.chat_prompt, ocr.convert_page)

    async def chat_prompt(self, session, prompt):
        purpose = trace.purpose_of(sys._getframe(1))
        return scripted_reply(script, used, purpose, prompt.as_dict())

    def convert_page(path, page_no=1, max_num_pages=1):
        from pypdf import PdfReader

        text = " ".join((PdfReader(path).pages[0].extract_text() or "").split())
        text = ocr_text(script, text)
        return ocr.OcrPage(page_no=page_no,
                           html=f'<p data-para-id="p-{page_no}-0">{text}</p>',
                           paragraphs=[{"id": f"p-{page_no}-0", "text": text, "x": 0.1,
                                        "y": 0.1, "width": 0.8, "height": 0.1}])

    llmapi.LlmApiClient.chat_prompt = chat_prompt
    ocr.convert_page = convert_page
    _STATE["identity"] = identity
    return identity


def installed() -> dict | None:
    return _STATE.get("identity")


def uninstall() -> None:
    """Restore the model client, the OCR function and the network."""
    if _STATE.get("originals"):
        from integreat_chat.bescheidcheck.services import ocr
        from integreat_chat.chatanswers.services import llmapi

        llmapi.LlmApiClient.chat_prompt, ocr.convert_page = _STATE.pop("originals")
    if _STATE.get("guard"):
        socket.getaddrinfo, socket.socket.connect, socket.socket.connect_ex = \
            _STATE.pop("guard")
    _STATE.pop("identity", None)
