"""Verify an externally supplied R3.4 benchmark. No corpus or evaluation items are embedded."""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
from pathlib import Path


def dataset_fingerprint(corpus: Path, query_set: Path) -> str:
    corpus, query_set = corpus.resolve(strict=True), query_set.resolve(strict=True)
    files = [("set/split.json", query_set / "split.json"), ("set/queries.jsonl", query_set / "queries.jsonl")]
    files.extend((f"corpus/{p.relative_to(corpus).as_posix()}", p) for p in sorted(corpus.rglob("*.md")))
    if (corpus / "SOURCES.json").is_file():
        files.append(("corpus/SOURCES.json", corpus / "SOURCES.json"))
    if len(files) <= 2:
        raise ValueError("benchmark corpus has no documents")
    digest = hashlib.sha256()
    for name, path in sorted(files):
        root = corpus if name.startswith("corpus/") else query_set
        real_path = path.resolve(strict=True)
        if not real_path.is_relative_to(root) or not real_path.is_file():
            raise ValueError(f"benchmark member is outside the selected dataset: {name}")
        with path.open("rb") as source:
            fingerprint = hashlib.file_digest(source, "sha256").hexdigest()
        digest.update(json.dumps([name, fingerprint], ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n")
    return digest.hexdigest()


def verify_dataset(corpus: Path, query_set: Path, expected: str) -> str:
    actual = dataset_fingerprint(corpus, query_set)
    if not hmac.compare_digest(expected.lower(), actual):
        raise ValueError("benchmark corpus or query set does not match the supplied SHA-256")
    return actual


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--corpus", type=Path, required=True)
    parser.add_argument("--set", type=Path, required=True)
    parser.add_argument("--dataset-sha256", required=True)
    args = parser.parse_args()
    print(verify_dataset(args.corpus, args.set, args.dataset_sha256))


if __name__ == "__main__":
    main()
