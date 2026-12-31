from collections import Counter, OrderedDict, deque
from datetime import date
import hashlib
import json
import logging
import math
import os
from pathlib import Path
import random
import re
import threading
import time
from typing import Any

import numpy as np
from dotenv import load_dotenv
from google import genai
from google.genai import types


load_dotenv()
logger = logging.getLogger(__name__)

# Lazy-initialized GenAI client so importing this module works without GOOGLE_API_KEY
# (e.g., offline tests or BM25-only fallback mode).
client: genai.Client | None = None
_client_lock = threading.Lock()

vector_database: np.ndarray | None = None
clinical_records: list[dict[str, Any]] | None = None
bm25_index: "BM25Index | None" = None
_state_lock = threading.RLock()

BASE_DIR = Path(__file__).resolve().parent
ENCODED_DIR = BASE_DIR / "data" / "encoded"
PROCESSED_JSON_DIR = BASE_DIR / "data" / "processed_json"
VECTORS_FILE = BASE_DIR / "vectors.npy"
MANIFEST_FILE = BASE_DIR / "vectors_manifest.json"
EMBEDDING_MODEL = os.getenv("EMBEDDING_MODEL", "gemini-embedding-001")
EMBED_RETRIES = int(os.getenv("EMBED_RETRIES", "3"))
DOCUMENT_TASK_TYPE = "RETRIEVAL_DOCUMENT"
QUERY_TASK_TYPE = "RETRIEVAL_QUERY"

# Use headroom by default to avoid hitting hard limits.
EMBED_RPM_LIMIT = int(os.getenv("EMBED_RPM_LIMIT", "90"))
EMBED_TPM_LIMIT = int(os.getenv("EMBED_TPM_LIMIT", "24000"))
EMBED_RPD_LIMIT = int(os.getenv("EMBED_RPD_LIMIT", "1000"))
TOKEN_ESTIMATE_CHARS_PER_TOKEN = float(
    os.getenv("TOKEN_ESTIMATE_CHARS_PER_TOKEN", "4.0")
)

# Retrieval & caching defaults
HYBRID_RRF_K = int(os.getenv("HYBRID_RRF_K", "60"))
HYBRID_DENSE_WEIGHT = float(os.getenv("HYBRID_DENSE_WEIGHT", "1.0"))
HYBRID_BM25_WEIGHT = float(os.getenv("HYBRID_BM25_WEIGHT", "1.0"))
MMR_LAMBDA = float(os.getenv("MMR_LAMBDA", "0.82"))
DEDUP_JACCARD_THRESHOLD = float(os.getenv("DEDUP_JACCARD_THRESHOLD", "0.72"))
MAX_CONTEXT_CHARS = int(os.getenv("MAX_CONTEXT_CHARS", "28000"))
QUERY_CACHE_SIZE = int(os.getenv("QUERY_CACHE_SIZE", "256"))
QUERY_CACHE_TTL_SECONDS = float(os.getenv("QUERY_CACHE_TTL_SECONDS", "3600"))
DENSE_HIGH_THRESHOLD = float(os.getenv("DENSE_HIGH_THRESHOLD", "0.70"))
DENSE_MEDIUM_THRESHOLD = float(os.getenv("DENSE_MEDIUM_THRESHOLD", "0.58"))

# Conservative stopword list (keeps clinical qualifiers like severe, acute, child, pregnant)
_STOPWORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "been",
        "being",
        "by",
        "can",
        "could",
        "do",
        "does",
        "did",
        "for",
        "from",
        "get",
        "had",
        "has",
        "have",
        "how",
        "i",
        "if",
        "in",
        "into",
        "is",
        "it",
        "its",
        "may",
        "me",
        "might",
        "my",
        "of",
        "on",
        "or",
        "our",
        "should",
        "so",
        "some",
        "tell",
        "than",
        "that",
        "the",
        "their",
        "them",
        "then",
        "there",
        "these",
        "they",
        "this",
        "those",
        "to",
        "us",
        "was",
        "we",
        "were",
        "what",
        "when",
        "where",
        "which",
        "who",
        "will",
        "with",
        "would",
        "you",
        "your",
        "about",
        "please",
        "give",
        "list",
        "explain",
        "describe",
    }
)

# British <-> American medical spelling normalization tailored to NSTG 2022
_SPELLING_CANONICAL = {
    "anemia": "anaemia",
    "anemias": "anaemia",
    "anaemias": "anaemia",
    "anemic": "anaemic",
    "edema": "oedema",
    "hemorrhage": "haemorrhage",
    "hemorrhagic": "haemorrhagic",
    "hemolysis": "haemolysis",
    "hemolytic": "haemolytic",
    "hemoglobin": "haemoglobin",
    "hematuria": "haematuria",
    "hemoptysis": "haemoptysis",
    "diarrhea": "diarrhoea",
    "leukemia": "leukaemia",
    "leukocytosis": "leucocytosis",
    "pediatric": "paediatric",
    "pediatrics": "paediatric",
    "esophageal": "oesophageal",
    "esophagus": "oesophagus",
    "tumor": "tumour",
    "tumors": "tumour",
    "color": "colour",
    "discoloration": "discolouration",
    "fecal": "faecal",
    "feces": "faeces",
    "gynecologic": "gynaecological",
    "gynecological": "gynaecological",
    "gynecology": "gynaecology",
    "amebiasis": "amoebiasis",
    "gonorrhea": "gonorrhoea",
    "dyspnea": "dyspnoea",
    "apnea": "apnoea",
    "hypoglycemia": "hypoglycaemia",
    "hyperglycemia": "hyperglycaemia",
    "septicemia": "septicaemia",
    "ischemia": "ischaemia",
    "ischemic": "ischaemic",
    "anesthesia": "anaesthesia",
    "orthopedic": "orthopaedic",
    "etiologic": "aetiological",
    "etiology": "aetiology",
    "fetus": "foetus",
    "fetal": "foetal",
    "sulfur": "sulphur",
    "paracetamol": "paracetamol",
    "acetaminophen": "paracetamol",
    "epinephrine": "adrenaline",
    "albuterol": "salbutamol",
    "pyrexia": "fever",
    "febrile": "fever",
}

