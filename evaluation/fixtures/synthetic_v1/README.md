# synthetic_v1

Synthetic evaluation dataset with invented content only (no real documents or
personal data). Used by the offline tests of `evaluation/pilot/dataset_spec.py`
to show that a dataset with other document IDs, labels, fields, folder and
column names validates without code changes. After editing any file, run
`python evaluation/pilot/dataset_spec.py lock evaluation/fixtures/synthetic_v1`.
