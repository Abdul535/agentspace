"""A repeatable load test for the agentspace API: `uv run python -m loadtest <scenario>` from `apps/api`.

It starts the real API and a run worker on a database of their own, with a fake model that costs nothing
(`fake_model.py`), drives one scenario against them and prints what broke and how slow it got. See `README.md`.
"""
