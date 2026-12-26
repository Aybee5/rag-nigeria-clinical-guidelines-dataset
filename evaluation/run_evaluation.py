import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
import time

REPO_ROOT = Path(__file__).resolve().parent.parent
BACKEND_DIR = REPO_ROOT / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from metrics import ClinicalRAGEvaluator
import rag_processing


def load_queries(path: Path) -> list[dict]:
    data = json.loads(path.read_text(encoding="utf-8"))
    queries = data.get("test_queries", [])
    if not queries:
        raise ValueError(f"No test_queries found in {path}")
    return queries


def run_evaluation(
    queries_path: Path,
    mode: str = "bm25",
    top_k: int = 5,
    output_path: Path | None = None,
    min_recall_at_1: float | None = None,
) -> dict:
    queries = load_queries(queries_path)
    rag_processing.initialize_vector_database(
        rag_processing.ENCODED_DIR, rag_processing.PROCESSED_JSON_DIR
    )
    use_dense = mode == "hybrid"

    evaluator = ClinicalRAGEvaluator(top_k=top_k)

    for case in queries:
        history = case.get("history")
        effective_query = rag_processing.contextualize_query(case["query"], history)

        t0 = time.perf_counter()
        retrieved = rag_processing.retrieve_chunks(
            effective_query,
            top_k=top_k,
            use_dense=use_dense,
        )
        latency_ms = (time.perf_counter() - t0) * 1000.0
        formatted_context = rag_processing.format_retrieved_context(retrieved)

        evaluator.evaluate_case(
            test_case=case,
            retrieved=retrieved,
            formatted_context=formatted_context,
            latency_ms=latency_ms,
            effective_query=effective_query,
        )

    report = evaluator.generate_report()
    report["metadata"] = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "requested_mode": mode,
        "top_k": top_k,
        "queries_file": str(queries_path),
        "rag_status": rag_processing.get_rag_status(),
    }

    summary = report["summary"]
    print("=" * 64)
    print(f"NSTG 2022 Clinical RAG Evaluation ({mode.upper()}, top_k={top_k})")
    print("=" * 64)
    print(f"Total queries:          {summary['total_queries']} ({summary['in_scope_queries']} in-scope, {summary['out_of_scope_queries']} out-of-scope)")
    print(f"Overall pass rate:      {summary['passed_queries']}/{summary['total_queries']} ({summary['pass_rate'] * 100:.1f}%)")
    print(f"Recall@1 / @3 / @5:     {summary['recall_at_1'] * 100:.1f}% / {summary['recall_at_3'] * 100:.1f}% / {summary['recall_at_5'] * 100:.1f}%")
    print(f"MRR@{top_k}:                  {summary['mrr']:.4f}")
    print(f"NDCG@{top_k}:                 {summary['ndcg']:.4f}")
    print(f"Avg keyword coverage:   {summary['avg_keyword_coverage'] * 100:.1f}%")
    print(f"Dedup pass rate:        {summary['dedup_pass_rate'] * 100:.1f}%")
    print(f"OOS calibration rate:   {summary['oos_calibration_rate'] * 100:.1f}%")
    print(f"Latency avg / p95:      {summary['avg_latency_ms']:.2f} ms / {summary['p95_latency_ms']:.2f} ms")
    print("-" * 64)
    print("By category:")
    for cat, stats in summary["categories"].items():
        r1_str = f"R@1={stats['recall_at_1'] * 100:.0f}%" if stats["recall_at_1"] is not None else "n/a"
        print(
            f"  {cat:22s} n={stats['count']:2d}  pass={stats['pass_rate'] * 100:5.1f}%  {r1_str:8s}  avg={stats['avg_latency_ms']:5.2f}ms"
        )

    failures = [r for r in report["results"] if not r["pass"]]
    if failures:
        print("-" * 64)
        print("Failures:")
        for fail in failures:
            print(f"  - [{fail['id']}] {fail['query']!r}")
            print(f"      top={fail['top_conditions'][:3]} conf={fail['overall_confidence']}")
            if fail.get("missing_keywords"):
                print(f"      missing_keywords={fail['missing_keywords']}")

    if output_path is not None:
        if output_path.suffix == "":
            output_path.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
            output_path = output_path / f"nstg_eval_{mode}_{stamp}.json"
        else:
            output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
        print(f"\nSaved report to {output_path}")

    if min_recall_at_1 is not None and summary["recall_at_1"] < min_recall_at_1:
        raise SystemExit(
            f"Evaluation gate failed: Recall@1 {summary['recall_at_1']:.4f} < {min_recall_at_1:.4f}"
        )

    return report


def main() -> None:
    parser = argparse.ArgumentParser(description="Evaluate NSTG 2022 clinical RAG retrieval pipeline")
    parser.add_argument(
        "--mode",
        choices=("bm25", "hybrid"),
        default="bm25",
        help="Retrieval mode: 'bm25' (offline, default) or 'hybrid' (dense + BM25, requires GOOGLE_API_KEY)",
    )
    parser.add_argument("--top-k", type=int, default=5, help="Number of results to retrieve per query")
    parser.add_argument(
        "--test-queries",
        type=Path,
        default=Path(__file__).resolve().parent / "test_queries.json",
        help="Path to test queries JSON file",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Optional JSON file path or directory to save full evaluation report",
    )
    parser.add_argument(
        "--min-recall-at-1",
        type=float,
        default=None,
        help="Optional CI threshold (0.0-1.0); exits non-zero if Recall@1 falls below threshold",
    )
    args = parser.parse_args()
    run_evaluation(
        queries_path=args.test_queries,
        mode=args.mode,
        top_k=args.top_k,
        output_path=args.output,
        min_recall_at_1=args.min_recall_at_1,
    )


if __name__ == "__main__":
    main()