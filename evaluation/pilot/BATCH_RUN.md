# Batch evaluation for issue #518

## Requirements

- Existing pilot submit.py, compare.py and matching.py.
- Expected answers in expected/<document>.json.
- Source documents in documents/, using each reference's filename value.
- Optional verified, value-bound reviews in reviews/<document>.json.
- A running local Bescheid-Check server and its model services.
- A region slug accepted by that server.

The batch reuses submit.py, including its server URL and target language.
It does not start the server or change its configuration.

## Verify without a server or LLM

From the repository root:

```bash
.venv/bin/python -m unittest discover -s evaluation/pilot/tests -p 'test_*.py' -v
```

Seven batch tests use a fake submitter and the real comparison modules.
They check partial failures, invalid responses, missing files, timeouts,
separate runs, evaluation failures and exclusion of stale responses.

## Run selected documents

```bash
.venv/bin/python evaluation/pilot/run_batch.py \
  --document dublin_001 \
  --document jobcenter_001 \
  --region region-slug-1
```

region-slug-1 was accepted by the local server during the pilot.
Use the region configured on the server when running elsewhere.

Use --all instead of repeated --document arguments to submit every expected
JSON file. Each selected document is submitted again, including any document
processed previously. This is a new evaluation run, not a saved-answer report.

The default client timeout is 600 seconds per document. Change it with
--timeout. A client timeout does not guarantee cancellation of server work.
Documents are submitted sequentially. Inspect the current document's
jobs/<document>/submit.log for stage messages.

## Outputs

Every run creates a new evaluation/pilot/runs/batch_<UTC timestamp>/ folder:

- summary.md: processing coverage, failure count and report links.
- manifest.json: selection, region, timestamps, statuses and response paths.
- failures.csv: processing failures, interruptions and documents not run.
- jobs/<document>/: source document, reference, review, raw response and logs.
- code/: snapshot of the submission and evaluation scripts.
- evaluation/: successful inputs and the comparison code.
- evaluation/reports/pilot_report.md: classification and extraction metrics.
- evaluation/reports/errors.csv: evaluation errors and unreviewed fields.
- evaluation.log: comparison output or its traceback.

Existing responses and reports outside this run folder are not changed.
Only responses produced in this run are evaluated. A failed document never
falls back to a previous response. Wrong predictions are evaluated normally;
they are not processing failures. Unreviewed values remain visible in the
comparison report and its evaluation coverage.

When all documents fail, quality metrics are not calculated. When only some
succeed, metrics cover the successful subset; inspect processing coverage
before interpreting them. A comparison failure is reported separately from
submission failures.

Exit code 0 means all selected documents produced valid responses and the
comparison finished. It does not mean all predictions were correct. Exit
code 1 indicates a processing, setup or evaluation failure. Exit code 130
indicates interruption during submission.

## Current boundary

This step adds batch processing and isolated result folders. The server's
model version, prompts, settings and running code revision are not yet
captured. Full server provenance remains a separate task in the #518 plan.
The legacy compare_automated.py still reads responses/automated; use the report
printed by run_batch.py to inspect this batch.

## Superseded for new runs (S6)

New runs use `eval_runner.py` (see METRICS.md §8): validated configuration,
dry run, recorded fingerprints, bounded retries and resume, and a genuine
end-to-end mode through the production view. `run_batch.py`, `submit.py` and
`run_with_dns_guard.py` are kept because they produced historical batches;
they are not deleted.
