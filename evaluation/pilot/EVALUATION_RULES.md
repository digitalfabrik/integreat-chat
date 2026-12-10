# Bescheid-Check evaluation rules

## Scope

- Expected answers describe a specific document.
- Only annotated fields are evaluated.
- An omitted reference field is not evaluated.
- A null reference value means that no value is expected.
- Expected answers must be checked against the original document.
- Expected answers must not be changed merely to match a system response.

## Classification

- Compare the expected and returned type identifiers exactly.
- Report the confusion matrix, per-class counts, precision, recall,
  F1, macro-F1, accuracy and error rate.
- Report the number of documents. Pilot scores do not establish
  quality across all supported types.

## Extraction

- Correct: the returned value matches the reference or a verified equivalent.
- Missing: an expected value was not returned.
- Incorrect: a returned value is wrong.
- Extra: a value was returned where the reference expects none.
- Unreviewed: a possible semantic match has not been confirmed.

## Matching

- Normalize whitespace in strings.
- For deadline_date, accept ISO, DD.MM.YYYY and DD/MM/YYYY formats.
- False and zero are values, not missing information.
- Match list items one-to-one; item order does not matter.
- Duplicate items cannot reuse the same reference match.
- New unmatched free-text phrases and list paraphrases require review.
- Manual decisions are bound to the reviewed expected and actual values.
- Explicitly approved alternatives apply only to the unchanged reference.
- List-item approvals are bound to values, not reused positional indexes.

## Metrics and coverage

- Exclude unreviewed fields from scored-field metrics.
- Always report evaluated fields, reference fields and coverage.
- Correctly absent values count towards field accuracy, not positive TP.
- An incorrect non-empty value contributes both FP and FN.
- Report list-item metrics separately from whole-field metrics.
- Undefined metrics are shown as nan.
- Processing failures must be reported separately from evaluated answers.

## Result retention

- Keep original responses and expected answers.
- Keep manual review decisions separately.
- Save reports and test logs.
- Archive a snapshot before changing evaluation code or reference data.
- The current snapshot does not reconstruct historical model settings.

## Annotation conventions (final, 2026-11-28)

- Scope is the production input: PDF pages 1-10 (`BESCHEID_MAX_PDF_PAGES`).
- Standard leaflets: include duties and warnings only when they apply to
  the recipient.
- "unverzüglich", "sofort" and "umgehend" tied to a required action are
  deadline expressions; keep them in deadline_text, deadline_date stays null.
- Appeal deadlines belong in deadline_text with their relation to the remedy.
- Conditional references to a legal remedy are kept verbatim where they
  occur; a conditional mention alone does not put the remedy into
  legal_procedure.
- "bis zur Zustellung der Entscheidung" is a relative deadline when it limits
  an action of the recipient, not when it only describes validity.
- consequences: explicit, applicable consequences from the operative part and
  from the reasoning, verbatim, conditions kept.
- Checkboxes: `[x]`, `[ ]`, `[?]` in verified texts; references use checked
  options only.
- Redactions `[REDACTED]` (real redactions only, not margin bars), unreadable
  print `[UNREADABLE]`, readable handwriting `[HANDWRITTEN: ...]`.
  Handwriting is a field value only when it fills a printed form field.
- Field status: present, absent or undeterminable. Missing, cut-off,
  unreadable or unread parts (including pages beyond 10 that were not
  annotated) make an empty field undeterminable, not absent.
- Classification corrections are recorded as proposals with page evidence
  and never applied without human approval.

## Scoring exclusions

- A reference may carry `scoring_exclusions`:
  - `not_evaluated`: {field: reason} for undeterminable fields. They are not
    scored in any mode and are not treated as null or absent.
  - `extractor_only`: {field: {"items": [indexes], "reason": ...}} for values
    outside the effective extractor input (20,000 characters). They are
    dropped only with `--extraction-only` and kept for end-to-end scoring.
- The report lists every exclusion.
- Approved references are never changed silently; a reference affected by
  a later convention is flagged for review.

## Experiments

- A: full production pipeline.
- B1: verified text + verified document type.
- B2: the same verified text + classifier-predicted type.
- B-OCR: raw OCR text + verified document type.
- Results are compared only within one prompt hash and input hash.

## Reference decisions (2026-11-29)