# Common clinical acronyms/synonyms mapped to NSTG 2022 terms
_CLINICAL_SYNONYMS: dict[str, tuple[str, ...]] = {
    "tb": ("tuberculosis", "pulmonary"),
    "hiv": ("human", "immunodeficiency", "virus"),
    "aids": ("hiv", "immunodeficiency"),
    "anc": ("antenatal", "care", "pregnancy"),
    "pud": ("peptic", "ulcer", "disease"),
    "uti": ("urinary", "tract", "infection"),
    "pid": ("pelvic", "inflammatory", "disease"),
    "scd": ("sickle", "cell", "disease"),
    "ckd": ("chronic", "kidney", "disease"),
    "cml": ("chronic", "myeloid", "leukaemia"),
    "cll": ("chronic", "lymphocytic", "leukaemia"),
    "coad": ("chronic", "obstructive", "airways", "disease"),
    "copd": ("chronic", "obstructive", "airways", "disease", "coad"),
    "hcc": ("hepatocellular", "carcinoma"),
    "acs": ("acute", "coronary", "syndrome"),
    "mi": ("myocardial", "infarction", "acute", "coronary"),
    "cva": ("stroke", "cerebrovascular"),
    "htn": ("hypertension", "blood", "pressure"),
    "dm": ("diabetes", "mellitus"),
    "dka": ("diabetic", "ketoacidosis", "hyperglycaemia"),
    "sti": ("sexually", "transmitted", "infection"),
    "std": ("sexually", "transmitted", "infection"),
    "act": ("artemisinin", "artemether", "lumefantrine"),
    "al": ("artemether", "lumefantrine"),
    "rdt": ("rapid", "diagnostic", "test", "malaria"),
    "ors": ("oral", "rehydration", "salt"),
    "itn": ("insecticide", "bed", "net"),
    "sle": ("systemic", "lupus", "erythematosus"),
    "ra": ("rheumatoid", "arthritis"),
    "oa": ("osteoarthritis",),
    "bph": ("benign", "prostatic", "hyperplasia"),
    "tmj": ("temporomandibular", "joint"),
    "anug": ("acute", "necrotizing", "ulcerative", "gingivitis"),
    "gerd": ("gastroesophageal", "reflux"),
    "gord": ("gastroesophageal", "reflux"),
    "dic": ("disseminated", "intravascular", "coagulation", "bleeding"),
    "dvt": ("deep", "vein", "thrombosis"),
    "pe": ("pulmonary", "embolism"),
    "bpd": ("blood", "pressure"),
    "bp": ("blood", "pressure", "hypertension"),
    "covid": ("coronavirus", "covid"),
    "rhd": ("rheumatic", "heart", "disease"),
    "cap": ("pneumonia",),
    "uri": ("upper", "respiratory", "rhinitis"),
    "urti": ("upper", "respiratory", "rhinitis", "pharyngitis"),
    "lrti": ("pneumonia", "bronchitis"),
    "aom": ("acute", "otitis", "media"),
    "ncb": ("chronic", "bronchitis"),
    "ras": ("aphthous", "stomatitis"),
    "lgv": ("lymphogranuloma", "venereum"),
    "bv": ("bacterial", "vaginosis"),
    "vvc": ("vulvo", "vaginal", "candidiasis"),
    "hordeolum": ("stye",),
    "varicella": ("chickenpox",),
    "rubeola": ("measles",),
    "pertussis": ("whooping", "cough"),
    "lockjaw": ("tetanus",),
    "apoplexy": ("stroke",),
}

_FOLLOW_UP_PRONOUNS = frozenset(
    {
        "it",
        "its",
        "this",
        "that",
        "them",
        "those",
        "these",
        "he",
        "she",
        "patient",
    }
)
_CONVERSATIONAL_FOLLOW_UP_PREFIXES = (
    "what about",
    "how about",
    "and for",
    "and in",
    "and what",
    "also ",
    "what else",
    "any alternative",
    "alternatives",
    "side effect",
    "adverse reaction",
    "contraindication",
    "follow up",
    "follow-up",
    "in pregnancy",
    "in pregnant",
    "for pregnant",
    "in children",
    "for children",
    "in newborn",
    "in adult",
    "if severe",
    "when to refer",
)


def get_genai_client() -> genai.Client:
    """Return a shared Google GenAI client, initializing lazily on first use."""
    global client
    if client is not None:
        return client
    with _client_lock:
        if client is None:
            api_key = os.getenv("GOOGLE_API_KEY")
            if not api_key:
                raise ValueError("GOOGLE_API_KEY environment variable is not set")
            client = genai.Client(api_key=api_key)
    return client


def _is_non_retryable_error(error: Exception) -> bool:
    if isinstance(error, ValueError):
        return True
    message = str(error).lower()
    non_retryable_markers = (
        "api key",
        "api_key",
        "unauthenticated",
        "permission denied",
        "permission_denied",
        "invalid_argument",
        "not set",
        "401",
        "403",
    )
    return any(marker in message for marker in non_retryable_markers)


def _atomic_write_bytes(target_path: Path, data: bytes) -> None:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target_path.with_suffix(target_path.suffix + f".tmp.{os.getpid()}")
    with open(tmp_path, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_path, target_path)


def _atomic_save_npy(target_path: Path, array: np.ndarray) -> None:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target_path.with_suffix(target_path.suffix + f".tmp.{os.getpid()}")
    with open(tmp_path, "wb") as f:
        np.save(f, array)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_path, target_path)


def normalize_vector(vec: np.ndarray) -> np.ndarray:
    vec = np.asarray(vec, dtype=np.float32)
    norm = float(np.linalg.norm(vec))
    if norm > 0.0 and math.isfinite(norm):
        return vec / norm
    return vec


def normalize_matrix(matrix: np.ndarray) -> np.ndarray:
    matrix = np.asarray(matrix, dtype=np.float32)
    if matrix.ndim != 2:
        raise ValueError(f"Expected 2-D vector matrix, got shape {matrix.shape}")
    norms = np.linalg.norm(matrix, axis=1, keepdims=True)
    safe_norms = np.where((norms > 0.0) & np.isfinite(norms), norms, 1.0)
    return matrix / safe_norms


