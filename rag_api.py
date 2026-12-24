"""
HTTP API for the FGS zh->en RAG translation PoCs, for internal evaluation.

One service, two deployments, chosen by RAG_BACKEND:
    azure-search  PoC 2 (issue #17): Azure AI Search hybrid (BM25 + vector) retrieval
    qdrant        PoC 3 (issue #22): Qdrant hybrid (jieba sparse + vector) retrieval,
                  LM chosen per request (gpt-6-luna, DeepSeek-V4-Flash, Kimi-K2.6)

Both embed the input once with text-embedding-3-small (384 dims), fetch glossary and
translation-memory hits, and send the same prompt to the LM, so they compare like for like.

Endpoints:
    GET  /healthz          no auth
    GET  /v1/models        models this deployment accepts
    POST /v1/translate     {"text": "...", "model"?: "...", "k"?: 4, "include_context"?: false}
    POST /v1/retrieve      {"text": "...", "k"?: 4}
    POST /v1/chat/completions   OpenAI-compatible drop-in for the fine-tuned gpt-4o
                           translator (issue #23); see chat_compat.py
Auth: "Authorization: Bearer <key>", keys in API_KEYS (comma-separated).

Env:
    RAG_BACKEND=azure-search | qdrant
    API_KEYS=key1,key2
    AOAI_ENDPOINT, AOAI_KEY            Azure OpenAI resource (embeddings + gpt-6-luna)
    AOAI_LUNA_DEPLOYMENT=gpt-6-luna-global
    EMBED_DEPLOYMENT=text-embedding-3-small, EMBED_DIMS=384
    FOUNDRY_ENDPOINT, FOUNDRY_KEY       qdrant backend only: DeepSeek-V4-Flash, Kimi-K2.6
    AZURE_SEARCH_ENDPOINT, AZURE_SEARCH_KEY, AZURE_SEARCH_INDEX   azure-search backend
    QDRANT_URL, QDRANT_API_KEY, QDRANT_COLLECTION                 qdrant backend
    MODEL_ALIASES="ft:gpt-4o-...=gpt-6-luna,..."  optional; unknown model names map to the default
    COMPAT_K=4                          glossary and memory hits per chat-completions request

Run locally:
    uvicorn rag_api:app --port 8000
"""
import hmac
import json
import os
import time
import uuid

import openai
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from openai import OpenAI
from pydantic import BaseModel, ConfigDict, Field

import chat_compat
import oss_rag_poc as core  # embedder, Qdrant store, LM wrapper, prompt

BACKEND = os.getenv("RAG_BACKEND", "qdrant")
if BACKEND not in ("azure-search", "qdrant"):
    raise SystemExit(f"RAG_BACKEND must be azure-search or qdrant, not {BACKEND!r}")

# oss_rag_poc reads EMBED_*/LM_* env vars; point them at the Azure OpenAI resource.
os.environ.setdefault("EMBED_ENDPOINT", os.environ["AOAI_ENDPOINT"])
os.environ.setdefault("EMBED_API_KEY", os.environ["AOAI_KEY"])
os.environ.setdefault("LM_ENDPOINT", os.environ["AOAI_ENDPOINT"])
os.environ.setdefault("LM_API_KEY", os.environ["AOAI_KEY"])

API_KEYS = [k.strip() for k in os.getenv("API_KEYS", "").split(",") if k.strip()]
if not API_KEYS:
    raise SystemExit("set API_KEYS")

# Public model name -> (deployment, endpoint, key)
MODELS = {
    "gpt-6-luna": (os.getenv("AOAI_LUNA_DEPLOYMENT", "gpt-6-luna-global"), os.environ["AOAI_ENDPOINT"], os.environ["AOAI_KEY"]),
}
if BACKEND == "qdrant" and os.getenv("FOUNDRY_ENDPOINT"):
    for name, dep in (("deepseek-v4-flash", "DeepSeek-V4-Flash"), ("kimi-k2.6", "Kimi-K2.6")):
        MODELS[name] = (dep, os.environ["FOUNDRY_ENDPOINT"], os.environ["FOUNDRY_KEY"])
