"""
Portable RAG proof-of-concept for FGS Chinese -> English translation (issue #22).

Third PoC, after `azure_rag_poc.py` (Azure AI Search, #17) and `grep_rag_poc.py`
(#18). The goal is less lock-in:

  * Vector store: Qdrant (Apache-2.0). The same code runs against
      - embedded local mode (a folder on disk, no server, no Docker),
      - a Qdrant server on a laptop (`docker compose up`), or
      - a Qdrant container on Azure (Container Apps / AKS).
    Only QDRANT_URL / QDRANT_API_KEY / QDRANT_PATH change.
  * Retrieval: hybrid = dense embedding + sparse lexical vector, fused with RRF.
    The lexical half uses jieba word segmentation done client-side, with IDF
    applied by Qdrant, so glossary terms get exact-term hits on every host.
  * LM: any deployment behind an OpenAI-compatible /openai/v1 endpoint.
    gpt-6-luna is the default; DeepSeek-V4-Flash and Kimi-K2.6 (open weights,
    also sold by Azure on a Foundry resource) are chosen with LM_DEPLOYMENT or
    --lm. A local vLLM server works with the same client.

Setup:
    pip install qdrant-client jieba openai python-dotenv
    # optional local embedder: pip install sentence-transformers

Env (.env):
    # LM: OpenAI-compatible v1 base URL of the Azure resource
    #   Azure OpenAI resource : https://<res>.openai.azure.com/openai/v1/
    #   Foundry resource      : https://<res>.services.ai.azure.com/openai/v1/
    LM_ENDPOINT=...            # default: derived from AZURE_OPENAI_ENDPOINT
    LM_API_KEY=...             # default: AZURE_OPENAI_KEY
    LM_DEPLOYMENT=gpt-6-luna   # deployment name; DeepSeek-V4-Flash / Kimi-K2.6
    LM_REASONING_EFFORT=none   # sent to gpt-5*/gpt-6*/o* and Kimi* deployments
    LM_EXTRA_BODY={}           # JSON merged into the request (e.g. thinking toggles)

    # Embeddings
    EMBEDDER=azure             # azure | bge-m3
    EMBED_ENDPOINT=...         # default: LM_ENDPOINT
    EMBED_API_KEY=...          # default: LM_API_KEY
    EMBED_DEPLOYMENT=text-embedding-3-small
    EMBED_DIMS=384             # Matryoshka truncation, as in #17

    # Vector store (QDRANT_URL wins; otherwise embedded mode in QDRANT_PATH)
    QDRANT_URL=http://localhost:6333
    QDRANT_API_KEY=
    QDRANT_PATH=qdrant_data
    QDRANT_COLLECTION=fgs_tm

Usage:
    python oss_rag_poc.py create-index
    python oss_rag_poc.py ingest blia_terminology.tsv hb_glossary_v2v3.tsv data/fgsft3.jsonl
    python oss_rag_poc.py query "人間音緣星雲大師佛教歌曲發表會"
    python oss_rag_poc.py translate "在今年的活動中，共有五十首全新創作的歌曲被選入。"
    python oss_rag_poc.py translate --lm DeepSeek-V4-Flash "..."
    python oss_rag_poc.py info
    python oss_rag_poc.py resparse   # after changing the keyword weighting
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import sys
import time
import uuid
import zlib
from collections import Counter
from typing import Iterable, Protocol

from dotenv import load_dotenv
from openai import OpenAI
from qdrant_client import QdrantClient, models

load_dotenv()

SYSTEM_PROMPT = "你是一個佛學專家,精通中英文佛教詞彙,會將輸入中文翻譯為英文."
DENSE, SPARSE = "dense", "sparse"


def _env(name: str, default: str | None = None) -> str | None:
    v = os.getenv(name)
    return v if v not in (None, "") else default


def _v1_base_url(endpoint: str) -> str:
    """Turn a resource endpoint into its OpenAI-compatible v1 base URL."""
    endpoint = endpoint.rstrip("/")
    return endpoint if endpoint.endswith("/openai/v1") else endpoint + "/openai/v1"


def _lm_endpoint() -> str:
    ep = _env("LM_ENDPOINT") or _env("AZURE_OPENAI_ENDPOINT")
    if not ep:
        sys.exit("set LM_ENDPOINT (or AZURE_OPENAI_ENDPOINT)")
    return _v1_base_url(ep)


def _lm_key() -> str:
    key = _env("LM_API_KEY") or _env("AZURE_OPENAI_KEY")
    if not key:
        sys.exit("set LM_API_KEY (or AZURE_OPENAI_KEY)")
    return key


# --------------------------------------------------------------------------- #
# Embedders
# --------------------------------------------------------------------------- #
class Embedder(Protocol):
    name: str
    dims: int

    def embed(self, texts: list[str]) -> list[list[float]]: ...


class AzureEmbedder:
    """text-embedding-3-* on an Azure resource, truncated to `dims` dimensions."""

    def __init__(self) -> None:
        self.deployment = _env("EMBED_DEPLOYMENT", _env("AZURE_OPENAI_EMBED_DEPLOYMENT", "text-embedding-3-small"))
        self.dims = int(_env("EMBED_DIMS", _env("AZURE_OPENAI_EMBED_DIMS", "384")))
        self.name = f"azure:{self.deployment}"
        ep = _env("EMBED_ENDPOINT")
        self.client = OpenAI(
            base_url=_v1_base_url(ep) if ep else _lm_endpoint(),
            api_key=_env("EMBED_API_KEY") or _lm_key(),
        )

    def embed(self, texts: list[str]) -> list[list[float]]:
        resp = self.client.embeddings.create(model=self.deployment, input=texts, dimensions=self.dims)
        return [d.embedding for d in resp.data]


class BgeM3Embedder:
    """BAAI/bge-m3 run locally (1024-d dense). For a fully self-hosted stack."""

    def __init__(self) -> None:
        from sentence_transformers import SentenceTransformer  # optional dependency

        self.model = SentenceTransformer("BAAI/bge-m3")
        self.dims = self.model.get_sentence_embedding_dimension()
        self.name = "local:BAAI/bge-m3"

    def embed(self, texts: list[str]) -> list[list[float]]:
        return self.model.encode(texts, normalize_embeddings=True).tolist()


def make_embedder() -> Embedder:
    kind = _env("EMBEDDER", "azure")
    if kind == "azure":
        return AzureEmbedder()
    if kind == "bge-m3":
        return BgeM3Embedder()
    sys.exit(f"unknown EMBEDDER={kind!r} (expected azure | bge-m3)")


# --------------------------------------------------------------------------- #
# Lexical (sparse) vectors: jieba tokens -> hashed term-frequency vector.
# Qdrant applies IDF (Modifier.IDF), giving BM25-like keyword scoring that
# behaves identically in embedded mode, a local server and on Azure.
# --------------------------------------------------------------------------- #
_jieba = None


def _tokenize(text: str) -> list[str]:
    global _jieba
    if _jieba is None:
        import jieba

        jieba.setLogLevel(logging.WARNING)
        _jieba = jieba
    toks = []
    for t in _jieba.cut_for_search(text):
        t = t.strip().lower()
        if t and any(ch.isalnum() for ch in t):
            toks.append(t)
    return toks


# BM25 term-frequency part for documents; Qdrant's IDF modifier supplies the idf
# part at query time. Average lengths (jieba tokens) were measured on the full
# corpus; each search is filtered to one kind, so each kind is normalised against
# its own average. Without length normalisation, long glossary entries that
# repeat common tokens outrank the exact short term (e.g. 般若波羅蜜多心經).
BM25_K1, BM25_B = 1.2, 0.75
AVG_TOKENS = {"glossary": 4.0, "sentence": 14.8}


def sparse_vector(text: str, kind: str | None = None) -> models.SparseVector:
    """Query vector when `kind` is None (each token weighted 1); else a document
    vector with BM25-saturated, length-normalised term frequencies."""
    toks = _tokenize(text)
    counts = Counter(zlib.crc32(t.encode("utf-8")) for t in toks)
    if not counts:
        return models.SparseVector(indices=[], values=[])
    idx = sorted(counts)
    if kind is None:
        return models.SparseVector(indices=idx, values=[1.0] * len(idx))
    norm = BM25_K1 * (1 - BM25_B + BM25_B * len(toks) / AVG_TOKENS.get(kind, 10.0))
    return models.SparseVector(
        indices=idx, values=[counts[i] * (BM25_K1 + 1) / (counts[i] + norm) for i in idx]
    )


# --------------------------------------------------------------------------- #
# Vector store
# --------------------------------------------------------------------------- #
class QdrantStore:
    """Hybrid (dense + sparse, RRF) store. Records which embedder built it."""

    def __init__(self, embedder_name: str, dims: int) -> None:
        url = _env("QDRANT_URL")
        if url:
            self.client = QdrantClient(url=url, api_key=_env("QDRANT_API_KEY"), timeout=60)
            self.where = url
        else:
            path = _env("QDRANT_PATH", "qdrant_data")
            self.client = QdrantClient(path=path)
            self.where = f"embedded:{path}"
        self.collection = _env("QDRANT_COLLECTION", "fgs_tm")
        self.meta = {"embedder": embedder_name, "dims": dims}

    def create(self) -> None:
        if self.client.collection_exists(self.collection):
            self.client.delete_collection(self.collection)
        self.client.create_collection(
            self.collection,
            vectors_config={DENSE: models.VectorParams(size=self.meta["dims"], distance=models.Distance.COSINE)},
            sparse_vectors_config={SPARSE: models.SparseVectorParams(modifier=models.Modifier.IDF)},
            metadata=self.meta,
        )
        if not self.where.startswith("embedded:"):  # embedded mode ignores payload indexes
            self.client.create_payload_index(self.collection, "kind", models.PayloadSchemaType.KEYWORD)

    def check(self) -> None:
        """Refuse to mix vector spaces: the query embedder must match the index."""
        if not self.client.collection_exists(self.collection):
            sys.exit(f"collection '{self.collection}' not found at {self.where}; run create-index + ingest")
        stored = self.client.get_collection(self.collection).config.metadata or {}
        if stored.get("embedder") != self.meta["embedder"] or int(stored.get("dims", -1)) != self.meta["dims"]:
            sys.exit(
                f"embedder mismatch: index built with {stored}, current config is {self.meta}. "
                "Re-run create-index + ingest, or change EMBEDDER/EMBED_* back."
            )

    def upsert(self, docs: list[dict], vectors: list[list[float]]) -> None:
        points = [
            models.PointStruct(
                id=str(uuid.uuid5(uuid.NAMESPACE_URL, d["id"])),
                vector={DENSE: v, SPARSE: sparse_vector(d["zh"], d["kind"])},
                payload={"doc_id": d["id"], "kind": d["kind"], "zh": d["zh"], "en": d["en"]},
            )
            for d, v in zip(docs, vectors)
        ]
        self.client.upsert(self.collection, points=points, wait=True)

    def hybrid_search(self, zh: str, qvec: list[float], k: int, kind: str | None = None) -> list[dict]:
        flt = (
            models.Filter(must=[models.FieldCondition(key="kind", match=models.MatchValue(value=kind))])
            if kind
            else None
        )
        prefetch = [models.Prefetch(query=qvec, using=DENSE, filter=flt, limit=k * 4)]
        sv = sparse_vector(zh)
        if sv.indices:
            prefetch.append(models.Prefetch(query=sv, using=SPARSE, filter=flt, limit=k * 4))
        res = self.client.query_points(
            self.collection,
            prefetch=prefetch,
            query=models.FusionQuery(fusion=models.Fusion.RRF),
            limit=k,
            with_payload=True,
        )
        return [{**p.payload, "score": p.score} for p in res.points]

    def count(self) -> dict:
        def n(kind=None):
            flt = (
                models.Filter(must=[models.FieldCondition(key="kind", match=models.MatchValue(value=kind))])
                if kind
                else None
            )
            return self.client.count(self.collection, count_filter=flt, exact=True).count

        return {"total": n(), "glossary": n("glossary"), "sentence": n("sentence")}


# --------------------------------------------------------------------------- #
# LM
# --------------------------------------------------------------------------- #
class LM:
    """Chat Completions against any OpenAI-compatible /openai/v1 deployment."""

    def __init__(self, deployment: str | None = None) -> None:
        self.deployment = deployment or _env("LM_DEPLOYMENT", _env("AZURE_OPENAI_CHAT_DEPLOYMENT", "gpt-6-luna"))
        self.client = OpenAI(base_url=_lm_endpoint(), api_key=_lm_key())
        self.extra_body = json.loads(_env("LM_EXTRA_BODY", "{}"))

    def _params(self) -> dict:
        d = self.deployment.lower()
        if d.startswith(("gpt-5", "gpt-6", "o1", "o3", "o4")):
            # OpenAI reasoning models: default temperature only; reasoning effort
            # starts at `none`, per OpenAI's GPT-4.x -> gpt-6-luna migration note.
            return {"reasoning_effort": _env("LM_REASONING_EFFORT", "none")}
        # DeepSeek / Kimi / local open-weight models: low temperature for
        # consistent terminology.
        params = {"temperature": float(_env("LM_TEMPERATURE", "0.2"))}
        if d.startswith("kimi"):
            # Kimi-K2.6 thinks by default on Foundry (450-3,100 reasoning tokens
            # per sentence, up to ~11 s). `reasoning_effort: none` turns it off;
            # Foundry rejects Moonshot's own `thinking` / `chat_template_kwargs`.
            params["reasoning_effort"] = _env("LM_REASONING_EFFORT", "none")
        return params

    def chat(self, messages: list[dict]) -> tuple[str, dict]:
        kwargs = {"model": self.deployment, "messages": messages, **self._params()}
        if self.extra_body:
            kwargs["extra_body"] = self.extra_body
        resp = self.client.chat.completions.create(**kwargs)
        u = resp.usage
        usage = {"prompt": u.prompt_tokens, "completion": u.completion_tokens} if u else {}
        details = getattr(u, "completion_tokens_details", None) if u else None
        if details is not None and getattr(details, "reasoning_tokens", None) is not None:
            usage["reasoning"] = details.reasoning_tokens
        return (resp.choices[0].message.content or "").strip(), usage


# --------------------------------------------------------------------------- #
# Loading records (same formats as azure_rag_poc.py)
# --------------------------------------------------------------------------- #
def _doc_id(kind: str, zh: str) -> str:
    return f"{kind}-{hashlib.sha1(zh.encode('utf-8')).hexdigest()}"


def load_tsv(path: str) -> Iterable[dict]:
    """Glossary TSV: '#Chinese<TAB>#English' header then zh<TAB>en rows."""
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.rstrip("\n")
            if not line or line.startswith("#"):
                continue
            parts = line.split("\t")
            if len(parts) < 2 or not parts[0].strip() or not parts[1].strip():
                continue
            zh, en = parts[0].strip(), parts[1].strip()
            yield {"id": _doc_id("glossary", zh), "kind": "glossary", "zh": zh, "en": en}


def load_jsonl(path: str) -> Iterable[dict]:
    """Augmented jsonl: translation.phrase + translation.sentences[].{zh,en}."""
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            tr = json.loads(line).get("translation")
            if not tr:
                continue
            phrase = tr.get("phrase") or {}
            if phrase.get("zh") and phrase.get("en"):
                zh = phrase["zh"].strip()
                yield {"id": _doc_id("glossary", zh), "kind": "glossary", "zh": zh, "en": phrase["en"].strip()}
            for s in tr.get("sentences", []):
                if s.get("zh") and s.get("en"):
                    zh = s["zh"].strip()
                    yield {"id": _doc_id("sentence", zh), "kind": "sentence", "zh": zh, "en": s["en"].strip()}


def load_records(paths: list[str]) -> Iterable[dict]:
    for path in paths:
        yield from (load_tsv if path.endswith(".tsv") else load_jsonl)(path)


# --------------------------------------------------------------------------- #
# Commands
# --------------------------------------------------------------------------- #
def _store_and_embedder() -> tuple[QdrantStore, Embedder]:
    emb = make_embedder()
    return QdrantStore(emb.name, emb.dims), emb


def resparse() -> None:
    """Recompute every point's sparse vector from its stored zh text (no
    re-embedding). Run after changing sparse_vector()'s weighting."""
    store, _ = _store_and_embedder()
    store.check()
    offset, done = None, 0
    while True:
        pts, offset = store.client.scroll(store.collection, limit=512, offset=offset, with_payload=["zh", "kind"])
        if not pts:
            break
        store.client.update_vectors(
            store.collection,
            points=[models.PointVectors(id=p.id, vector={SPARSE: sparse_vector(p.payload["zh"], p.payload["kind"])})
                    for p in pts],
            wait=True,
        )
        done += len(pts)
        print(f"  {done} points", file=sys.stderr)
        if offset is None:
            break
    print(f"done: sparse vectors recomputed for {done} points")


