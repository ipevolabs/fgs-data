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

Run locally:
    uvicorn rag_api:app --port 8000
"""
import hmac
import os
import time

from fastapi import Depends, FastAPI, Header, HTTPException
from openai import OpenAI
from pydantic import BaseModel, Field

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
    return {"default": DEFAULT_MODEL, "models": list(MODELS)}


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
