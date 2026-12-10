import argparse
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

BASE = Path(__file__).resolve().parent


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def evaluate(documents):
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)

        for folder in ("expected", "responses", "reviews"):
            (root / folder).mkdir()

        for stem in documents:
            expected_path = BASE / "expected" / f"{stem}.json"

            automated_dir = BASE / "responses" / "automated"
            files = list(automated_dir.glob(f"{stem}_*.json"))

            if not files:
                raise FileNotFoundError(
                    f"{stem}: automated response not found"
                )

            latest = max(
                files,
                key=lambda p: p.stat().st_mtime_ns,
            )

            load(latest)


            if not expected_path.exists():
                raise FileNotFoundError(expected_path)

            shutil.copy2(
                expected_path,
                root / "expected" / f"{stem}.json",
            )

            shutil.copy2(
                latest,
                root / "responses" / f"{stem}.json",
            )

            review_path = BASE / "reviews" / f"{stem}.json"

            if review_path.exists():
                shutil.copy2(
                    review_path,
                    root / "reviews" / f"{stem}.json",
                )

            print(f"Selected: {stem} | Source: {latest.name}")

        shutil.copy2(BASE / "matching.py", root / "matching.py")

        shutil.copy2(
            BASE / "compare.py",
            root / "compare.py",
        )

        subprocess.run(
            [sys.executable, str(root / "compare.py")],
            check=True,
        )

        output_dir = BASE / "reports" / "automated"
        output_dir.mkdir(parents=True, exist_ok=True)

        for filename in ("pilot_report.md", "errors.csv"):
            shutil.copy2(
                root / "reports" / filename,
                output_dir / filename,
            )

    print("\nAutomated evaluation completed.")
    print("Documents:", len(documents))
    print("Report:", output_dir / "pilot_report.md")
    print("Errors:", output_dir / "errors.csv")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--document",
        action="append",
        help="Document filename stem; may be specified repeatedly",
    )

    parser.add_argument(
        "--all",
        action="store_true",
        help="Evaluate all documents with expected answers",
    )

    args = parser.parse_args()

    if args.all and args.document:
        parser.error("Use --all or --document, not both")

    if args.all:
        documents = [
            path.stem
            for path in sorted((BASE / "expected").glob("*.json"))
        ]
    else:
        documents = args.document or ["dublin_001"]

    documents = list(dict.fromkeys(documents))

    if not documents:
        parser.error("No documents found")

    for stem in documents:
        if Path(stem).name != stem or stem in (".", ".."):
            parser.error(f"Invalid document identifier: {stem}")

    evaluate(documents)