class QueryEmbeddingCache:
    """Thread-safe bounded LRU cache with TTL for query embeddings."""

    def __init__(self, max_size: int = QUERY_CACHE_SIZE, ttl_seconds: float = QUERY_CACHE_TTL_SECONDS):
        self.max_size = max(0, max_size)
        self.ttl_seconds = max(0.0, ttl_seconds)
        self._lock = threading.Lock()
        self._cache: OrderedDict[tuple[str, str, str], tuple[float, np.ndarray]] = OrderedDict()

    def _make_key(self, model: str, task_type: str, text: str) -> tuple[str, str, str]:
        normalized = " ".join(text.lower().split())
        return (model, task_type, normalized)

    def get(self, model: str, task_type: str, text: str) -> np.ndarray | None:
        if self.max_size == 0:
            return None
        key = self._make_key(model, task_type, text)
        now = time.monotonic()
        with self._lock:
            entry = self._cache.get(key)
            if entry is None:
                return None
            ts, vec = entry
            if self.ttl_seconds > 0 and (now - ts) > self.ttl_seconds:
                del self._cache[key]
                return None
            self._cache.move_to_end(key)
            return vec.copy()

    def set(self, model: str, task_type: str, text: str, vec: np.ndarray) -> None:
        if self.max_size == 0:
            return
        key = self._make_key(model, task_type, text)
        now = time.monotonic()
        with self._lock:
            self._cache[key] = (now, vec.copy())
            self._cache.move_to_end(key)
            while len(self._cache) > self.max_size:
                self._cache.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._cache.clear()


query_embedding_cache = QueryEmbeddingCache()


class EmbeddingRateLimiter:
    """Thread-safe in-process limiter for requests/minute and estimated tokens/minute.

    Notes:
    - TPM uses a text-length estimate: tokens ~= ceil(len(text) / TOKEN_ESTIMATE_CHARS_PER_TOKEN)
    - Uses time.monotonic() to stay immune to wall-clock adjustments.
    - RPD is process-local (resets when the process restarts or day changes).
    """

    def __init__(self, rpm_limit: int, tpm_limit: int, rpd_limit: int):
        if rpm_limit <= 0 or tpm_limit <= 0 or rpd_limit <= 0:
            raise ValueError("RPM, TPM and RPD limits must be positive")
        self.rpm_limit = rpm_limit
        self.tpm_limit = tpm_limit
        self.rpd_limit = rpd_limit
        self.request_events: deque[float] = deque()
        self.token_events: deque[tuple[float, int]] = deque()
        self.daily_count = 0
        self.current_day = date.today()
        self._lock = threading.Lock()

    def _reset_if_new_day(self) -> None:
        today = date.today()
        if today != self.current_day:
            self.current_day = today
            self.daily_count = 0

    def _prune_windows(self, now: float) -> None:
        one_minute_ago = now - 60.0
        while self.request_events and self.request_events[0] <= one_minute_ago:
            self.request_events.popleft()
        while self.token_events and self.token_events[0][0] <= one_minute_ago:
            self.token_events.popleft()

    def _estimate_tokens(self, text: str) -> int:
        estimated = math.ceil(len(text) / TOKEN_ESTIMATE_CHARS_PER_TOKEN)
        return max(1, estimated)

    def acquire(self, text: str) -> None:
        estimated_tokens = self._estimate_tokens(text)
        if estimated_tokens > self.tpm_limit:
            raise RuntimeError(
                f"Single chunk estimated at {estimated_tokens} tokens exceeds TPM limit {self.tpm_limit}. "
                "Split the chunk before embedding."
            )

        while True:
            sleep_seconds = 0.0
            with self._lock:
                self._reset_if_new_day()
                now = time.monotonic()
                self._prune_windows(now)

                if self.daily_count >= self.rpd_limit:
                    raise RuntimeError(
                        f"RPD limit reached for current process day: {self.daily_count}/{self.rpd_limit}. "
                        "Try again tomorrow or raise EMBED_RPD_LIMIT."
                    )

                current_rpm = len(self.request_events)
                current_tpm = sum(tokens for _, tokens in self.token_events)
                rpm_ok = current_rpm + 1 <= self.rpm_limit
                tpm_ok = current_tpm + estimated_tokens <= self.tpm_limit

                if rpm_ok and tpm_ok:
                    self.request_events.append(now)
                    self.token_events.append((now, estimated_tokens))
                    self.daily_count += 1
                    return

                waits = []
                if not rpm_ok and self.request_events:
                    waits.append(60.0 - (now - self.request_events[0]))

                if not tpm_ok:
                    projected = current_tpm + estimated_tokens
                    excess = projected - self.tpm_limit
                    released = 0
                    for ts, tokens in self.token_events:
                        released += tokens
                        if released >= excess:
                            waits.append(60.0 - (now - ts))
                            break

                sleep_seconds = max(0.05, max(waits) if waits else 0.5)
                logger.info(
                    "Rate limit pacing: sleeping %.2fs (RPM %d/%d, TPM %d/%d)",
                    sleep_seconds,
                    current_rpm,
                    self.rpm_limit,
                    current_tpm,
                    self.tpm_limit,
                )

            time.sleep(sleep_seconds)


rate_limiter = EmbeddingRateLimiter(
    rpm_limit=EMBED_RPM_LIMIT,
    tpm_limit=EMBED_TPM_LIMIT,
    rpd_limit=EMBED_RPD_LIMIT,
)


# ---------------------------------------------------------------------------
# Text normalization, tokenization, alias extraction & structured formatting
# ---------------------------------------------------------------------------
_TOKEN_RE = re.compile(r"[a-z0-9]+")
_PAREN_RE = re.compile(r"\(([^)]{2,80})\)")
_COMPOUND_RE = re.compile(
    r"\b(vitamin|hepatitis|type|stage|grade|group)\s+([a-ek1-4]|ii|iii|iv)\b"
)


def _normalize_token(token: str) -> str:
    token = token.lower()
    if token in _SPELLING_CANONICAL:
        return _SPELLING_CANONICAL[token]
    if len(token) > 4 and token.endswith("ies") and not token.endswith("series"):
        singular = token[:-3] + "y"
        return _SPELLING_CANONICAL.get(singular, singular)
    if len(token) > 4 and token.endswith("s") and not token.endswith(("ss", "us", "is", "as")):
        singular = token[:-1]
        return _SPELLING_CANONICAL.get(singular, singular)
    return token


def tokenize_clinical_text(
    text: str,
    *,
    expand_synonyms: bool = False,
    remove_stopwords: bool = True,
) -> list[str]:
    if not text:
        return []
    lower = text.lower()
    raw_tokens = _TOKEN_RE.findall(lower)
    out: list[str] = []
    seen_expanded: set[str] = set()
    for raw in raw_tokens:
        if len(raw) == 1 and not raw.isdigit():
            continue
        if remove_stopwords and raw in _STOPWORDS:
            continue
        norm = _normalize_token(raw)
        if remove_stopwords and norm in _STOPWORDS:
            continue
        out.append(norm)
        if expand_synonyms:
            for lookup in (raw, norm):
                if lookup in _CLINICAL_SYNONYMS and lookup not in seen_expanded:
                    seen_expanded.add(lookup)
                    for syn in _CLINICAL_SYNONYMS[lookup]:
                        syn_norm = _normalize_token(syn)
                        if syn_norm != norm:
                            out.append(syn_norm)
    for prefix, suffix in _COMPOUND_RE.findall(lower):
        out.append(f"{prefix}_{suffix}")
    return out


