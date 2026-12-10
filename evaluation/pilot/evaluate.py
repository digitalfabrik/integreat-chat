"""Evaluate and compare saved runs: versioned results and metrics (#518, S3-S5).

No model, OCR or network requests: every subcommand reads saved run folders.

    evaluate.py extraction     <dataset> --batches B [B ...] --out DIR [options]
    evaluate.py classification <dataset> --batch B --out DIR [--cohort C]
    evaluate.py ocr            <dataset> --batch B --out DIR [--critical-fields F ...]
    evaluate.py metrics        <DIR/results.json> [--config CONFIG] [--dataset D]
    evaluate.py rescore        <DIR/results.json> --dataset D --config C --out DIR2
    evaluate.py review-queue   <results.json ...> --dataset D --config C --out DIR
    evaluate.py review-apply   <decisions.csv> --queue Q --dataset D --config C
    evaluate.py compare        <baseline results.json> <candidate results.json> --out DIR
                               [--settings S] [--dataset D] [--candidate-dataset D2]
                               [--rescore-config C]

Each evaluation writes ``DIR/results.json`` (envelope, see eval_results.py)
and ``DIR/metrics.json`` and refuses to overwrite existing files.

Extraction ``--config`` (JSON, dataset-specific; keeps such choices out of the
library)::

    {"approved": "<csv, relative to the dataset>",
     "proposals": "<json, relative to the dataset>",
     "reuse_rule": {"pattern": "<regex on the decision rationale>",
                    "untruncated": {"text_input": "<name>",
                                    "alternate_folder": "<folder>",
                                    "char_limit": 20000}},
     "layers": {"<name>": [{"match": {...}, "from": "...", "to": "...",
                            "reason": "..."}]}}

``reuse_rule``: an approved decision whose rationale matches ``pattern``
depended on the input context; it is reused only when both the declared text
input and the alternate input stay within ``char_limit`` (no truncation).
``layers`` are documented outcome overrides reported as separate figures.

Assessment store (S4, replaces ``approved``/``proposals``/``reuse_rule``)::

    {"store": "<store folder, relative to the dataset>",
     "assessment_rules": "<name of the semantic rule set>",
     "value_reviews": "checked" | "store" | "dataset",
     "value_review_rules": ["<rule set accepted for value reviews>", ...],
     "store_layers": ["<layer name>", ...]}

Semantic slots are resolved by ``eval_store.StoreResolver`` (structured
compatibility of reference, rules and input context). Value reviews
(``eval_store.VALUE_REVIEW_MODES``): ``checked`` (default, S5) passes each
stored value review through ``eval_store.ValueReviewGate``; its rule set must
be listed in ``value_review_rules`` (default: ``assessment_rules``).
``store`` and ``dataset`` are the historical S4/S3 bindings, kept only to
reproduce saved figures; their metrics carry a ``value_reviews`` label.
``rescore`` recomputes saved results after new approvals (value-review
application is fixed when a result set is evaluated and carried over); ``review-queue`` / ``review-apply`` are the
review workflow of ``eval_review``.

``compare`` (S5, ``eval_compare``) writes ``DIR/comparison.json`` and
``DIR/COMPARISON.md``. ``--settings`` (JSON): mode (``paired`` |
``matched_subset``), declared ``variables``, ``declared`` notes, ``view``,
``outcome_rank``, ``bootstrap``, ``provisional``, ``annotations``.
``--dataset`` supplies labels (classification) and original filenames;
``--rescore-config`` re-resolves both extraction result sets against one
common assessment-store snapshot before comparing (no model requests). An
incompatible comparison is written with ``status: refused`` and exits with 2.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from pathlib import Path

import dataset_spec
import eval_assessments as ea
import eval_classification as ec
import eval_compare as ecmp
import eval_extraction as ex
import eval_ocr as eo
import eval_results as er
import eval_review as ev
import eval_store as es
import matching

PAGE_MARKER = re.compile(r"^=== PAGE \d+ ===[ \t]*$", re.MULTILINE)


def model_chars(path: Path) -> int:
    """Characters the model receives (page markers removed, whitespace collapsed)."""
    import ocr_quality_analysis as oqa

    return len(oqa.collapse(PAGE_MARKER.sub("", path.read_text(encoding="utf-8"))))


def reuse_rule(dataset: dataset_spec.Dataset, rule: dict | None):
    if not rule:
        return ea.always_compatible
    cfg = rule["untruncated"]
    limit = cfg["char_limit"]
    folder = dataset.root / cfg["alternate_folder"]
    cache: dict[str, bool] = {}

    def same_context(rec: dict) -> bool:
        doc = rec["document_id"]
        if doc not in cache:
            alt = folder / f"{doc}.txt"
            cache[doc] = (alt.is_file()
                          and model_chars(dataset.text_path(cfg["text_input"], doc)) <= limit
                          and model_chars(alt) <= limit)
        return cache[doc]

    return ea.context_rule(rule["pattern"], same_context)


def load_config(path: Path | None) -> dict:
    return json.loads(path.read_text(encoding="utf-8")) if path else {}


def open_store(dataset_root: Path, config: dict) -> es.AssessmentStore | None:
    return es.AssessmentStore(dataset_root / config["store"]) if config.get("store") else None


def extraction_metrics(env: dict, config: dict,
                       store: es.AssessmentStore | None = None) -> dict:
    records = env["records"]
    out = {"result_run_id": env["run_id"], "component": "extraction",
           "approved": ex.metrics(records),
           "documents": ex.document_results(records)}
    store_cfg = env["configuration"].get("assessment_store")
    if store_cfg and store_cfg.get("value_reviews") != "checked":
        out["value_reviews"] = {"mode": store_cfg.get("value_reviews"),
                                "label": es.VALUE_REVIEW_MODES.get(
                                    store_cfg.get("value_reviews"), "unknown")}
    if any(r["assessment"]["status"] == "pending" for r in records):
        out["provisional"] = {
            "label": "PROVISIONAL - pending (not approved) assessments counted as decided",
            **ex.metrics(ex.provisional(records))}
    for name, overrides in config.get("layers", {}).items():
        layered = er.apply_layer(records, name, overrides, require_match=False)
        out.setdefault("layers", {})[name] = {
            "overrides": overrides,
            "applied": sum(any(x["layer"] == name for x in r["details"].get("layers", []))
                           for r in layered),
            **ex.metrics(layered)}
    for name in config.get("store_layers", []):
        if store is None:
            raise ValueError("store_layers need the assessment store")
        layered, applied = es.layer_records(records, store, name)
        statuses = Counter(x["status"] for r in layered for x in r["details"].get("layers", [])
                           if x["layer"] == name)
        out.setdefault("layers", {})[name] = {
            "source": "assessment store", "applied": applied,
            "assessment_status": dict(statuses),
            "label": ("separate layer; includes NOT approved assessments"
                      if set(statuses) - {"approved"} else "separate layer"),
            **ex.metrics(layered)}
    return out


def evaluate_extraction(dataset: dataset_spec.Dataset, batches: list[str], *,
                        experiment: str | None = None, cohort: str | None = None,
                        scope: str = "extraction_only", config: dict | None = None,
                        batches_dir: Path | None = None) -> tuple[dict, dict]:
    config = config or {}
    kinds = matching.kinds_for(dataset.fields)
    slots = ex.select_runs(dataset, batches, experiment, batches_dir)
    store = open_store(dataset.root, config)
    if store is not None:
        if config.get("approved") or config.get("proposals") or config.get("reuse_rule"):
            raise ValueError("use either the assessment store or approved/proposals files")
        if store.dataset_id != dataset.dataset_id:
            raise ValueError(f"store belongs to {store.dataset_id!r}")
        mode = value_review_mode(config)
        reviews_for = ((lambda doc: es.value_reviews(store, doc)) if mode == "store"
                       else None)
        gate = (es.ValueReviewGate(store, value_review_rules(config)) if mode == "checked"
                else None)
        records = ex.build_records(dataset, slots, scope=scope, cohort=cohort,
                                   resolver=es.StoreResolver(store),
                                   assessment_rules=config.get("assessment_rules"),
                                   reviews_for=reviews_for, value_review_gate=gate)
        cfg = ex.configuration(slots, records, scope, cohort, [config["store"]])
        cfg["assessment_store"] = store_configuration(store, config)
    else:
        approved = (ea.load_approved_csv(dataset.root / config["approved"], kinds)
                    if config.get("approved") else {})
        proposals = (ea.load_proposals_json(dataset.root / config["proposals"])
                     if config.get("proposals") else {})
        records = ex.build_records(dataset, slots, scope=scope, cohort=cohort,
                                   approved=approved, proposals=proposals,
                                   compatible=reuse_rule(dataset, config.get("reuse_rule")),
                                   assessment_rules=config.get("assessment_rules"))
        cfg = ex.configuration(slots, records, scope, cohort,
                               [config[k] for k in ("approved", "proposals") if config.get(k)])
        cfg["reuse_rule"] = config.get("reuse_rule")
    cfg["layers"] = config.get("layers", {})
    env = er.envelope("extraction", dataset.fingerprints(), cfg,
                      {"batches": batches, "experiment": experiment}, records)
    return env, extraction_metrics(env, config, store)


def value_review_mode(config: dict) -> str:
    mode = config.get("value_reviews", "checked")
    if mode not in es.VALUE_REVIEW_MODES:
        raise ValueError(f"unknown value_reviews mode {mode!r}")
    return mode


def value_review_rules(config: dict) -> list[str]:
    rules = config.get("value_review_rules")
    if rules is None:
        rules = [config["assessment_rules"]] if config.get("assessment_rules") else []
    return sorted(set(rules))


def store_configuration(store: es.AssessmentStore, config: dict) -> dict:
    out = {"path": config["store"], "log_fingerprint": store.log_fingerprint(),
           "versions": len(store.records),
           "assessment_rules": config.get("assessment_rules"),
           "value_reviews": value_review_mode(config),
           "store_layers": config.get("store_layers", [])}
    if out["value_reviews"] == "checked":
        out["value_review_rules"] = value_review_rules(config)
    return out


def rescore_extraction(env: dict, store: es.AssessmentStore, config: dict) -> tuple[dict, dict]:
    """Re-resolve saved extraction results against the current store.

    Deterministic outcomes, eligibility and execution states are kept; no run
    is repeated. The new envelope records the store state it was resolved with.
    Value reviews were applied when the results were evaluated (they decide
    deterministic outcomes); their mode is carried over from the saved
    configuration, not taken from ``config``.
    """
    records = ex.resolve(env["records"], es.StoreResolver(store))
    store_cfg = store_configuration(store, config)
    saved = env["configuration"].get("assessment_store") or {}
    store_cfg.pop("value_review_rules", None)
    store_cfg["value_reviews"] = saved.get("value_reviews", "dataset")
    if "value_review_rules" in saved:
        store_cfg["value_review_rules"] = saved["value_review_rules"]
    cfg = {**env["configuration"], "assessment_store": store_cfg,
           "rescored_from": env["run_id"]}
    new = er.envelope("extraction", env["dataset"], cfg, env["sources"],
                      records)
    return new, extraction_metrics(new, config, store)


def compare_results(baseline: dict, candidate: dict, settings: dict | None = None,
                    dataset: dataset_spec.Dataset | None = None,
                    candidate_dataset: dataset_spec.Dataset | None = None,
                    rescore_config: dict | None = None) -> dict:
    """``eval_compare.compare`` with dataset-derived labels and filenames.

    With ``rescore_config`` both extraction result sets are re-resolved with
    the assessment store it names (the baseline dataset's store), so both use
    one common approval snapshot.
    """
    cand_ds = candidate_dataset or dataset
    if rescore_config is not None:
        if dataset is None:
            raise ValueError("rescoring needs the dataset of the assessment store")
        store = open_store(dataset.root, rescore_config)
        if store is None:
            raise ValueError("the rescore config names no assessment store")
        for env in (baseline, candidate):
            if env["component"] != "extraction":
                raise ValueError("only extraction results can be rescored")
            if env["dataset"]["dataset_id"] != store.dataset_id:
                raise ValueError(f"store belongs to {store.dataset_id!r}, results to "
                                 f"{env['dataset']['dataset_id']!r}")
        baseline = rescore_extraction(baseline, store, rescore_config)[0]
        candidate = rescore_extraction(candidate, store, rescore_config)[0]
    taxonomies = unsupported = None
    filenames: dict[str, str] = {}
    for ds in (cand_ds, dataset):
        if ds is not None:
            filenames.update({d: doc.filename for d, doc in ds.documents.items()})
    if baseline["component"] == "classification" and dataset is not None:
        taxonomies = (sorted(dataset.labels), sorted(cand_ds.labels))
        unsupported = dataset.unsupported_label
    return ecmp.compare(baseline, candidate, settings, taxonomies=taxonomies,
                        unsupported=unsupported, filenames=filenames)


def evaluate_classification(dataset: dataset_spec.Dataset, batch: Path,
                            cohort: str | None = None) -> tuple[dict, dict]:
    records, sources = ec.build_records(dataset, batch, cohort)
    env = er.envelope("classification", dataset.fingerprints(),
                      ec.configuration(sources, cohort), sources, records)
    return env, classification_metrics(env, dataset)


def classification_metrics(env: dict, dataset: dataset_spec.Dataset) -> dict:
    labels = sorted(dataset.labels)
    return {"result_run_id": env["run_id"], "component": "classification",
            "raw": ec.metrics(env["records"], labels, dataset.unsupported_label, "raw"),
            "effective": ec.metrics(env["records"], labels, dataset.unsupported_label,
                                    "effective")}


def evaluate_ocr(dataset: dataset_spec.Dataset, batch_id: str, cohort: str | None = None,
                 critical_fields: tuple[str, ...] | None = None,
                 rules: dict | None = None) -> tuple[dict, dict]:
    records, sources = eo.build_records(dataset, batch_id, cohort, critical_fields, rules)
    env = er.envelope("ocr", dataset.fingerprints(),
                      eo.configuration(sources, cohort, critical_fields, rules), sources,
                      records)
    return env, {"result_run_id": env["run_id"], "component": "ocr",
                 **eo.metrics(records)}


def write_outputs(out: Path, env: dict, metrics: dict) -> None:
    for name in ("results.json", "metrics.json"):
        if (out / name).exists():
            raise FileExistsError(f"refusing to overwrite {out / name}")
    er.write(env, out / "results.json")
    (out / "metrics.json").write_text(
        json.dumps(metrics, ensure_ascii=False, indent=1, sort_keys=True) + "\n",
        encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("extraction")
    p.add_argument("dataset", type=Path)
    p.add_argument("--batches", nargs="+", required=True)
    p.add_argument("--experiment")
    p.add_argument("--cohort")
    p.add_argument("--scope", choices=("extraction_only", "full_document"),
                   default="extraction_only")
    p.add_argument("--config", type=Path)
    p.add_argument("--batches-dir", type=Path,
                   help="folder of the batches (default <dataset>/runs/batches); e.g. "
                        "<dataset>/runs/e2e_batches for end-to-end runs")
    p.add_argument("--out", type=Path, required=True)
    p = sub.add_parser("classification")
    p.add_argument("dataset", type=Path)
    p.add_argument("--batch", required=True)
    p.add_argument("--cohort")
    p.add_argument("--out", type=Path, required=True)
    p = sub.add_parser("ocr")
    p.add_argument("dataset", type=Path)
    p.add_argument("--batch", required=True)
    p.add_argument("--cohort")
    p.add_argument("--critical-fields", nargs="+")
    p.add_argument("--rules", type=Path,
                   help="JSON OCR rules (reliability_rule, model_char_limit, "
                        "critical_patterns); default: the German administrative rules")
    p.add_argument("--out", type=Path, required=True)
    p = sub.add_parser("e2e-summary",
                       help="processing metrics of an end-to-end run (no requests)")
    p.add_argument("run", type=Path)
    p.add_argument("--out", type=Path, required=True)
    p = sub.add_parser("metrics")
    p.add_argument("results", type=Path)
    p.add_argument("--dataset", type=Path,
                   help="needed for classification results and store layers")
    p.add_argument("--config", type=Path)
    p = sub.add_parser("rescore")
    p.add_argument("results", type=Path)
    p.add_argument("--dataset", type=Path, required=True)
    p.add_argument("--config", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    p = sub.add_parser("review-queue")
    p.add_argument("results", type=Path, nargs="+")
    p.add_argument("--dataset", type=Path, required=True)
    p.add_argument("--config", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    p = sub.add_parser("review-apply")
    p.add_argument("decisions", type=Path)
    p.add_argument("--queue", type=Path, required=True)
    p.add_argument("--dataset", type=Path, required=True)
    p.add_argument("--config", type=Path, required=True)
    p = sub.add_parser("compare")
    p.add_argument("baseline", type=Path)
    p.add_argument("candidate", type=Path)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--settings", type=Path)
    p.add_argument("--dataset", type=Path)
    p.add_argument("--candidate-dataset", type=Path)
    p.add_argument("--rescore-config", type=Path)
    args = parser.parse_args(argv)

    if args.command == "compare":
        dataset = dataset_spec.load(args.dataset) if args.dataset else None
        cand_ds = (dataset_spec.load(args.candidate_dataset) if args.candidate_dataset
                   else None)
        art = compare_results(er.read(args.baseline), er.read(args.candidate),
                              load_config(args.settings), dataset, cand_ds,
                              load_config(args.rescore_config) if args.rescore_config
                              else None)
        ecmp.write(art, args.out)
        print(f"{art['comparison_id']}: {art['status']} -> {args.out}")
        for msg in art["compatibility"]["incompatibilities"]:
            print(f"refused: {msg}", file=sys.stderr)
        return 2 if art["status"] == "refused" else 0

    if args.command in ("rescore", "review-queue", "review-apply"):
        config = load_config(args.config)
        store = open_store(args.dataset.resolve(), config)
        if store is None:
            parser.error("the config names no assessment store")
        if args.command == "rescore":
            env, result = rescore_extraction(er.read(args.results), store, config)
            write_outputs(args.out, env, result)
            print(f"{env['run_id']}: rescored -> {args.out}")
        elif args.command == "review-queue":
            queue = ev.build_queue([er.read(p) for p in args.results], store)
            ev.write_queue(queue, args.out)
            print(f"{queue['summary']['items']} items, {queue['summary']['slots']} slots "
                  f"-> {args.out}")
        else:
            queue = json.loads(args.queue.read_text(encoding="utf-8"))
            report = ev.apply_decisions(store, ev.read_decisions(args.decisions), queue)
            json.dump(report, sys.stdout, ensure_ascii=False, indent=1, sort_keys=True)
            print()
            return 1 if report["by_result"].get("error") else 0
        return 0

    if args.command == "e2e-summary":
        import eval_e2e
        if args.out.exists():
            raise FileExistsError(f"refusing to overwrite {args.out}")
        args.out.write_text(json.dumps(eval_e2e.summarise(args.run), ensure_ascii=False,
                                       indent=1, sort_keys=True) + "\n", encoding="utf-8")
        print(f"end-to-end summary -> {args.out}")
        return 0

    if args.command == "metrics":
        env = er.read(args.results)
        if env["component"] == "extraction":
            config = load_config(args.config)
            store = (open_store(args.dataset.resolve(), config)
                     if args.dataset and config.get("store") else None)
            result = extraction_metrics(env, config, store)
        elif env["component"] == "classification":
            if not args.dataset:
                parser.error("--dataset is required for classification results")
            result = classification_metrics(env, dataset_spec.load(args.dataset))
        else:
            result = {"result_run_id": env["run_id"], **eo.metrics(env["records"])}
        json.dump(result, sys.stdout, ensure_ascii=False, indent=1, sort_keys=True)
        print()
        return 0

    dataset = dataset_spec.load(args.dataset)
    mode = {"extraction": "extractor", "classification": "classifier", "ocr": "ocr"}
    errors = [d for d in dataset_spec.validate(dataset, mode[args.command], args.cohort)
              if d.level == "error"]
    if errors:
        for d in errors:
            print(d, file=sys.stderr)
        return 1
    if args.command == "extraction":
        env, result = evaluate_extraction(dataset, args.batches, experiment=args.experiment,
                                          cohort=args.cohort, scope=args.scope,
                                          config=load_config(args.config),
                                          batches_dir=args.batches_dir)
    elif args.command == "classification":
        batch = Path(args.batch)
        if not (batch / "plan.json").is_file():
            batch = dataset.root / "runs" / "classifier_batches" / args.batch
        env, result = evaluate_classification(dataset, batch, args.cohort)
    else:
        fields = tuple(args.critical_fields) if args.critical_fields else None
        rules = load_config(args.rules) if args.rules else None
        env, result = evaluate_ocr(dataset, args.batch, args.cohort, fields, rules)
    write_outputs(args.out, env, result)
    print(f"{env['run_id']}: {len(env['records'])} records -> {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
