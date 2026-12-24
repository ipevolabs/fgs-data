# fgs-data

Fo Guang Shan (佛光山) Buddhist glossary data, and the tooling that turns it into
Chinese→English translation datasets.

Buddhist material is hard to translate consistently. 般若 is rendered "Prajna" in
one glossary entry and "Wisdom" in the next; 國際佛光會 has an official English
name (Buddha's Light International Association) that no general-purpose model
reliably produces. This repository collects the bilingual source material that
Fo Guang Shan and the BLIA have already settled on, and builds from it the
datasets needed to make a translator — finetuned or retrieval-augmented — use
that same vocabulary every time.

## What's here

**Source material**

* `blia_terminology.tsv`, `hb_glossary_v2v3.tsv` — zh↔en terminology glossaries
  (~200 and ~9,700 entries), from BLIA organisational names to sutra titles and
  full couplets.
* `01.docx` … `12.docx` — a year of side-by-side bilingual daily readings
  (Venerable Master Hsing Yun's 祈願文 and Pearls of Wisdom pieces, one file per
  month), stored as zh/en table pairs.
* `data/*.jsonl` — the augmented and finetune-ready datasets derived from the
  above.

**Pipeline**

| Stage | Tool |
|---|---|
| Extract zh/en pairs from the `.docx` readings | `process.py` |
| Merge, de-duplicate and correct glossary files | `hb_utils.py` |
| Expand bare glossary phrases into full example sentence pairs via an LLM | `hb_process.py`, `glossary_augumentation.py` |
| Repair malformed augmented entries | `filter_dataset.py` |
| Convert to OpenAI chat format and run the finetune | `fgsda_to_oaift.py`, `openai_finetune.py` |
| Chat with the resulting model | `testftm_ui.py` (Chainlit) |

**Retrieval instead of finetuning**

Two proofs-of-concept replace the finetuned translator with retrieval at
inference time, so new terminology lands without retraining:

* `azure_rag_poc.py` — hybrid keyword + vector retrieval over Azure AI Search.
* `grep_rag_poc.py` — no embeddings and no vector store at all; an LLM drives
  plain `grep` over the translation memory in a loop. Written up in
  `grep-based-rag.md`.
* `oss_rag_poc.py` — portable version (#22): open-source Qdrant as the vector
  store (embedded on a laptop, `docker compose up`, or a container on Azure),
  hybrid dense + jieba-keyword retrieval, and any OpenAI-compatible LM
  deployment (default `gpt-6-luna`; `DeepSeek-V4-Flash` / `Kimi-K2.6` via
  `--lm`). See [Portable RAG PoC](#portable-rag-poc-oss_rag_pocpy) below.

**Evaluation**

* `wer/` — Word Error Rate for ASR transcripts of these talks, with jieba
  segmentation for Chinese. See `wer/README.md`.
* `ytplaylists.py` — pulls the YouTube playlists listed below, used as test audio.

## Setup
```
python -m venv venv
. venv/bin/activate
pip install -r requirements.txt
```

## Example Usage

```
python process.py 01.docx
```

## List of Narrative Playlists
could be used as testing datasets
* Jan: https://youtube.com/playlist?list=PLRcizuixTNe-Qz77MlFMH9kpVZ12y3Mf6&si=8om6BKYXFX_8Fktb
* Feb: https://youtube.com/playlist?list=PLRcizuixTNe_YlfqnFjq0S6NS3HDKleBf&si=r37CLp_i0e34EaB0
* March: https://youtube.com/playlist?list=PLRcizuixTNe_DUA06ahlccyz3Q0gKPLTv&si=_xODaT45mCcnzjYK
* April: https://youtube.com/playlist?list=PLRcizuixTNe-aCGw8bl3ucFDulQCNbfwy&si=WqErfJ_iFsnETvAj
* May: https://youtube.com/playlist?list=PLRcizuixTNe9A42S5m8lZKBD_g2kBhhuA&si=1hvVP-dW-_xRoyhG
* June: https://youtube.com/playlist?list=PLRcizuixTNe-drD11UL-osZoZtQF0VqGP&si=dcpL5N05EM9eUd7j
* Aug: https://youtube.com/playlist?list=PLRcizuixTNe-mNxmRw1TRdHkvGNA3q7D4&si=OCf9hDtuIUdH6Tjq
* Dec: https://youtube.com/playlist?list=PLRcizuixTNe8E-ExcCerY4WHhQ18VCY4G&si=U_cphBMdTo21uca4

### Glossary
* convert it to UTF-8 first
```sh
iconv -t utf8 -f big5 hb_glossary.txt > hb_glossary_v2_utf8.txt
```

* example usage:
generating 4 sentences per entry from entry 100 to 200 in `hb_glossary_vt_utf8.txt` using model `gpt-4o`
```
python hb_process.py hb_glossary_v2_utf8.txt --skip=100 --endidx=200 --nsentences=4 --model="gpt-4o" --outfile=fgsft1.jsonl
```
if everything goes well, the augumented data should be in `fgsft1.jsonl`

### Post augumentation fix
It happens time to time that some of these augumented entries are malform.  We proposed a tool to fix it.
* example usage
```
python  filter_dataset.py fgsft2.jsonl
```

* example output
```
fix entries:
{'normal': 4365, 'malform': 0, 'multi': 19, 'multi2': 9, 'no_en': 1, 'extra_list': 4, 'inconsist_en': 6, 'others': 0}
number of fixed entries: 112
fixed_fgs.jsonl saved
```

### Convert for finetune
```
python fgsda_to_oaift.py fgsft3.jsonl fgsoai
```
```
Map: 100%|████████████████████████████████████████████████████████████| 4474/4474 [00:00<00:00, 64330.87 examples/s]
Map: 100%|██████████████████████████████████████████████████████████| 22566/22566 [00:00<00:00, 67042.69 examples/s]
Creating json from Arrow format: 100%|█████████████████████████████████████████████| 23/23 [00:00<00:00, 327.80ba/s]
Finetune dataset file fgsoai.jsonl saved. File is valid = True
```

You can upload `fgsoai.jsonl` to OpenAI finetune console to create a new finetune job.

### UI test
```
chainlit run --port 8100 testftm_ui.py -w
```

### Find duplicated entries
```
python hb_utils.py listdup blia_terminology.tsv hb_glossary_v2v3.tsv > blipdup.txt 
```

### Adjust entries
It can merge and adjust multiple glossory files in TSV format
```
python hb_utils.py adjust blia_terminology.tsv blia_terminology_0327.tsv > blia_terminology_corrected.tsv 
python hb_utils.py adjust blia_terminology_0327.tsv > blia_terminology_corrected.tsv 
```

### Dump the augumented entries(for finetune) in a readable form
python hb_utils.py dumpftjson fgsft_202503.jsonl > fgsft_202503.csv

## Portable RAG PoC (`oss_rag_poc.py`)

Issue #22. Same CLI shape as `azure_rag_poc.py`, but nothing in it is tied to
Azure AI Search, and the LM is chosen by deployment name.

```sh
pip install -r requirements.txt
# .env: LM_ENDPOINT/LM_API_KEY (or the AZURE_OPENAI_* ones), LM_DEPLOYMENT,
#       EMBED_DEPLOYMENT, EMBED_DIMS=384 -- see the docstring for all options
python oss_rag_poc.py create-index
python oss_rag_poc.py ingest blia_terminology.tsv hb_glossary_v2v3.tsv data/fgsft3.jsonl
python oss_rag_poc.py query "國際佛光會"
python oss_rag_poc.py translate --show-context "般若波羅蜜多心經是大乘佛教最重要的經典之一。"
python oss_rag_poc.py translate --lm DeepSeek-V4-Flash "..."   # other deployment
python oss_rag_poc.py info
```

Where the vectors live is decided only by environment variables:

| Host | Settings |
|---|---|
| Embedded (no server, no Docker) | leave `QDRANT_URL` unset; data in `QDRANT_PATH` (default `qdrant_data/`) |
| Local server | `docker compose up`, then `QDRANT_URL=http://localhost:6333` |
| Azure Container Apps | `QDRANT_URL=https://<app>.<env>.<region>.azurecontainerapps.io:443`, `QDRANT_API_KEY=...` |

Note the explicit `:443` for ACA: the Qdrant client otherwise defaults to port 6333.

Keyword scoring is BM25-style: document vectors carry saturated, length-normalised
term frequencies, and Qdrant's IDF modifier supplies the idf. After changing that
weighting, `python oss_rag_poc.py resparse` rewrites the keyword vectors in place
(about 40 s for the full corpus on ACA) without re-embedding.

The collection records which embedder built it, and `query`/`translate` refuse
to run if the current `EMBEDDER`/`EMBED_*` settings differ (switching
embedders means re-running `create-index` + `ingest`).

### Hosting Qdrant on Azure Container Apps

```sh
az containerapp env create -n fgs-qdrant-env -g rg-fgs-rag -l eastus --logs-destination none
az containerapp create -n fgs-qdrant -g rg-fgs-rag --environment fgs-qdrant-env \
  --image docker.io/qdrant/qdrant:v1.20.4 --target-port 6333 --ingress external --transport http \
  --min-replicas 1 --max-replicas 1 --cpu 0.5 --memory 1Gi \
  --secrets qdrant-key="$QDRANT_API_KEY" --env-vars QDRANT__SERVICE__API_KEY=secretref:qdrant-key
```

Use the container's ephemeral disk, not an Azure Files volume: Qdrant's docs warn
against network filesystems (SMB/NFS) for its storage. The data therefore lives
only as long as the replica, which is why the app keeps exactly one replica.
After a restart, re-run `ingest` (about 3.5 min for the full corpus) or restore a
snapshot (`POST /collections/fgs_tm/snapshots/upload`, about 37 s for the 94 MB
snapshot uploaded from a laptop). The current snapshot is kept locally in the
gitignored `snapshots/` folder.

Any configuration change (resize, new image, new env var) creates a new revision
with an empty disk. Restore only after the old revision has been deactivated:
during the switchover requests can still land on the old replica, and a restore
sent then is lost when it goes away.

Measured on 2026-12-21 (eastus, 1 vCPU / 2 GiB, client in Taiwan; searches
stayed at 0.6–0.65 s after downsizing to 0.5 vCPU / 1 GiB, the current size):

| | Result |
|---|---|
| Full ingest (25,877 docs, embeddings included) | 3 min 26 s |
| Warm request round trip | ~0.6 s |
| Two hybrid searches per `translate` | 0.6–0.7 s |
| Cold start with min replicas = 0 (3 runs) | 24.3 s, 11.2 s, 20.8 s, and the instance comes back **empty** |
| Snapshot restore into a cold instance | 36.8 s |

Monthly cost with min replicas = 1 (consumption plan, eastus retail prices,
monthly free grant of 180,000 vCPU-s and 360,000 GiB-s subtracted):

| Size | Idle all month | Active all month |
|---|---|---|
| 1 vCPU / 2 GiB | ≈ $22 | ≈ $73 |
| 0.5 vCPU / 1 GiB | ≈ $10 | ≈ $34 |

A replica is billed at the idle rate while it serves no requests and uses less
than 0.01 vCPU. The idle Qdrant replica measured about 0.0007 vCPU, so a
low-traffic PoC is close to the idle column. The consumption-only environment has
no management fee, and requests are free up to 2 million a month.

### Comparing LMs: gpt-6-luna, DeepSeek-V4-Flash, Kimi-K2.6

gpt-6-luna is deployed on the Azure OpenAI resource. The two open-weight models
are Foundry Models sold by Azure, deployed (Global Standard, pay per token, no
idle cost) on a separate AIServices resource:

```sh
az cognitiveservices account create -n fgs-rag-foundry -g rg-fgs-rag -l eastus \
  --kind AIServices --sku S0 --custom-domain fgs-rag-foundry
az cognitiveservices account deployment create -n fgs-rag-foundry -g rg-fgs-rag \
  --deployment-name DeepSeek-V4-Flash --model-format DeepSeek --model-name DeepSeek-V4-Flash \
  --model-version 2026-04-23 --sku-name GlobalStandard --sku-capacity 50
az cognitiveservices account deployment create -n fgs-rag-foundry -g rg-fgs-rag \
  --deployment-name Kimi-K2.6 --model-format MoonshotAI --model-name Kimi-K2.6 \
  --model-version 2026-04-20 --sku-name GlobalStandard --sku-capacity 50
```

The embeddings stay on the Azure OpenAI resource, so point the LM and the
embedder at different resources:

```sh
LM_ENDPOINT=https://fgs-rag-foundry.cognitiveservices.azure.com LM_API_KEY=<foundry key> \
EMBED_ENDPOINT=$AZURE_OPENAI_ENDPOINT EMBED_API_KEY=$AZURE_OPENAI_KEY \
python oss_rag_poc.py translate --lm Kimi-K2.6 "..."
```

Measured on 2026-12-21 on three test sentences, two rounds each, same retrieved
context for every model (retrieval itself was 1.6–1.8 s: embedding ~1.0 s plus
search ~0.6 s):

| Model | Generation, median | Slowest run | Reasoning tokens | Cost per 1,000 sentences |
|---|---|---|---|---|
| gpt-6-luna (`reasoning_effort: none`) | 1.46 s | 1.59 s | 0 | ≈ $0.09 |
| DeepSeek-V4-Flash | 1.97 s | 10.9 s | 0 | ≈ $0.14 |
| Kimi-K2.6 (`reasoning_effort: none`) | 1.39 s | 6.2 s | 0 | ≈ $0.83 |
| Kimi-K2.6, default (thinking on) | 4.24 s | 10.8 s | 450–3,100 | ≈ $5.30 |

Costs use the eastus Global Standard prices per million tokens (input / output):
gpt-6-luna $0.10 / $0.50, DeepSeek-V4-Flash $0.19 / $0.51, Kimi-K2.6 $0.95 / $4.00,
and the measured prompts of about 690–790 tokens.

All three produced correct translations of the test sentences, with the glossary
terms from the retrieved context. Three sentences is a smoke test, not a quality
evaluation. DeepSeek-V4-Flash added "(Prajnaparamita Hridaya Sutra)", which is
not in the source. Kimi-K2.6 thinks by default on Foundry, so the script sends
it `reasoning_effort: none`; Foundry rejects Moonshot's own `thinking` and
`chat_template_kwargs` parameters. Kimi-K2.6 is also still Preview, with no SLA.

## Evaluation APIs (`rag_api.py`)

PoC 2 and PoC 3 are deployed as HTTP services for internal evaluation. One FastAPI
app serves both; `RAG_BACKEND` picks the retrieval (`azure-search` or `qdrant`).
Both embed once, run the glossary and memory searches, and send the same prompt,
so the two compare like for like. Endpoints: `POST /v1/translate`,
`POST /v1/retrieve`, `GET /v1/models`, `GET /healthz`, and OpenAPI docs at `/docs`.
Auth is `Authorization: Bearer <key>`.

| Service | URL | Models |
|---|---|---|
| PoC 2 (Azure AI Search) | `https://fgs-rag-poc2.blackforest-451d8837.eastus.azurecontainerapps.io` | `gpt-6-luna` |
| PoC 3 (Qdrant) | `https://fgs-rag-poc3.blackforest-451d8837.eastus.azurecontainerapps.io` | `gpt-6-luna`, `deepseek-v4-flash`, `kimi-k2.6` |

Build and deploy (no local Docker needed):

```sh
az acr build -r fgsragacr -t fgs-rag-api:v3 .
az containerapp update -n fgs-rag-poc3 -g rg-fgs-rag --image fgsragacr.azurecr.io/fgs-rag-api:v3
```

The apps were created with `az containerapp create ... --registry-identity system
--target-port 8000 --cpu 0.5 --memory 1Gi --min-replicas 1 --max-replicas 2`, with
keys passed as Container Apps secrets (see the env list in `rag_api.py`). Run it
locally with `uvicorn rag_api:app --port 8000`.

### Drop-in replacement for the fine-tuned gpt-4o (issue #23)

`POST /v1/chat/completions` speaks the OpenAI Chat Completions API, so a client of
the fine-tuned gpt-4o translator switches by changing only `base_url` and the key:

```python
client = OpenAI(base_url="https://fgs-rag-poc3.<...>.azurecontainerapps.io/v1", api_key=POC3_KEY)
client.chat.completions.create(model="ft:gpt-4o-2024-08-06:ipevo-corp::BGVItSDQ", temperature=0,
                               messages=[{"role": "system", "content": SYSTEM}, {"role": "user", "content": envelope}])
```

- **User message:** either the JSON envelope from `testftm_ui.py`
  (`context.previous_segments`, `context.specialized_terms`, `input`) or plain zh text.
- **Retrieval:** the server searches with `input` only. Retrieved glossary entries
  are merged into `specialized_terms`, and **the client's terms win on conflict**.
  Translation-memory pairs go in `context.reference_translations`.
- **Prompt:** the client's system prompt is kept, plus a short server note.
- **Model names:** unknown names, such as the `ft:` one, map to `gpt-6-luna`; set
  `MODEL_ALIASES` to map them elsewhere. The reply echoes the name the client sent.
- **JSON guard:** for envelope requests, a reply that isn't `{"output": ...}` is
  retried once in JSON mode, then wrapped, so `json.loads(reply)["output"]` always works.
- **Streaming:** `stream: true` returns SSE chunks. The JSON guard doesn't apply to it.
- **Debugging:** send `x-rag-debug: 1` for an `x-rag-timings` header and a
  `rag_context` field with the hits and the exact messages sent to the model.
- **Unsupported:** tools and function calling, `n > 1` and logprobs return an
  OpenAI-style 400.

The parsing and prompt building are in `chat_compat.py`.

## License

The code in this repository is released under the [MIT License](LICENSE.txt).

Note that the glossaries, transcripts (`*.docx`) and derived datasets bundled
here originate from third-party Fo Guang Shan / BLIA material. The MIT license
covers this repository's own code and does not grant rights to that underlying
source material — check with the rights holder before redistributing it.
