# A.A.I. fund library

A free, scheduled library of fund holdings, costs and tax inputs built from SEC filings. Work in progress.

- Design: `docs/design.md`. Plan: `docs/plan.md`.
- Tests: `python -m venv .venv && .venv/bin/pip install -r requirements.txt -r requirements-dev.txt && .venv/bin/python -m pytest`
- Source check: `SEC_USER_AGENT` is a tool name plus a contact email (stored as a repo secret); `python -m pipeline.probe` (also the `probe` GitHub workflow).