def _dedup_preserve_order(items: list[str]) -> list[str]:
    seen: set[str] = set()
    cleaned: list[str] = []
    for item in items:
        if not isinstance(item, str):
            continue
        text = " ".join(item.split()).strip()
        if not text:
            continue
        key = text.lower()
        if key not in seen:
            seen.add(key)
            cleaned.append(text)
    return cleaned


def _extract_aliases(condition_name: str, filename_stem: str) -> list[str]:
    aliases: list[str] = []
    cleaned_stem = re.sub(r"_\d+$", "", filename_stem).strip()
    for source in (condition_name, cleaned_stem):
        if not source:
            continue
        src_stripped = source.strip()
        for match in _PAREN_RE.finditer(src_stripped):
            inner = match.group(1)
            is_trailing = match.end() == len(src_stripped)
            for part in re.split(r"[,;/]", inner):
                alias = part.strip()
                if len(alias) < 2 or alias.lower() in {"other", "see"}:
                    continue
                is_acronym = alias.isupper() and len(alias) <= 6
                if is_trailing or is_acronym:
                    aliases.append(alias)
                else:
                    # Replace "(Pressure)" with "Pressure" in context -> "Decubitus Pressure Ulcers"
                    # and also build "<alias> <trailing>" -> "Pressure Ulcers"
                    suffix = src_stripped[match.end():].strip()
                    if suffix:
                        aliases.append(f"{alias} {suffix}")
        base = re.sub(r"\([^)]*\)", "", src_stripped)
        base = " ".join(base.split()).strip()
        if base and base.lower() != condition_name.lower():
            aliases.append(base)
    return _dedup_preserve_order(aliases)


def _canonical_title_key(name: str) -> str:
    return " ".join(tokenize_clinical_text(name, expand_synonyms=False, remove_stopwords=True))


def format_structured_guideline(data: dict[str, Any]) -> str:
    """Render a structured NSTG JSON guideline into clean, compact Markdown."""
    parts: list[str] = []
    condition = (data.get("condition_name") or "").strip()
    if condition:
        parts.append(f"### {condition}")

    intro = (data.get("introduction") or "").strip()
    if intro:
        parts.append(f"**Introduction:** {intro}")

    cf_list = data.get("clinical_features") or []
    cf_lines: list[str] = []
    for group in cf_list:
        if not isinstance(group, dict):
            continue
        ftype = (group.get("type") or "General").strip()
        features = _dedup_preserve_order(group.get("features") or [])
        if features:
            cf_lines.append(f"- **{ftype}:** " + "; ".join(features))
    if cf_lines:
        parts.append("**Clinical Features:**\n" + "\n".join(cf_lines))

    investigations = _dedup_preserve_order(data.get("investigations") or [])
    if investigations:
        parts.append("**Investigations:**\n" + "\n".join(f"- {x}" for x in investigations))

    other_inv = _dedup_preserve_order(data.get("other_investigations") or [])
    if other_inv:
        parts.append("**Other Investigations:**\n" + "\n".join(f"- {x}" for x in other_inv))

    treatment = data.get("treatment") or {}
    if isinstance(treatment, dict):
        t_sections = [
            ("Goals", _dedup_preserve_order(treatment.get("goals") or [])),
            ("Non-Drug Treatment", _dedup_preserve_order(treatment.get("non_drug") or [])),
            ("Drug Treatment", _dedup_preserve_order(treatment.get("drug") or [])),
            (
                "Adverse Reactions & Cautions",
                _dedup_preserve_order(treatment.get("adverse_reactions_and_cautions") or []),
            ),
            (
                "Supportive Measures",
                _dedup_preserve_order(treatment.get("supportive_measures") or []),
            ),
        ]
        t_lines: list[str] = []
        for label, items in t_sections:
            if items:
                t_lines.append(f"- **{label}:**")
                t_lines.extend(f"  - {item}" for item in items)
        if t_lines:
            parts.append("**Treatment:**\n" + "\n".join(t_lines))

    definitive = _dedup_preserve_order(data.get("definitive_treatment") or [])
    if definitive:
        parts.append("**Definitive Treatment:**\n" + "\n".join(f"- {x}" for x in definitive))

    diffs = _dedup_preserve_order(data.get("differential_diagnoses") or [])
    if diffs:
        parts.append("**Differential Diagnoses:** " + "; ".join(diffs))

    complications = _dedup_preserve_order(data.get("complications") or [])
    if complications:
        parts.append("**Complications:** " + "; ".join(complications))

    prevention = _dedup_preserve_order(data.get("prevention") or [])
    if prevention:
        parts.append("**Prevention:**\n" + "\n".join(f"- {x}" for x in prevention))

    prognosis = _dedup_preserve_order(data.get("prognosis") or [])
    if prognosis:
        parts.append("**Prognosis:**\n" + "\n".join(f"- {x}" for x in prognosis))

    return "\n\n".join(parts)


def _build_weighted_fields(
    condition_name: str, aliases: list[str], structured: dict[str, Any] | None, raw_content: str
) -> dict[str, str]:
    if not structured:
        return {
            "title": " ".join([condition_name, *aliases]),
            "treatment": "",
            "clinical": "",
            "body": raw_content,
        }

    treatment = structured.get("treatment") or {}
    treatment_parts = [
        *(treatment.get("drug") or []),
        *(treatment.get("non_drug") or []),
        *(structured.get("definitive_treatment") or []),
    ]

    clinical_parts: list[str] = []
    for group in structured.get("clinical_features") or []:
        if isinstance(group, dict):
            if group.get("type"):
                clinical_parts.append(group["type"])
            clinical_parts.extend(group.get("features") or [])
    clinical_parts.extend(structured.get("differential_diagnoses") or [])

    body_parts = [
        structured.get("introduction") or "",
        *(structured.get("investigations") or []),
        *(structured.get("other_investigations") or []),
        *(treatment.get("goals") or []),
        *(treatment.get("adverse_reactions_and_cautions") or []),
        *(treatment.get("supportive_measures") or []),
        *(structured.get("complications") or []),
        *(structured.get("prevention") or []),
        *(structured.get("prognosis") or []),
    ]

    return {
        "title": " ".join([condition_name, *aliases]),
        "treatment": " ".join(x for x in treatment_parts if isinstance(x, str)),
        "clinical": " ".join(x for x in clinical_parts if isinstance(x, str)),
        "body": " ".join(x for x in body_parts if isinstance(x, str)),
    }