DEFAULT_MODEL = "gpt-6-luna"
MODEL_ALIASES = dict(
    pair.split("=", 1) for pair in os.getenv("MODEL_ALIASES", "").split(",") if "=" in pair
)
COMPAT_K = int(os.getenv("COMPAT_K", "4"))


def resolve_model(name: str | None) -> str:
    """Public model name for a client-sent name; unknown names (e.g. ft:gpt-4o-...) -> default."""
    name = (name or "").strip()
    if name in MODELS:
        return name
    alias = MODEL_ALIASES.get(name, "").strip()
    return alias if alias in MODELS else DEFAULT_MODEL

embedder = core.AzureEmbedder()
_lms: dict[str, core.LM] = {}


def lm_for(name: str) -> core.LM:
    if name not in _lms:
        dep, ep, key = MODELS[name]
        lm = core.LM(dep)
        lm.client = OpenAI(base_url=core._v1_base_url(ep), api_key=key)
        _lms[name] = lm
    return _lms[name]


# --------------------------------------------------------------------------- #
# Retrieval backends: (zh, qvec, k, kind) -> [{"zh","en","score"}]
# --------------------------------------------------------------------------- #
if BACKEND == "qdrant":
    store = core.QdrantStore(embedder.name, embedder.dims)
    store.check()

    def search(zh: str, qvec: list[float], k: int, kind: str) -> list[dict]:
        return [{"zh": h["zh"], "en": h["en"], "score": h["score"]} for h in store.hybrid_search(zh, qvec, k, kind)]

    BACKEND_LABEL = "PoC 3: Qdrant hybrid search (jieba sparse + dense, RRF)"
else:
    from azure.core.credentials import AzureKeyCredential
    from azure.search.documents import SearchClient
    from azure.search.documents.models import VectorizedQuery

    search_client = SearchClient(
        endpoint=os.environ["AZURE_SEARCH_ENDPOINT"],
        index_name=os.getenv("AZURE_SEARCH_INDEX", "fgs-translation-memory"),
        credential=AzureKeyCredential(os.environ["AZURE_SEARCH_KEY"]),
    )

    def search(zh: str, qvec: list[float], k: int, kind: str) -> list[dict]:
        res = search_client.search(
            search_text=zh,
            vector_queries=[VectorizedQuery(vector=qvec, k_nearest_neighbors=k, fields="zh_vector")],
            filter=f"kind eq '{kind}'",
            select=["zh", "en"],
            top=k,
        )
        return [{"zh": r["zh"], "en": r["en"], "score": r["@search.score"]} for r in res]

    BACKEND_LABEL = "PoC 2: Azure AI Search hybrid search (BM25 + vector)"


def retrieve(zh: str, k: int) -> tuple[list[dict], list[dict], dict]:
    t0 = time.perf_counter()
    qvec = embedder.embed([zh])[0]
    t1 = time.perf_counter()
    glossary = search(zh, qvec, k, "glossary")
    examples = search(zh, qvec, k, "sentence")
    t2 = time.perf_counter()
    return glossary, examples, {"embed": round((t1 - t0) * 1000), "search": round((t2 - t1) * 1000)}


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #
app = FastAPI(title=f"FGS RAG translation API ({BACKEND})", description=BACKEND_LABEL, version="1.0")


def require_key(authorization: str = Header(default="")) -> None:
    token = authorization.removeprefix("Bearer ").strip()
    if not any(hmac.compare_digest(token, k) for k in API_KEYS):
        raise HTTPException(401, "missing or invalid API key", headers={"WWW-Authenticate": "Bearer"})


class TranslateRequest(BaseModel):
    text: str = Field(min_length=1, max_length=2000, description="Chinese source text")
    model: str = Field(DEFAULT_MODEL, description="see GET /v1/models")
    k: int = Field(4, ge=1, le=10, description="glossary and memory hits to retrieve, each")
    include_context: bool = Field(False, description="return the retrieved glossary and examples")


class RetrieveRequest(BaseModel):
    text: str = Field(min_length=1, max_length=2000)
    k: int = Field(4, ge=1, le=10)


@app.get("/healthz")
def healthz():
    return {"status": "ok", "backend": BACKEND}


