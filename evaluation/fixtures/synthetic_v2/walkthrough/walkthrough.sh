#!/usr/bin/env bash
# Complete evaluation workflow on the synthetic_v2 dataset, without model or
# OCR requests (scripted offline replies) and without confidential data.
#
# Run from the project root:
#   bash evaluation/fixtures/synthetic_v2/walkthrough/walkthrough.sh
#
# Working copy: $W (default evaluation/datasets/walkthrough_v2, ignored by git).
# Remove it before running again. Expected results: expected_results.json.
# Every "bceval" line below is also executed by
# evaluation/pilot/tests/test_synthetic_v2_walkthrough.py (same arguments and
# expected exit codes), so this script and the test cannot drift apart.
set -euo pipefail
PY=${PY:-.venv/bin/python}
W=${W:-evaluation/datasets/walkthrough_v2}
S=$W/walkthrough
bceval() { "$PY" evaluation/pilot/bceval.py "$@"; }

# 0. Working copy of the dataset (the fixture itself stays unchanged).
test ! -e "$W" || { echo "$W exists; remove it first" >&2; exit 1; }
cp -r evaluation/fixtures/synthetic_v2 "$W"

# 1. Dataset description and validation.
bceval dataset describe "$W"
bceval dataset validate "$W" --mode extractor

# 2. Dry run: validation and plan, nothing written, no request.
bceval run --config "$S/run_classifier.json" --dataset "$W" --dry-run --offline "$S/offline_script.json"

# 3. Classification run (configuration A) and evaluation of the saved responses.
bceval run --config "$S/run_classifier.json" --dataset "$W" --offline "$S/offline_script.json"
bceval status "$W/runs/classifier_batches/cls_a"
bceval evaluate classification "$W" --batch "$W/runs/classifier_batches/cls_a" --out "$W/results/classifier"

# 4. Extraction run A, evaluation with the assessment store.
bceval run --config "$S/run_extractor_a.json" --dataset "$W" --offline "$S/offline_script.json"
bceval review init --dataset "$W" --config "$S/evaluation.json"
bceval evaluate extraction "$W" --batches ext_a --config "$S/evaluation.json" --out "$W/results/extractor_a"

# 5. Semantic review: queue, decisions (filled in: review_decisions.csv), rescoring.
bceval review queue "$W/results/extractor_a/results.json" --dataset "$W" --config "$S/evaluation.json" --out "$W/review/round1"
bceval review apply "$S/review_decisions.csv" --queue "$W/review/round1/queue.json" --dataset "$W" --config "$S/evaluation.json"
bceval rescore "$W/results/extractor_a/results.json" --dataset "$W" --config "$S/evaluation.json" --out "$W/results/extractor_a_rescored"

# 6. Extraction run B (other model); a technical failure remains final.
bceval run --config "$S/run_extractor_b.json" --dataset "$W" --offline "$S/offline_script.json"
bceval status "$W/runs/batches/ext_b"
bceval resume "$W/runs/batches/ext_b" --offline "$S/offline_script.json"
bceval evaluate extraction "$W" --batches ext_b --config "$S/evaluation.json" --out "$W/results/extractor_b"

# 7. Comparison. Without a declared variable the model difference is reported as
#    "undeclared"; with strict_variables it is refused (exit 1); declared: compatible.
bceval compare "$W/results/extractor_a_rescored/results.json" "$W/results/extractor_b/results.json" --dataset "$W" --out "$W/comparisons/undeclared"
bceval compare "$W/results/extractor_a_rescored/results.json" "$W/results/extractor_b/results.json" --settings "$S/compare_strict.json" --dataset "$W" --out "$W/comparisons/strict" || test $? -eq 1
bceval compare "$W/results/extractor_a_rescored/results.json" "$W/results/extractor_b/results.json" --settings "$S/compare_model.json" --dataset "$W" --out "$W/comparisons/model_a_vs_b"

# 8. OCR on the original documents.
bceval run --config "$S/run_ocr.json" --dataset "$W" --offline "$S/offline_script.json"
bceval evaluate ocr "$W" --batch ocr_a --out "$W/results/ocr"

# 9. Genuine end to end through the production view (scripted model and OCR,
#    no network), then evaluation of the final responses.
bceval run --config "$S/run_e2e.json" --dataset "$W" --offline "$S/offline_script.json"
bceval evaluate e2e-summary "$W/runs/e2e_batches/e2e_a" --out "$W/results/e2e_summary.json"
bceval evaluate classification "$W" --batch "$W/runs/e2e_batches/e2e_a" --out "$W/results/e2e_classification"
bceval evaluate extraction "$W" --batches e2e_a --batches-dir "$W/runs/e2e_batches" --config "$S/evaluation.json" --out "$W/results/e2e_extraction"

# 10. Reports: private (document-level, protected storage) and shareable.
bceval report --settings "$S/report_private.json" --out "$W/reports/private"
bceval report --settings "$S/report_shareable.json" --out "$W/reports/shareable"