def create_index() -> None:
    store, emb = _store_and_embedder()
    store.create()
    print(f"collection '{store.collection}' created at {store.where} ({emb.name}, {emb.dims}-d + jieba sparse)")


def ingest(paths: list[str], batch_size: int = 128, limit: int | None = None) -> None:
    store, emb = _store_and_embedder()
    store.check()
    seen: set[str] = set()
    batch: list[dict] = []
    total = 0

    def flush() -> None:
        nonlocal total
        if batch:
            store.upsert(batch, emb.embed([d["zh"] for d in batch]))
            total += len(batch)
            print(f"  upserted {total}", file=sys.stderr)
            batch.clear()

    for rec in load_records(paths):
        if rec["id"] in seen:
            continue
        seen.add(rec["id"])
        batch.append(rec)
        if len(batch) >= batch_size:
            flush()
        if limit is not None and total + len(batch) >= limit:
            break
    flush()
    print(f"done: {total} unique documents ingested; collection now {store.count()}")


def retrieve(store: QdrantStore, emb: Embedder, zh: str, k: int, timings: dict) -> tuple[list[dict], list[dict]]:
    """Glossary + sentence-TM hits for one input; one embedding call for both."""
    t0 = time.perf_counter()
    qvec = emb.embed([zh])[0]
    t1 = time.perf_counter()
    glossary = store.hybrid_search(zh, qvec, k, kind="glossary")
    examples = store.hybrid_search(zh, qvec, k, kind="sentence")
    t2 = time.perf_counter()
    timings["embed_ms"] = (t1 - t0) * 1000
    timings["search_ms"] = (t2 - t1) * 1000
    return glossary, examples