@app.get("/v1/models", dependencies=[Depends(require_key)])
def list_models():
    # "object"/"data" make it readable by the OpenAI SDK's models.list().
    return {
        "object": "list",
        "data": [{"id": m, "object": "model", "created": 0, "owned_by": "fgs-rag"} for m in MODELS],
        "default": DEFAULT_MODEL,
        "models": list(MODELS),
    }


@app.post("/v1/retrieve", dependencies=[Depends(require_key)])
def retrieve_endpoint(req: RetrieveRequest):
    glossary, examples, t = retrieve(req.text, req.k)
    return {"backend": BACKEND, "glossary": glossary, "examples": examples, "timings_ms": t}


@app.post("/v1/translate", dependencies=[Depends(require_key)])
def translate_endpoint(req: TranslateRequest):
    if req.model not in MODELS:
        raise HTTPException(400, f"unknown model {req.model!r}; choose one of {list(MODELS)}")
    t_start = time.perf_counter()
    glossary, examples, t = retrieve(req.text, req.k)
    t0 = time.perf_counter()
    text, usage = lm_for(req.model).chat(core.build_prompt(req.text, glossary, examples))
    t["generation"] = round((time.perf_counter() - t0) * 1000)
    t["total"] = round((time.perf_counter() - t_start) * 1000)
    out = {
        "translation": text,
        "model": req.model,
        "backend": BACKEND,
        "timings_ms": t,
        "usage": {
            "prompt_tokens": usage.get("prompt"),
            "completion_tokens": usage.get("completion"),
            "reasoning_tokens": usage.get("reasoning", 0),
        },
    }
    if req.include_context:
        out["context"] = {"glossary": glossary, "examples": examples}
    return out


# --------------------------------------------------------------------------- #
# OpenAI-compatible chat completions (issue #23)
# --------------------------------------------------------------------------- #
COMPAT_PATH = "/v1/chat/completions"
UNSUPPORTED = ("tools", "functions", "tool_choice", "function_call", "logprobs", "top_logprobs")


class ChatRequest(BaseModel):
    model_config = ConfigDict(extra="allow")  # ignore OpenAI fields we don't use
    model: str = ""
    messages: list[dict] = Field(min_length=1)
    stream: bool = False
    temperature: float | None = None
    top_p: float | None = None
    max_tokens: int | None = None
    max_completion_tokens: int | None = None
    response_format: dict | None = None
    stop: str | list[str] | None = None
    seed: int | None = None
    n: int | None = None


def _oai_error(status: int, message: str, etype: str = "invalid_request_error", code: str | None = None):
    return JSONResponse({"error": {"message": message, "type": etype, "param": None, "code": code}}, status_code=status)


@app.exception_handler(HTTPException)
async def _http_error(request: Request, exc: HTTPException):
    if request.url.path == COMPAT_PATH:
        etype = "authentication_error" if exc.status_code == 401 else "invalid_request_error"
        code = "invalid_api_key" if exc.status_code == 401 else None
        resp = _oai_error(exc.status_code, str(exc.detail), etype, code)
    else:
        resp = JSONResponse({"detail": exc.detail}, status_code=exc.status_code)
    for k, v in (exc.headers or {}).items():
        resp.headers[k] = v
    return resp


@app.exception_handler(RequestValidationError)
async def _validation_error(request: Request, exc: RequestValidationError):
    if request.url.path == COMPAT_PATH:
        first = exc.errors()[0] if exc.errors() else {}
        loc = ".".join(str(x) for x in first.get("loc", ()) if x != "body")
        return _oai_error(400, f"{loc}: {first.get('msg', 'invalid request')}")
    return JSONResponse({"detail": jsonable_encoder(exc.errors())}, status_code=422)


def _lm_kwargs(lm: core.LM, req: ChatRequest) -> dict:
    """Model-required params from LM._params(), plus the client's params the model accepts."""
    kw = dict(lm._params())
    reasoning_model = "temperature" not in kw  # gpt-5*/gpt-6*/o*: default sampling only
    if not reasoning_model:
        for name in ("temperature", "top_p", "stop"):
            if getattr(req, name) is not None:
                kw[name] = getattr(req, name)
    limit = req.max_completion_tokens or req.max_tokens
    if limit:
        kw["max_completion_tokens"] = limit
    if req.response_format:
        kw["response_format"] = req.response_format
    if req.seed is not None:
        kw["seed"] = req.seed
    if lm.extra_body:
        kw["extra_body"] = lm.extra_body
    return kw


