# DEEPPINK desk (PAPER only)
Engine: `engine/cycle.py`, run by `.github/workflows/desk.yml` (~1 cycle/min inside each 5-min scheduled run).
State: branch `state` (ledger, tape, log, desk/live json). Page: https://sircaptainsea.github.io/DEEP/
- **Stop trading (kill switch):** add an empty file `OFF` at the repo root on `main` (stops trading and the run chain). Delete it, then Run workflow once (or wait for cron) to resume.
- **STOP ALL (sell all paper, block buys):** Actions > desk > Run workflow > `stop_all`. Undo: `resume`.
- No wallet, keys or real money. Never LIVE.