def build_prompt(zh: str, glossary: list[dict], examples: list[dict]) -> list[dict]:
    """Same prompt shape as azure_rag_poc.py, so the PoCs compare like for like."""
    ctx = []
    if glossary:
        ctx.append("詞彙對照 (glossary):")
        ctx += [f"  {g['zh']} => {g['en']}" for g in glossary]
    if examples:
        ctx.append("\n翻譯範例 (translation memory):")
        for e in examples:
            ctx.append(f"  中文: {e['zh']}\n  英文: {e['en']}")
    user = ("\n".join(ctx) + "\n\n" if ctx else "") + f"請翻譯以下中文為英文:\n{zh}"
    return [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": user}]


def translate(zh: str, k: int = 4, lm_name: str | None = None, show_context: bool = False) -> str:
    store, emb = _store_and_embedder()
    store.check()
    lm = LM(lm_name)
    t = {}
    glossary, examples = retrieve(store, emb, zh, k, t)
    messages = build_prompt(zh, glossary, examples)
    if show_context:
        print(messages[1]["content"], "\n---", file=sys.stderr)
    t0 = time.perf_counter()
    out, usage = lm.chat(messages)
    gen_ms = (time.perf_counter() - t0) * 1000
    print(
        f"⏱ {lm.deployment}: retrieval {t['embed_ms'] + t['search_ms']:.0f}ms "
        f"(embed {t['embed_ms']:.0f} · search {t['search_ms']:.0f}) · generation {gen_ms:.0f}ms "
        f"· tokens {usage}",
        file=sys.stderr,
    )
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description="FGS portable RAG PoC (Qdrant + OpenAI-compatible LM), issue #22")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("create-index", help="(re)create the Qdrant collection")
    p_ing = sub.add_parser("ingest", help="load glossary .tsv / augmented .jsonl files")
    p_ing.add_argument("paths", nargs="+")
    p_ing.add_argument("--limit", type=int, default=None, help="cap the number of unique docs")
    p_q = sub.add_parser("query", help="show hybrid retrieval results")
    p_q.add_argument("zh")
    p_q.add_argument("-k", type=int, default=5)
    p_t = sub.add_parser("translate", help="retrieve + translate")
    p_t.add_argument("zh")
    p_t.add_argument("-k", type=int, default=4)
    p_t.add_argument("--lm", help="LM deployment name (overrides LM_DEPLOYMENT)")
    p_t.add_argument("--show-context", action="store_true", help="print the retrieved prompt context")
    sub.add_parser("info", help="show store location, embedder and document counts")
    sub.add_parser("resparse", help="recompute sparse (keyword) vectors in place, no re-embedding")
    args = ap.parse_args()

    if args.cmd == "create-index":
        create_index()
    elif args.cmd == "ingest":
        ingest(args.paths, limit=args.limit)
    elif args.cmd == "query":
        store, emb = _store_and_embedder()
        store.check()
        t = {}
        glossary, examples = retrieve(store, emb, args.zh, args.k, t)
        for r in glossary + examples:
            print(f"[{r['kind']:8s} {r['score']:.3f}] {r['zh']}  =>  {r['en']}")
        print(f"⏱ embed {t['embed_ms']:.0f}ms · search {t['search_ms']:.0f}ms", file=sys.stderr)
    elif args.cmd == "translate":
        print(translate(args.zh, k=args.k, lm_name=args.lm, show_context=args.show_context))
    elif args.cmd == "resparse":
        resparse()
    elif args.cmd == "info":
        store, emb = _store_and_embedder()
        store.check()
        print(json.dumps({"store": store.where, "collection": store.collection, **store.meta, **store.count()},
                         ensure_ascii=False, indent=2))


if __name__ == "__main__":
    sys.exit(main())
