# Clinical RAG Backend

Use the hybrid retrieval engine in [rag_processing.py](rag_processing.py) and the clinical agent in [clinical_rag_agent.py](clinical_rag_agent.py).

## What it includes

- **Hybrid retrieval (`rag_processing.py`)**:
  - Combines dense L2-normalized cosine similarity (`gemini-embedding-001`, cached in `vectors.npy` + `vectors_manifest.json`) with field-weighted BM25Okapi lexical search over `data/processed_json/*.json`.
  - Fuses rankings using Reciprocal Rank Fusion (RRF), normalizes British/American medical spellings, expands common clinical abbreviations/aliases, and preserves compound terms (e.g., `vitamin A`/`K`, `hepatitis B`/`C`).
  - Suppresses near-duplicate guidelines (e.g., duplicate NSTG entries), applies MMR diversification, assesses retrieval confidence (`high`/`medium`/`low`/`none`), caches query embeddings in a thread-safe LRU cache, and falls back gracefully to BM25-only when embeddings are unavailable.
  - Formats retrieved guidelines as clean Markdown without raw `.toon` syntax or empty fields, respecting a character budget (`MAX_CONTEXT_CHARS`).
  - Contextualizes short or anaphoric follow-up questions using recent user turns.
- **Clinical agent (`clinical_rag_agent.py`)**:
  - Passes `CLINICAL_RAG_INSTRUCTIONS` through Gemini's `system_instruction` config.
  - Sends structured multi-turn `contents` with `<retrieved_guidelines>` delimiters and explicit low-confidence notices when retrieval relevance is weak.
  - Reuses a shared Google GenAI client across requests.

## Verification

Run the offline RAG test suite from `backend/`:

```bash
python -m unittest discover -s tests -v
```
