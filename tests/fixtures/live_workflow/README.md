# Local report fixture

Options are supplied as a JSON string. The separator defaults to a comma.
Reports currently have columns name and score.

Regression: `python3 -B -m unittest -v`.
All 30 replay seeds (0 through 29): `python3 -B replay.py --all`.
Single seeded replay: `python3 -B replay.py SEED`.