def _enrich_record(
    filename: str, content: str, json_dir: Path | None = None
) -> dict[str, Any]:
    stem = Path(filename).stem
    structured: dict[str, Any] | None = None
    if json_dir is not None:
        json_path = json_dir / f"{stem}.json"
        if json_path.exists():
            try:
                parsed = json.loads(json_path.read_text(encoding="utf-8"))
                if isinstance(parsed, dict):
                    structured = parsed
            except Exception as exc:
                logger.warning("Failed to parse structured JSON %s: %s", json_path, exc)

    if structured:
        condition_name = (structured.get("condition_name") or stem).strip()
        source = (structured.get("source") or "NSTG 2022").strip()
        condition_slug = (structured.get("condition_slug") or stem.lower()).strip()
        formatted_context = format_structured_guideline(structured)
    else:
        condition_name = re.sub(r"_\d+$", "", stem).strip().title()
        source = "NSTG 2022"
        condition_slug = stem.lower()
        formatted_context = content

    aliases = _extract_aliases(condition_name, stem)
    fields = _build_weighted_fields(condition_name, aliases, structured, content)
    dedup_tokens = frozenset(
        tokenize_clinical_text(
            " ".join([fields["treatment"], fields["clinical"], fields["body"]]),
            expand_synonyms=False,
            remove_stopwords=True,
        )
    )
    alias_phrases = _dedup_preserve_order(
        [
            _canonical_title_key(condition_name),
            *(_canonical_title_key(a) for a in aliases),
            _canonical_title_key(re.sub(r"\([^)]*\)", "", condition_name)),
        ]
    )

    return {
        "filename": filename,
        "content": content,
        "sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
        "condition_name": condition_name,
        "condition_slug": condition_slug,
        "source": source,
        "aliases": aliases,
        "alias_phrases": [p for p in alias_phrases if p],
        "formatted_context": formatted_context,
        "search_fields": fields,
        "dedup_tokens": dedup_tokens,
        "is_suffixed_duplicate": bool(re.search(r"_\d+$", stem)),
    }


def load_data_from_encoded(
    input_dir: Path | str = ENCODED_DIR,
    json_dir: Path | str | None = PROCESSED_JSON_DIR,
) -> list[dict[str, Any]]:
    """Load .toon chunks (preserving exact SHA-256 cache compatibility) and enrich with structured JSON."""
    input_path = Path(input_dir)
    if not input_path.exists():
        raise FileNotFoundError(f"Input directory not found: {input_path}")

    json_path = Path(json_dir) if json_dir is not None else None
    if json_path is not None and not json_path.exists():
        json_path = None

    data: list[dict[str, Any]] = []
    for file_path in sorted(input_path.glob("*.toon"), key=lambda p: p.name):
        content = file_path.read_text(encoding="utf-8")
        data.append(_enrich_record(file_path.name, content, json_dir=json_path))

    if not data:
        raise ValueError(f"No .toon files found in {input_path}")

    return data


# ---------------------------------------------------------------------------
# Field-weighted BM25Okapi lexical index
# ---------------------------------------------------------------------------
class BM25Index:
    """Fast, pure-Python field-weighted BM25Okapi index with clinical alias boosting."""

    FIELD_WEIGHTS = {
        "title": 4.0,
        "treatment": 1.8,
        "clinical": 1.3,
        "body": 1.0,
    }

    def __init__(
        self,
        records: list[dict[str, Any]],
        k1: float = 1.5,
        b: float = 0.75,
    ):
        self.k1 = k1
        self.b = b
        self.n_docs = len(records)
        self.doc_freqs: Counter[str] = Counter()
        self.doc_term_freqs: list[dict[str, float]] = []
        self.doc_lengths: list[float] = []
        self.alias_phrases: list[list[str]] = []
        self.condition_keys: list[str] = []
        self.condition_key_tokens: list[frozenset[str]] = []

        total_length = 0.0
        for rec in records:
            tf: dict[str, float] = {}
            doc_len = 0.0
            fields = rec.get("search_fields") or {"body": rec.get("content", "")}
            for field_name, weight in self.FIELD_WEIGHTS.items():
                text = fields.get(field_name, "")
                if not text:
                    continue
                tokens = tokenize_clinical_text(
                    text, expand_synonyms=False, remove_stopwords=True
                )
                for tok in tokens:
                    tf[tok] = tf.get(tok, 0.0) + weight
                doc_len += len(tokens) * weight

            for tok in tf:
                self.doc_freqs[tok] += 1

            self.doc_term_freqs.append(tf)
            self.doc_lengths.append(doc_len)
            total_length += doc_len
            self.alias_phrases.append(rec.get("alias_phrases") or [])
            cond_key = _canonical_title_key(rec.get("condition_name", ""))
            self.condition_keys.append(cond_key)
            self.condition_key_tokens.append(frozenset(cond_key.split()) if cond_key else frozenset())

        self.avgdl = (total_length / self.n_docs) if self.n_docs > 0 else 1.0
        self.idf: dict[str, float] = {
            tok: math.log(1.0 + (self.n_docs - df + 0.5) / (df + 0.5))
            for tok, df in self.doc_freqs.items()
        }

    def score_all(self, query: str) -> tuple[np.ndarray, list[float]]:
        """Return (bm25_scores, term_coverage_ratios) across all documents."""
        if self.n_docs == 0:
            return np.zeros(0, dtype=np.float32), []

        base_tokens = tokenize_clinical_text(
            query, expand_synonyms=False, remove_stopwords=True
        )
        expanded_tokens = tokenize_clinical_text(
            query, expand_synonyms=True, remove_stopwords=True
        )
        # Preserve unique terms while weighting original query terms higher than expansions
        term_weights: dict[str, float] = {}
        for tok in base_tokens:
            term_weights[tok] = term_weights.get(tok, 0.0) + 1.0
        for tok in expanded_tokens:
            if tok not in term_weights:
                term_weights[tok] = 0.65

        canonical_query = f" {' '.join(base_tokens)} " if base_tokens else ""
        base_unique = set(base_tokens)
        n_base = max(1, len(base_unique))

        scores = np.zeros(self.n_docs, dtype=np.float32)
        coverages: list[float] = [0.0] * self.n_docs

        for i in range(self.n_docs):
            tf = self.doc_term_freqs[i]
            dl = self.doc_lengths[i]
            denom_base = self.k1 * (1.0 - self.b + self.b * (dl / self.avgdl)) if self.avgdl > 0 else self.k1
            score = 0.0

            for term, q_weight in term_weights.items():
                freq = tf.get(term, 0.0)
                if freq <= 0.0:
                    continue
                idf = self.idf.get(term, 0.0)
                score += q_weight * idf * ((freq * (self.k1 + 1.0)) / (freq + denom_base))

            # Track fraction of original query terms covered (including synonym hit)
            if base_unique:
                hits = 0
                for tok in base_unique:
                    if tok in tf:
                        hits += 1
                    elif tok in _CLINICAL_SYNONYMS:
                        syns = [_normalize_token(s) for s in _CLINICAL_SYNONYMS[tok]]
                        if any(s in tf for s in syns):
                            hits += 1
                coverages[i] = hits / n_base

            # Strong phrase boost when query directly names a condition, alias, or synonym-expanded title
            if canonical_query:
                best_phrase_boost = 0.0
                for phrase in self.alias_phrases[i]:
                    if not phrase:
                        continue
                    padded = f" {phrase} "
                    if padded in canonical_query:
                        # Prefer longer exact phrase matches (e.g., "malaria in the newborn" over "malaria")
                        word_count = len(phrase.split())
                        boost = 6.0 + min(4.0, word_count * 1.2)
                        if boost > best_phrase_boost:
                            best_phrase_boost = boost

                # Also boost when a query acronym/synonym covers all tokens of a multi-word condition title
                if best_phrase_boost == 0.0 and self.condition_key_tokens[i]:
                    cond_toks = self.condition_key_tokens[i]
                    if len(cond_toks) >= 2 and cond_toks.issubset(term_weights.keys()):
                        best_phrase_boost = 5.0 + min(3.0, len(cond_toks) * 0.8)

                score += best_phrase_boost

            scores[i] = score

        return scores, coverages

    def known_condition_match(self, query: str) -> bool:
        """Return True if the query appears to explicitly mention a known guideline condition/alias."""
        base_tokens = tokenize_clinical_text(
            query, expand_synonyms=False, remove_stopwords=True
        )
        if not base_tokens:
            return False
        canonical_query = f" {' '.join(base_tokens)} "
        for phrases in self.alias_phrases:
            for phrase in phrases:
                if len(phrase) >= 3 and f" {phrase} " in canonical_query:
                    return True
        return False