@app.post(COMPAT_PATH, dependencies=[Depends(require_key)])
def chat_completions(req: ChatRequest, x_rag_debug: str = Header(default="")):
    for name in UNSUPPORTED:
        if (req.model_extra or {}).get(name):
            return _oai_error(400, f"'{name}' is not supported by this translation service")
    if req.n not in (None, 1):
        return _oai_error(400, "only n=1 is supported")
    try:
        parsed = chat_compat.parse_messages(req.messages)
    except chat_compat.CompatError as e:
        return _oai_error(400, str(e))

    public = resolve_model(req.model)
    lm = lm_for(public)
    echo_model = req.model or public
    t_start = time.perf_counter()
    glossary, examples, t = retrieve(parsed.input, COMPAT_K)
    messages = chat_compat.build_messages(parsed, glossary, examples, core.SYSTEM_PROMPT)
    kw = _lm_kwargs(lm, req)
    cid = "chatcmpl-" + uuid.uuid4().hex
    created = int(time.time())
    debug = x_rag_debug.strip() not in ("", "0", "false")
    headers = {"x-rag-backend": BACKEND, "x-rag-model": public}

    if req.stream:
        try:
            upstream = lm.client.chat.completions.create(
                model=lm.deployment, messages=messages, stream=True,
                stream_options={"include_usage": True}, **kw)
        except openai.APIStatusError as e:
            return _oai_error(e.status_code, f"upstream model error: {e.message}", "api_error")

        def events():
            try:
                for chunk in upstream:
                    d = chunk.model_dump(exclude_none=True)
                    if not d.get("choices") and not d.get("usage"):
                        continue  # Azure prompt-filter chunks
                    d.update(id=cid, created=created, model=echo_model)
                    yield f"data: {json.dumps(d, ensure_ascii=False)}\n\n"
            except openai.APIError as e:
                yield f"data: {json.dumps({'error': {'message': str(e), 'type': 'api_error'}})}\n\n"
            yield "data: [DONE]\n\n"

        headers["x-rag-timings"] = json.dumps(t) if debug else ""
        headers = {k: v for k, v in headers.items() if v}
        return StreamingResponse(events(), media_type="text/event-stream", headers=headers)

    try:
        t0 = time.perf_counter()
        resp = lm.client.chat.completions.create(model=lm.deployment, messages=messages, **kw)
        content = resp.choices[0].message.content or ""
        finish = resp.choices[0].finish_reason
        usage = resp.usage.model_dump(exclude_none=True) if resp.usage else None
        guard = None
        if parsed.envelope is not None:
            # The client json.loads() the reply and reads ["output"]: make sure that works.
            fixed = chat_compat.parse_output(content)
            if fixed is None:
                retry = lm.client.chat.completions.create(
                    model=lm.deployment, messages=messages, **{**kw, "response_format": {"type": "json_object"}})
                fixed = chat_compat.parse_output(retry.choices[0].message.content or "")
                guard = "retried"
                if fixed is None:
                    fixed, guard = chat_compat.wrap_output(content), "wrapped"
            content = fixed
        t["generation"] = round((time.perf_counter() - t0) * 1000)
    except openai.APIStatusError as e:
        return _oai_error(e.status_code, f"upstream model error: {e.message}", "api_error")
    t["total"] = round((time.perf_counter() - t_start) * 1000)

    body = {
        "id": cid,
        "object": "chat.completion",
        "created": created,
        "model": echo_model,
        "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": finish}],
        "usage": usage,
    }
    if debug:
        headers["x-rag-timings"] = json.dumps(t)
        body["rag_context"] = {"model": public, "glossary": glossary, "examples": examples,
                               "json_guard": guard, "lm_messages": messages}
    return JSONResponse(body, headers=headers)
