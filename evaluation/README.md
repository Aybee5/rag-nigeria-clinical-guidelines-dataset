# NSTG 2022 Clinical RAG Evaluation

Offline and hybrid evaluation harness for the Nigeria Standard Treatment Guidelines (NSTG 2022) retrieval pipeline in [backend/rag_processing.py](../backend/rag_processing.py).

## Files

- [test_queries.json](test_queries.json): 48 curated clinical evaluation cases covering:
  - Direct condition lookup
  - Abbreviations and aliases (`PUD`, `ANC`, `CML`, `COAD`/`COPD`, `TB`, `HIV`, `PID`, `CKD`, `SLE`, `DKA`, `lockjaw`, `river blindness`, etc.)
  - British/American spelling variants (`anemia`, `edema`, `pediatric`, `diarrhea`, `gonorrhea`)
  - Drug-focused queries (`artemether-lumefantrine`, `salbutamol`, `anti-venom`, `metformin`)
  - Compound qualifiers (`vitamin A` vs `vitamin K`, `malaria in the newborn`)
  - Multi-turn follow-up queries with conversation `history`
  - Duplicate suppression checks (`scorpion sting`, `poliomyelitis`, `neonatal jaundice`, `vitamin K deficiency bleeding`)
  - Out-of-scope calibration checks (verifying `low` or `none` relevance)
- [metrics.py](metrics.py): Computes `Recall@1/3/5`, `MRR`, `NDCG`, keyword coverage, duplicate suppression rate, out-of-scope calibration rate, and latency (`avg` / `p95`).
- [run_evaluation.py](run_evaluation.py): CLI runner supporting offline `bm25` mode and live `hybrid` mode.
- [generate_test_data.py](generate_test_data.py): Offline query generator sampling `backend/data/processed_json/*.json` (no API key required).

## Usage

Run offline BM25 evaluation (no `GOOGLE_API_KEY` required):

```bash
uv --directory backend run --frozen --no-dev python ../evaluation/run_evaluation.py --mode bm25
```

Run hybrid evaluation (requires `GOOGLE_API_KEY`; falls back cleanly to BM25 if embeddings are unavailable):

```bash
uv --directory backend run --frozen --no-dev python ../evaluation/run_evaluation.py --mode hybrid --output ../evaluation/results
```

Fail CI if `Recall@1` drops below a threshold:

```bash
uv --directory backend run --frozen --no-dev python ../evaluation/run_evaluation.py --mode bm25 --min-recall-at-1 0.90
```

Generate a sampled evaluation set directly from the processed dataset:

```bash
uv --directory backend run --frozen --no-dev python ../evaluation/generate_test_data.py --count 40 --output ../evaluation/generated_queries.json
```