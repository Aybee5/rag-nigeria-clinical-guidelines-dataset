from collections import defaultdict
import math
from typing import Any


def _matches_any(condition_name: str, expected_conditions: list[str]) -> bool:
    name_lower = condition_name.strip().lower()
    return any(exp.strip().lower() in name_lower for exp in expected_conditions)


def _compute_ndcg(relevances: list[int], k: int) -> float:
    dcg = 0.0
    for rank, rel in enumerate(relevances[:k], start=1):
        if rel > 0:
            dcg += rel / math.log2(rank + 1)
    ideal = sorted(relevances, reverse=True)[:k]
    idcg = sum(rel / math.log2(rank + 1) for rank, rel in enumerate(ideal, start=1) if rel > 0)
    return (dcg / idcg) if idcg > 0 else 0.0


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, math.ceil((pct / 100.0) * len(ordered)) - 1))
    return ordered[idx]


class ClinicalRAGEvaluator:
    """Evaluates retrieval accuracy, deduplication, keyword coverage, and confidence calibration."""

    def __init__(self, top_k: int = 5):
        self.top_k = top_k
        self.results: list[dict[str, Any]] = []

    def evaluate_case(
        self,
        test_case: dict[str, Any],
        retrieved: list[dict[str, Any]],
        formatted_context: str,
        latency_ms: float,
        effective_query: str | None = None,
    ) -> dict[str, Any]:
        query_id = test_case.get("id", "unknown")
        category = test_case.get("category", "general")
        query = test_case.get("query", "")
        out_of_scope = bool(test_case.get("out_of_scope", False))
        expected_conditions = test_case.get("expected_conditions") or []
        expected_keywords = test_case.get("expected_keywords") or []

        names = [r.get("condition_name", "") for r in retrieved]
        lower_names = [n.strip().lower() for n in names]
        has_duplicates = len(lower_names) != len(set(lower_names))
        overall_confidence = retrieved[0].get("overall_confidence", "none") if retrieved else "none"
        retrieval_mode = retrieved[0].get("retrieval_mode", "bm25") if retrieved else "bm25"

        if out_of_scope:
            passed = overall_confidence in {"none", "low"}
            record = {
                "id": query_id,
                "category": category,
                "query": query,
                "effective_query": effective_query or query,
                "out_of_scope": True,
                "overall_confidence": overall_confidence,
                "retrieval_mode": retrieval_mode,
                "top_conditions": names[:3],
                "has_duplicates": has_duplicates,
                "latency_ms": round(latency_ms, 2),
                "pass": passed,
            }
            self.results.append(record)
            return record

        relevances = [1 if _matches_any(name, expected_conditions) else 0 for name in names]
        first_rank = next((i + 1 for i, rel in enumerate(relevances) if rel == 1), None)

        hit_at_1 = first_rank == 1
        hit_at_3 = first_rank is not None and first_rank <= 3
        hit_at_5 = first_rank is not None and first_rank <= 5
        rr = (1.0 / first_rank) if first_rank is not None and first_rank <= self.top_k else 0.0
        ndcg = _compute_ndcg(relevances, self.top_k)

        ctx_lower = (formatted_context or "").lower()
        if expected_keywords:
            kw_hits = [kw for kw in expected_keywords if kw.lower() in ctx_lower]
            kw_coverage = len(kw_hits) / len(expected_keywords)
            missing_keywords = [kw for kw in expected_keywords if kw.lower() not in ctx_lower]
        else:
            kw_coverage = 1.0
            missing_keywords = []

        dup_ok = (not has_duplicates) if test_case.get("check_no_duplicates") else True
        passed = hit_at_3 and dup_ok and (kw_coverage >= 0.5)

        record = {
            "id": query_id,
            "category": category,
            "query": query,
            "effective_query": effective_query or query,
            "out_of_scope": False,
            "expected_conditions": expected_conditions,
            "top_conditions": names[: self.top_k],
            "first_relevant_rank": first_rank,
            "hit_at_1": hit_at_1,
            "hit_at_3": hit_at_3,
            "hit_at_5": hit_at_5,
            "reciprocal_rank": round(rr, 4),
            "ndcg": round(ndcg, 4),
            "keyword_coverage": round(kw_coverage, 4),
            "missing_keywords": missing_keywords,
            "has_duplicates": has_duplicates,
            "overall_confidence": overall_confidence,
            "retrieval_mode": retrieval_mode,
            "latency_ms": round(latency_ms, 2),
            "pass": passed,
        }
        self.results.append(record)
        return record

    def summarize(self) -> dict[str, Any]:
        in_scope = [r for r in self.results if not r["out_of_scope"]]
        out_of_scope = [r for r in self.results if r["out_of_scope"]]
        dup_cases = [r for r in self.results if r["category"] == "duplicate_check"]
        latencies = [r["latency_ms"] for r in self.results]

        n_in = len(in_scope)
        n_oos = len(out_of_scope)
        n_total = len(self.results)
        passed_total = sum(1 for r in self.results if r["pass"])

        by_cat: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for r in self.results:
            by_cat[r["category"]].append(r)

        category_summary: dict[str, dict[str, Any]] = {}
        for cat, items in sorted(by_cat.items()):
            cat_in = [x for x in items if not x["out_of_scope"]]
            category_summary[cat] = {
                "count": len(items),
                "pass_rate": round(sum(1 for x in items if x["pass"]) / len(items), 4),
                "recall_at_1": (
                    round(sum(1 for x in cat_in if x["hit_at_1"]) / len(cat_in), 4)
                    if cat_in
                    else None
                ),
                "mrr": (
                    round(sum(x["reciprocal_rank"] for x in cat_in) / len(cat_in), 4)
                    if cat_in
                    else None
                ),
                "avg_latency_ms": round(sum(x["latency_ms"] for x in items) / len(items), 2),
            }

        return {
            "total_queries": n_total,
            "in_scope_queries": n_in,
            "out_of_scope_queries": n_oos,
            "passed_queries": passed_total,
            "pass_rate": round(passed_total / n_total, 4) if n_total else 0.0,
            "top_k": self.top_k,
            "recall_at_1": round(sum(1 for r in in_scope if r["hit_at_1"]) / n_in, 4) if n_in else 0.0,
            "recall_at_3": round(sum(1 for r in in_scope if r["hit_at_3"]) / n_in, 4) if n_in else 0.0,
            "recall_at_5": round(sum(1 for r in in_scope if r["hit_at_5"]) / n_in, 4) if n_in else 0.0,
            "mrr": round(sum(r["reciprocal_rank"] for r in in_scope) / n_in, 4) if n_in else 0.0,
            "ndcg": round(sum(r["ndcg"] for r in in_scope) / n_in, 4) if n_in else 0.0,
            "avg_keyword_coverage": (
                round(sum(r["keyword_coverage"] for r in in_scope) / n_in, 4) if n_in else 0.0
            ),
            "dedup_pass_rate": (
                round(sum(1 for r in dup_cases if not r["has_duplicates"]) / len(dup_cases), 4)
                if dup_cases
                else 1.0
            ),
            "oos_calibration_rate": (
                round(sum(1 for r in out_of_scope if r["pass"]) / n_oos, 4) if n_oos else 1.0
            ),
            "avg_latency_ms": round(sum(latencies) / len(latencies), 2) if latencies else 0.0,
            "p95_latency_ms": round(_percentile(latencies, 95), 2),
            "categories": category_summary,
        }

    def generate_report(self) -> dict[str, Any]:
        return {
            "summary": self.summarize(),
            "results": self.results,
        }