- Evaluation unit for list fields: the independently verifiable fact, not
  the sentence. Dependent statements (conditions, exceptions, "Dies gilt
  auch …", a ban with its duration) stay in one item.
- Background facts (the judgment a decision rests on, date of legal force)
  are not consequences.
- legal_procedure: the procedure the letter is issued in, in the document's
  wording, plus an explicitly identified remedy (Rechtsbehelfsbelehrung or a
  stated Klagefrist). Application types, instruction types and completed
  court cases are not added. "Asylverfahren" and "Anerkennungsverfahren"
  are variants only where the document prints both
  (`legal_procedure_variants_proposed`, with page evidence).
- topic: judged against its definition ("a short description of the
  administrative topic supported by the document"); decision outcomes or the
  country are not required.
- Incomplete documents: all verifiable facts are kept; cut-off portions are
  not in the reference.
- Deadlines: equivalent immediate expressions ("unverzüglich", "sofort",
  "umgehend", English "immediately") count. Each deadline sentence is
  labelled `mandatory_duty` or `optional_right` in `deadline_kinds`.
- OCR misspellings are never reference spellings. A response that copies an
  OCR error is scored as semantically equivalent where the meaning is
  unchanged, and recorded as an OCR transcription error.
- Redacted content is neither known nor absent: a response without the
  redacted value can match; a response that supplies it is `uncertain`.
- A document whose type is unresolved (E2_006) is not used as B1 input until
  its type is verified.

## Known scoring limitations

- List items match one-to-one by text or reviewed pair; there is no
  item-level partial credit. A response that groups two reference facts in
  one item, or splits one, yields unmatched items unless reviewed.
- A response that reproduces a cut-off fragment of an incomplete document
  counts as an unmatched (extra) item unless reviewed.
- `scoring_exclusions.extractor_only` can drop list items only in
  extraction-only scoring; `not_evaluated` drops whole fields in all modes.
  There is no all-mode exclusion of a single list item.

## Reproducibility

- Run metadata records the commit, `production_code_dirty` and
  `production_diff_sha256` (`git diff HEAD -- integreat_chat | sha256sum`).
  Batches refuse to resume when any of these, the prompt, schema, model or
  an input hash changed.

## Open for later review

- Mixed scalar fields (2026-11-29): when a scalar field (deadline_text,
  legal_procedure) combines content inside and outside the extractor input
  (e.g. E2_005 page 11), the reference keeps the full-document value and the
  annotation records the input-scope value in `extractor_input_scope`. The
  comparator cannot exclude part of a scalar field, so an extractor-only
  response matching the input-scope value is scored partial unless a review
  bound to that response records the decision.

- List splitting (2026-11-29): the comparator matches list items one-to-one,
  and reviewed `matches` are one-to-one pairs. A response that splits one
  reference fact into several items, or joins several facts into one, leaves
  unmatched items (FP/FN) even when the meaning is equivalent. Current
  practice: references are written as independently verifiable fact units
  (G2, e.g. E2_003 requested_documents) and equivalent splits are judged in
  review. `matching.py` is unchanged; one-to-many matching is not supported.

## B1 scoring readiness (2026-11-29)

Automatic (no manual step):
- Undeterminable fields (`not_evaluated`) and list items outside the
  extractor input (`extractor_only`): dropped before scoring.
- Exact matches after whitespace normalisation and one final sentence
  period; booleans and dates (ISO, DD.MM.YYYY, DD/MM/YYYY).
- Lists whose returned items all match reference items exactly: correct or
  partial, with item TP/FP/FN.
- A response item equal to the visible part of a cut-off item (E2_016).
- Reviews bound to exact expected and actual values; stale reviews (bound
  to a changed reference) are ignored automatically.

Manual, response-specific review (reported as "unreviewed", excluded from
field metrics and list-item metrics, shown as reduced coverage):
- Any free-text difference (paraphrase, ellipsis or "[...]" joins, wording
  variants such as Asylverfahren/Anerkennungsverfahren that are not yet
  bound in a review).
- Mixed scalar fields with content outside the extractor input
  (E2_005, E2_007, E2_011, E2_013: required_action, deadline_text,
  legal_procedure): judge against `extractor_input_scope` in the annotation.
- Lists with any unmatched returned item: paraphrased items, split or joined
  facts, an item omitting redacted content (E2_015), OCR spellings.
- Scored automatically but needing interpretation: booleans such as
  deadline_detected where the reference counts a leaflet deadline
  (conventions 1-2, "umgehend") that the model does not return (E2_017,
  E2_008). Correction 2026-11-29: the production prompt's leaflet
  instruction covers consequences only ("Do not turn general information,
  such as an information leaflet ..., into a personal outcome"); it says
  nothing about leaflet deadlines, and its deadline definition does not
  mention immediate expressions. Leaflet deadlines are therefore a
  convention/prompt-definition gap, not a direct leaflet instruction.

Metrics must always be reported with coverage (evaluated / reference
fields) and the number of unreviewed fields; final metrics are reported
only after the unreviewed fields have been reviewed.
