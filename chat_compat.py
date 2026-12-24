"""
OpenAI chat-completions compatibility for the RAG translation API (issue #23).

Lets clients of the fine-tuned gpt-4o translator call PoC 2 / PoC 3 unchanged:
they send the same chat request (system prompt + a user message), and the server
adds retrieved glossary terms and translation-memory pairs before calling the LM.

Two user-message shapes are understood:

1. JSON envelope (testftm_ui.py):
       {"context": {"previous_segments": [{"source","translation"}],
                    "specialized_terms": {"zh": "en"}},
        "input": "zh text"}            # or {"input": {"text": "zh text"}}
   The client expects {"output": "..."} back.
2. Plain text: the user message is the zh text itself (fine-tune training shape);
   earlier user/assistant turns are kept as chat history.

Pure functions only: no network, no env, so they can be checked in isolation.
"""
from __future__ import annotations

import copy
import json
import re
from dataclasses import dataclass, field

SERVER_NOTE = (
    "Server note: the user JSON may also contain context.reference_translations, past "
    "translations of similar sentences from the FGS translation memory. Use them only as "
    "references for terminology and style; never translate or copy content that is not in "
    "the input. context.specialized_terms already includes matching glossary entries; apply "
    "them as usual. Reply in exactly the output format required above."
)

DEFAULT_ENVELOPE_SYSTEM = (
    "You are an assistant specializing in Buddhist studies, translating Chinese to English. "
    "Keep consistency with context.previous_segments, apply context.specialized_terms exactly, "
    "and never explain the translation. Respond only with valid JSON: {\"output\": \"translation of input text\"}."
)


@dataclass
class ParsedRequest:
    input: str                              # zh text to translate (retrieval query)
    system: list[dict]                      # client's system/developer messages, in order
    history: list[dict]                     # user/assistant turns before the last user message
    envelope: dict | None = None            # parsed JSON envelope, if the last user message was one
    terms: dict[str, str] = field(default_factory=dict)


class CompatError(ValueError):
    """Request the wrapper can't serve; becomes an OpenAI-style 400."""


def _text(content) -> str:
    """Message content as text: a string, or a list of {"type":"text"} parts."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for p in content:
            if isinstance(p, dict) and p.get("type") == "text":
                parts.append(p.get("text", ""))
            else:
                raise CompatError("only text content is supported")
        return "".join(parts)
    if content is None:
        return ""
    raise CompatError("message content must be a string or text parts")


def parse_messages(messages: list[dict]) -> ParsedRequest:
    if not messages:
        raise CompatError("messages must not be empty")
    last_user = max((i for i, m in enumerate(messages) if m.get("role") == "user"), default=None)
    if last_user is None:
        raise CompatError("messages must contain a user message")

    system = [{"role": "system", "content": _text(m.get("content"))}
              for m in messages if m.get("role") in ("system", "developer")]
    history = [{"role": m["role"], "content": _text(m.get("content"))}
               for m in messages[:last_user] if m.get("role") in ("user", "assistant")]
    content = _text(messages[last_user].get("content")).strip()
    if not content:
        raise CompatError("the last user message is empty")

    env = _try_envelope(content)
    if env is None:
        return ParsedRequest(input=content, system=system, history=history)

    inp = env.get("input")
    if isinstance(inp, dict):
        inp = inp.get("text")
    if not isinstance(inp, str) or not inp.strip():
        raise CompatError('JSON user message needs a non-empty "input" (or "input.text")')
    ctx = env.get("context") if isinstance(env.get("context"), dict) else {}
    terms = {}
    for zh, en in (ctx.get("specialized_terms") or {}).items():
        # "If a specialized term has metadata, use the translation field" (client prompt)
        terms[str(zh)] = en.get("translation", "") if isinstance(en, dict) else str(en)
    return ParsedRequest(input=inp.strip(), system=system, history=history, envelope=env, terms=terms)


def _try_envelope(content: str) -> dict | None:
    s = _strip_fence(content)
    if not s.startswith("{"):
        return None
    try:
        obj = json.loads(s)
    except json.JSONDecodeError:
        return None
    if isinstance(obj, dict) and "input" in obj:
        return obj
    return None


def _strip_fence(s: str) -> str:
    s = s.strip()
    m = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", s, flags=re.S)
    return m.group(1).strip() if m else s


def merge_terms(client_terms: dict[str, str], glossary: list[dict]) -> dict[str, str]:
    """Retrieved glossary first, then client terms: the client wins on conflict."""
    merged = {g["zh"]: g["en"] for g in glossary if g.get("zh") and g.get("en")}
    merged.update(client_terms)
    return merged


def build_messages(req: ParsedRequest, glossary: list[dict], examples: list[dict],
                   default_system: str) -> list[dict]:
    """Messages to send to the LM, with retrieval added to the client's own context."""
    if req.envelope is not None:
        env = copy.deepcopy(req.envelope)
        ctx = env.get("context") if isinstance(env.get("context"), dict) else {}
        env["context"] = ctx
        ctx.setdefault("previous_segments", [])
        merged = merge_terms(req.terms, glossary)
        # Keep the client's own term entries (with any metadata) as they were sent.
        client_raw = (req.envelope.get("context") or {}).get("specialized_terms") or {}
        ctx["specialized_terms"] = {**{k: v for k, v in merged.items() if k not in client_raw}, **client_raw}
        if examples:
            ctx["reference_translations"] = [{"source": e["zh"], "translation": e["en"]} for e in examples]
        system = req.system or [{"role": "system", "content": DEFAULT_ENVELOPE_SYSTEM}]
        return [*system, {"role": "system", "content": SERVER_NOTE}, *req.history,
                {"role": "user", "content": json.dumps(env, ensure_ascii=False)}]

    # Plain text: same context block as /v1/translate, then the text.
    ctx = []
    if glossary:
        ctx.append("詞彙對照 (glossary):")
        ctx += [f"  {g['zh']} => {g['en']}" for g in glossary]
    if examples:
        ctx.append("\n翻譯範例 (translation memory):")
        ctx += [f"  中文: {e['zh']}\n  英文: {e['en']}" for e in examples]
    user = ("\n".join(ctx) + "\n\n" if ctx else "") + f"請翻譯以下中文為英文:\n{req.input}"
    system = req.system or [{"role": "system", "content": default_system}]
    return [*system, *req.history, {"role": "user", "content": user}]


def parse_output(text: str) -> str | None:
    """The client's {"output": ...} reply as compact JSON, or None if it isn't one."""
    try:
        obj = json.loads(_strip_fence(text or ""))
    except json.JSONDecodeError:
        return None
    if isinstance(obj, dict) and isinstance(obj.get("output"), str):
        return json.dumps(obj, ensure_ascii=False)
    return None


def wrap_output(text: str) -> str:
    return json.dumps({"output": (text or "").strip()}, ensure_ascii=False)