# ---------------------------------------------------------------------------
# Vector cache management
# ---------------------------------------------------------------------------
def build_manifest(data: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "model": EMBEDDING_MODEL,
        "document_task_type": DOCUMENT_TASK_TYPE,
        "items": [
            {"filename": item["filename"], "sha256": item["sha256"]} for item in data
        ],
    }


def load_manifest() -> dict[str, Any] | None:
    if not MANIFEST_FILE.exists():
        return None
    with open(MANIFEST_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


def save_manifest(manifest: dict[str, Any]) -> None:
    payload = json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8")
    _atomic_write_bytes(MANIFEST_FILE, payload)


def build_or_load_vector_db(
    data: list[dict[str, Any]], *, allow_rebuild: bool = True
) -> np.ndarray | None:
    """Load L2-normalized vectors from disk if present and valid, otherwise optionally rebuild."""
    expected_manifest = build_manifest(data)

    if VECTORS_FILE.exists() and MANIFEST_FILE.exists():
        try:
            vectors = np.load(VECTORS_FILE)
            cached_manifest = load_manifest()
            if vectors.shape[0] == len(data) and cached_manifest == expected_manifest:
                normalized = normalize_matrix(vectors)
                logger.info("Loaded %d vectors from %s", normalized.shape[0], VECTORS_FILE)
                return normalized
            logger.warning("Vector cache mismatch detected (size or manifest differs).")
        except Exception as e:
            logger.warning("Failed to load vectors from disk: %s", e)
    elif VECTORS_FILE.exists() != MANIFEST_FILE.exists():
        logger.warning("Incomplete vector cache detected (missing vector or manifest file).")

    if not allow_rebuild:
        logger.warning("Vector cache unavailable and rebuild disabled; running BM25-only mode.")
        return None

    if not os.getenv("GOOGLE_API_KEY"):
        logger.warning(
            "GOOGLE_API_KEY is not set; cannot build vector cache. Running BM25-only mode."
        )
        return None

    vectors_list: list[np.ndarray] = []
    total = len(data)
    for index, item in enumerate(data, start=1):
        vec = embed_text(item["content"], task_type=DOCUMENT_TASK_TYPE, use_cache=False)
        vectors_list.append(vec)
        logger.info("Embedded %d/%d: %s", index, total, item["filename"])

    vectors = normalize_matrix(np.stack(vectors_list))
    try:
        _atomic_save_npy(VECTORS_FILE, vectors)
        save_manifest(expected_manifest)
        logger.info("Saved %d normalized vectors to %s", vectors.shape[0], VECTORS_FILE)
    except Exception as e:
        logger.warning("Failed to save vectors to disk: %s", e)

    return vectors


def embed_text(
    chunk: str,
    task_type: str = DOCUMENT_TASK_TYPE,
    *,
    use_cache: bool | None = None,
) -> np.ndarray:
    """Request an L2-normalized embedding for text and return a 1-D float32 numpy array."""
    if not chunk or not chunk.strip():
        raise ValueError("Cannot embed empty text")

    if use_cache is None:
        use_cache = task_type == QUERY_TASK_TYPE

    if use_cache:
        cached = query_embedding_cache.get(EMBEDDING_MODEL, task_type, chunk)
        if cached is not None:
            return cached

    genai_client = get_genai_client()
    last_error: Exception | None = None

    for attempt in range(1, EMBED_RETRIES + 1):
        try:
            rate_limiter.acquire(chunk)
            resp = genai_client.models.embed_content(
                model=EMBEDDING_MODEL,
                contents=[chunk],
                config=types.EmbedContentConfig(task_type=task_type),
            )
            if resp is None:
                raise RuntimeError("Embedding API returned None response")
            embeddings = getattr(resp, "embeddings", None)
            if not embeddings:
                raise RuntimeError("Embedding API returned no embeddings")
            values = getattr(embeddings[0], "values", None)
            if values is None:
                raise RuntimeError("Embedding object has no values")
            vec = normalize_vector(np.array(values, dtype=np.float32))
            if use_cache:
                query_embedding_cache.set(EMBEDDING_MODEL, task_type, chunk, vec)
            return vec
        except Exception as e:
            last_error = e
            if _is_non_retryable_error(e) or attempt == EMBED_RETRIES:
                break
            sleep_seconds = (2 ** (attempt - 1)) + random.uniform(0.0, 0.25)
            logger.warning(
                "Embedding attempt %d/%d failed (%s). Retrying in %.2fs...",
                attempt,
                EMBED_RETRIES,
                e,
                sleep_seconds,
            )
            time.sleep(sleep_seconds)

    raise RuntimeError(f"Embedding failed after {EMBED_RETRIES} attempts: {last_error}")


def initialize_vector_database(
    input_dir: Path | str = ENCODED_DIR,
    json_dir: Path | str | None = PROCESSED_JSON_DIR,
) -> np.ndarray | None:
    """Load dataset, build BM25 index, and load/build normalized dense vector index."""
    global vector_database, clinical_records, bm25_index
    with _state_lock:
        data = load_data_from_encoded(input_dir, json_dir=json_dir)
        clinical_records = data
        bm25_index = BM25Index(data)
        vector_database = build_or_load_vector_db(data)
        logger.info(
            "Initialized clinical RAG index: %d guidelines, BM25=ready, dense=%s",
            len(data),
            f"{vector_database.shape}" if vector_database is not None else "unavailable",
        )
        return vector_database


def get_clinical_chunks() -> list[dict[str, Any]]:
    with _state_lock:
        if clinical_records is None:
            initialize_vector_database(ENCODED_DIR)
        assert clinical_records is not None
        return clinical_records


def get_rag_status() -> dict[str, Any]:
    with _state_lock:
        return {
            "chunks_loaded": len(clinical_records) if clinical_records is not None else 0,
            "bm25_ready": bm25_index is not None,
            "vectors_loaded": vector_database is not None,
            "vector_shape": list(vector_database.shape) if vector_database is not None else None,
            "embedding_model": EMBEDDING_MODEL,
            "google_api_key_configured": bool(os.getenv("GOOGLE_API_KEY")),
        }


# ---------------------------------------------------------------------------
# Follow-up contextualization, deduplication, MMR & hybrid retrieval
# ---------------------------------------------------------------------------
def contextualize_query(
    query: str,
    previous_messages: list[dict[str, str]] | None = None,
) -> str:
    """Augment short/anaphoric follow-up questions with recent user topic context."""
    cleaned = " ".join((query or "").split()).strip()
    if not cleaned or not previous_messages:
        return cleaned

    lower = cleaned.lower()
    tokens = tokenize_clinical_text(cleaned, expand_synonyms=False, remove_stopwords=True)
    has_known_condition = bm25_index.known_condition_match(cleaned) if bm25_index else False

    is_follow_up = False
    if not has_known_condition:
        raw_words = set(_TOKEN_RE.findall(lower))
        if any(
            lower.startswith(prefix) or (len(prefix) > 6 and prefix in lower)
            for prefix in _CONVERSATIONAL_FOLLOW_UP_PREFIXES
        ):
            is_follow_up = True
        elif len(tokens) <= 5:
            is_follow_up = True
        elif raw_words & _FOLLOW_UP_PRONOUNS:
            is_follow_up = True

    if not is_follow_up:
        return cleaned

    recent_user_msgs = [
        " ".join((m.get("content") or "").split()).strip()
        for m in previous_messages
        if m.get("role") == "user" and (m.get("content") or "").strip()
    ]
    if not recent_user_msgs:
        return cleaned

    # Pick the most recent prior user message that adds distinct topic terms (preferring one mentioning a condition)
    anchor = recent_user_msgs[-1]
    if bm25_index:
        for msg in reversed(recent_user_msgs[-3:]):
            if bm25_index.known_condition_match(msg):
                anchor = msg
                break

    if len(anchor) > 200:
        anchor = anchor[:200].rsplit(" ", 1)[0]

    return f"{anchor} — {cleaned}"


def _jaccard_similarity(a: frozenset[str], b: frozenset[str]) -> float:
    if not a or not b:
        return 0.0
    inter = len(a & b)
    if inter == 0:
        return 0.0
    return inter / len(a | b)


def _assess_confidence(
    top_dense: float | None,
    top_bm25: float,
    top_coverage: float,
    retrieval_mode: str,
) -> str:
    if retrieval_mode == "hybrid" and top_dense is not None:
        if top_dense >= DENSE_HIGH_THRESHOLD or (top_dense >= 0.63 and top_coverage >= 0.5):
            return "high"
        if top_dense >= DENSE_MEDIUM_THRESHOLD or (top_bm25 >= 6.0 and top_coverage >= 0.5):
            return "medium"
        if top_dense >= 0.45 or top_bm25 >= 2.0:
            return "low"
        return "none"

    # BM25-only confidence calibration
    if top_bm25 >= 10.0 and top_coverage >= 0.5:
        return "high"
    if top_bm25 >= 4.5 and top_coverage >= 0.33:
        return "medium"
    if top_bm25 >= 1.5:
        return "low"
    return "none"


def retrieve_chunks(
    query: str,
    top_k: int = 5,
    *,
    query_vector: np.ndarray | None = None,
    use_dense: bool = True,
    mmr_lambda: float = MMR_LAMBDA,
    dedup_jaccard_threshold: float = DEDUP_JACCARD_THRESHOLD,
) -> list[dict[str, Any]]:
    """Retrieve top_k clinical guidelines using hybrid dense + BM25 RRF, dedup, and MMR."""
    with _state_lock:
        if clinical_records is None or bm25_index is None:
            initialize_vector_database(ENCODED_DIR)
        assert clinical_records is not None
        assert bm25_index is not None
        records = clinical_records
        local_bm25 = bm25_index
        local_vectors = vector_database

    if top_k <= 0:
        top_k = 5
    if not query or not query.strip():
        return []

    n_docs = len(records)
    bm25_scores, bm25_coverages = local_bm25.score_all(query)
    bm25_ranked = np.argsort(bm25_scores)[::-1]

    dense_scores: np.ndarray | None = None
    retrieval_mode = "bm25"

    if use_dense and local_vectors is not None:
        try:
            if query_vector is None:
                qvec = embed_text(query, task_type=QUERY_TASK_TYPE, use_cache=True)
            else:
                qvec = normalize_vector(query_vector)
            if qvec.shape[0] != local_vectors.shape[1]:
                raise ValueError(
                    f"Query embedding dim {qvec.shape[0]} != index dim {local_vectors.shape[1]}"
                )
            dense_scores = local_vectors @ qvec
            retrieval_mode = "hybrid"
        except Exception as exc:
            logger.warning(
                "Dense retrieval unavailable (%s); falling back to BM25-only retrieval.",
                exc,
            )
            dense_scores = None
            retrieval_mode = "bm25_fallback"

    # Reciprocal Rank Fusion over candidate pool
    candidate_pool_size = min(n_docs, max(top_k * 6, 30))
    fused: dict[int, float] = {}

    if retrieval_mode == "hybrid" and dense_scores is not None:
        dense_ranked = np.argsort(dense_scores)[::-1]
        for rank, idx_np in enumerate(dense_ranked[:candidate_pool_size], start=1):
            idx = int(idx_np)
            fused[idx] = fused.get(idx, 0.0) + (HYBRID_DENSE_WEIGHT / (HYBRID_RRF_K + rank))

    for rank, idx_np in enumerate(bm25_ranked[:candidate_pool_size], start=1):
        idx = int(idx_np)
        if bm25_scores[idx] <= 0.0:
            continue
        weight = HYBRID_BM25_WEIGHT if retrieval_mode == "hybrid" else 1.0
        fused[idx] = fused.get(idx, 0.0) + (weight / (HYBRID_RRF_K + rank))

    if not fused:
        # Pure fallback if BM25 had zero term overlap and dense was unavailable
        return []

    # Sort candidates by fused score, preferring canonical (non-suffixed) filenames on near-ties
    candidates = sorted(
        fused.items(),
        key=lambda kv: (
            round(kv[1], 6),
            0 if not records[kv[0]]["is_suffixed_duplicate"] else -1,
            float(dense_scores[kv[0]]) if dense_scores is not None else float(bm25_scores[kv[0]]),
        ),
        reverse=True,
    )

    max_fused = candidates[0][1] if candidates else 1.0
    selected: list[int] = []
    remaining: list[tuple[int, float]] = list(candidates)

    while len(selected) < top_k and remaining:
        best_pos = -1
        best_mmr = -1e9

        for pos, (idx, raw_score) in enumerate(remaining):
            rec = records[idx]
            # Near-duplicate suppression (e.g. SCORPION STING vs SCORPION STING_2,
            # NEONATAL JAUNDICE vs NEONTAL JAUNDICE, POLIOMYELITIS vs _2)
            rec_title_key = _canonical_title_key(rec["condition_name"])
            is_dup = False
            for sel_idx in selected:
                sel_rec = records[sel_idx]
                if rec_title_key and rec_title_key == _canonical_title_key(sel_rec["condition_name"]):
                    is_dup = True
                    break
                jaccard = _jaccard_similarity(rec["dedup_tokens"], sel_rec["dedup_tokens"])
                if jaccard >= dedup_jaccard_threshold:
                    is_dup = True
                    break
            if is_dup:
                continue

            if not selected:
                best_pos = pos
                best_mmr = raw_score
                break

            rel = raw_score / max_fused if max_fused > 0 else 0.0
            max_sim = 0.0
            if local_vectors is not None:
                sim_vec = local_vectors[selected] @ local_vectors[idx]
                max_sim = float(np.max(sim_vec))
            else:
                max_sim = max(
                    _jaccard_similarity(rec["dedup_tokens"], records[sel_idx]["dedup_tokens"])
                    for sel_idx in selected
                )

            mmr_score = mmr_lambda * rel - (1.0 - mmr_lambda) * max_sim
            if mmr_score > best_mmr:
                best_mmr = mmr_score
                best_pos = pos

        if best_pos == -1:
            break

        sel_idx, _ = remaining.pop(best_pos)
        selected.append(sel_idx)

    if not selected:
        return []

    top_idx = selected[0]
    overall_confidence = _assess_confidence(
        top_dense=float(dense_scores[top_idx]) if dense_scores is not None else None,
        top_bm25=float(bm25_scores[top_idx]),
        top_coverage=bm25_coverages[top_idx],
        retrieval_mode=retrieval_mode,
    )

    results: list[dict[str, Any]] = []
    for rank, idx in enumerate(selected, start=1):
        rec = records[idx]
        d_score = float(dense_scores[idx]) if dense_scores is not None else None
        b_score = float(bm25_scores[idx])
        cov = bm25_coverages[idx]
        results.append(
            {
                "rank": rank,
                "index": idx,
                "filename": rec["filename"],
                "condition_name": rec["condition_name"],
                "condition_slug": rec["condition_slug"],
                "source": rec["source"],
                "content": rec["formatted_context"],
                "raw_toon": rec["content"],
                "score": round(float(fused[idx]), 6),
                "dense_score": round(d_score, 4) if d_score is not None else None,
                "bm25_score": round(b_score, 4),
                "term_coverage": round(cov, 4),
                "confidence": _assess_confidence(d_score, b_score, cov, retrieval_mode),
                "overall_confidence": overall_confidence,
                "retrieval_mode": retrieval_mode,
            }
        )

    return results


def retrieve_similar_chunks(query: str, top_k: int = 5) -> np.ndarray:
    """Return the indices of the top_k most relevant guideline chunks for a query."""
    results = retrieve_chunks(query, top_k=top_k)
    return np.array([r["index"] for r in results], dtype=int)


def format_retrieved_context(
    results: list[dict[str, Any]],
    max_chars: int = MAX_CONTEXT_CHARS,
) -> str:
    """Format retrieved guideline records into delimited Markdown blocks within a char budget."""
    if not results:
        return "No matching NSTG 2022 guidelines were retrieved for this query."

    sections: list[str] = []
    used_chars = 0

    for idx, item in enumerate(results):
        header = (
            f"[Source {item['rank']}: {item['condition_name']} | "
            f"Guideline: {item['source']} | Relevance: {item['confidence']}]"
        )
        body = (item.get("content") or "").strip()
        block = f"{header}\n{body}"

        if idx == 0:
            # Always keep the top match complete unless it alone wildly exceeds budget
            if max_chars > 0 and len(block) > max_chars:
                block = block[:max_chars].rsplit("\n", 1)[0] + "\n...[truncated]"
            sections.append(block)
            used_chars += len(block)
            continue

        projected = used_chars + len(block) + 2
        if max_chars > 0 and projected > max_chars:
            remaining = max_chars - used_chars - len(header) - 32
            if remaining >= 400:
                trimmed = body[:remaining].rsplit("\n", 1)[0] + "\n...[truncated]"
                sections.append(f"{header}\n{trimmed}")
            break

        sections.append(block)
        used_chars = projected

    return "\n\n---\n\n".join(sections)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    initialize_vector_database()
