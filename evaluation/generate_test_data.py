import argparse
import json
from pathlib import Path
import random


DEFAULT_DATASET_DIR = Path(__file__).resolve().parent.parent / "backend" / "data" / "processed_json"


def _slug_id(prefix: str, name: str) -> str:
    clean = "".join(ch.lower() if ch.isalnum() else "_" for ch in name).strip("_")
    while "__" in clean:
        clean = clean.replace("__", "_")
    return f"{prefix}_{clean[:40]}"


def generate_queries(dataset_dir: Path, max_conditions: int = 30, seed: int = 42) -> list[dict]:
    files = sorted(dataset_dir.glob("*.json"))
    if not files:
        raise FileNotFoundError(f"No JSON guideline files found in {dataset_dir}")

    rng = random.Random(seed)
    chosen = rng.sample(files, k=min(max_conditions, len(files)))
    queries: list[dict] = []

    for path in chosen:
        data = json.loads(path.read_text(encoding="utf-8"))
        name = (data.get("condition_name") or path.stem).strip()
        if not name:
            continue

        drugs = [d for d in (data.get("treatment", {}).get("drug") or []) if isinstance(d, str) and d.strip()]
        if drugs:
            template = f"What is the recommended treatment for {name}?"
            cat = "generated_treatment"
        else:
            template = f"What are the clinical features and management of {name}?"
            cat = "generated_overview"

        queries.append(
            {
                "id": _slug_id(cat, name),
                "category": cat,
                "query": template,
                "expected_conditions": [name.lower()],
                "expected_keywords": [name.lower().split()[0]],
            }
        )

    return queries


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Generate offline NSTG 2022 clinical RAG evaluation queries from processed_json/"
    )
    parser.add_argument("--dataset-dir", type=Path, default=DEFAULT_DATASET_DIR)
    parser.add_argument("--count", type=int, default=30, help="Number of conditions to sample")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument(
        "--output",
        type=Path,
        default=Path(__file__).resolve().parent / "generated_queries.json",
    )
    args = parser.parse_args()

    queries = generate_queries(args.dataset_dir, max_conditions=args.count, seed=args.seed)
    payload = {
        "description": f"Offline-generated NSTG 2022 evaluation queries (count={len(queries)}, seed={args.seed})",
        "test_queries": queries,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    print(f"Wrote {len(queries)} queries to {args.output}")


if __name__ == "__main__":
    main()