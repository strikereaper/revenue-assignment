"""Revenue by payment type and day from one TLC trip parquet file, or a refusal.

    uv run python run.py data/yellow_tripdata_2026-01.parquet

Exit codes: 0 PASS, 10 FLAG, 20 REFUSED, 2 startup error. Output in runs/<run_id>/.
"""

import sys

from harness.controller import main

if __name__ == "__main__":
    sys.exit(main())
