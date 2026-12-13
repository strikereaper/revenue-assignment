# Revenue by payment type and day, or a refusal

You give it one NYC TLC trip file (parquet). It gives back revenue for each pickup day and payment type, with the evidence behind it. If it can't, it says why.

There are two LLM agents: a **builder** that makes the table, and a **checker** that makes its own table without seeing the builder's work. Code also computes the table itself with fixed SQL. The answer ships only if the builder's table matches code's to the cent. If the file has a column the question needs but under a name code doesn't know, both agents look at the data and pick the column. Code uses it only if they pick the same values and the checks on that column pass. How the work is split, and what the checker can't catch: [NOTE.md](NOTE.md).

## Run it

You need [uv](https://docs.astral.sh/uv/) (it installs Python if needed) and an [OpenRouter](https://openrouter.ai) API key. Any account with a few cents of credit is enough: a run costs under 2 cents. Without a key, the tests and code's own checks still run (see "No key?" below).

```bash
git clone <this repo> && cd revenue-assignment
uv sync
echo "OPENROUTER_API_KEY=sk-or-..." > .env

mkdir -p data
curl -o data/yellow_tripdata_2026-01.parquet \
  https://d37ci6vzurychx.cloudfront.net/trip-data/yellow_tripdata_2026-01.parquet

uv run python run.py data/yellow_tripdata_2026-01.parquet
```

Any month or type works; just change the file name (`green_tripdata_…`, `fhvhv_tripdata_…`). It was built and tuned on yellow taxi files only. Other files go through the same steps and the same checks.

- **Time and cost:** a yellow month (3.7M rows) takes 1–3 minutes, up to about 1.5 GB of RAM, and under 2 US cents of model calls. FHVHV (21M rows) and yellow 2009–2010 (15M rows) need about 4–5.5 GB.
- If code alone can tell the file is wrong (say, one payment code on every row), it refuses before calling any model.
- If a column the question needs isn't there under a known name, both agents look for it first (see assumption 7).

| Exit code | Meaning |
|---|---|
| 0 | `PASS`: numbers proven, only notes |
| 10 | `FLAG`: numbers proven, but some cells need care; the report says which and what to do |
| 20 | `REFUSED_FAILED` (the answer may be in the file but we couldn't prove it) or `REFUSED_ABSENT` (it isn't in the file) |
| 2 | setup problem (no key, or the same model for both agents); nothing ran |

**No key?** Run code's checks and table on their own: `uv run python -m harness.checks FILE --table`. **Tests:** `uv run pytest -q` runs 105 tests in about 3 s with no network. Tests on the real files are skipped if you haven't downloaded them.

## What a run writes: `runs/<UTC time>-<file sha>/`

| File | What's in it |
|---|---|
| `report.md` | The verdict and what it means, totals, one line per stage on why, flags and notes, which column each agent used, what was excluded, the definition, the audit, models and hashes |
| `output.csv` | Only when numbers ship. One row per pickup day and payment type: `payment_type_label, trips, fare_revenue, gross, reversals, reversed`, and `withheld_by` if a rule blanked a cell |
| `evidence/EV-*.json` | Every query an agent ran: the SQL, the result and its hash. Every shipped number comes from one of these |
| `trace.jsonl` | Every stage, model call and tool call, each line hashed with the one before. Check it with `uv run python -m harness.trace runs/<id>` |
| `run.json` | The same as data: verdict, counts, columns, agent attempts, findings, `answer_sha` (the same file always gives the same hash) |

## Examples

Three real runs are in [`examples/`](examples/):

| Folder | File | Verdict | What happened |
|---|---|---|---|
| [`pass_yellow_2026-01`](examples/pass_yellow_2026-01/report.md) | yellow, Jan 2026, 3.7M rows (what it was built on) | **PASS**, exit 0, 72 s | Builder (8 steps) and checker (3 steps) picked the same columns as code and matched all 155 cells to the cent. The audit ran 8 probes and raised no objections |
| [`flag_green_2026-01`](examples/flag_green_2026-01/report.md) | green, Jan 2026 (a type it wasn't built on) | **FLAG**, exit 10, 52 s | Green's time columns (`lpep_*`) aren't names the contract knows, so both agents found them; that's a note. Both matched all 147 cells. Flagged because 17.6% of the money has no payment type |
| [`refused_fhvhv_2026-01`](examples/refused_fhvhv_2026-01/report.md) | high-volume for-hire, Jan 2026, 21M rows | **REFUSED_ABSENT**, exit 20, 32 s | No column is named for payment type, fare or total. Both agents looked at the data on their own and said these are for-hire trips (Uber, Lyft) with no payment type or meter fare |

In the PASS and FLAG runs, `report.md` ("Why") shows what the answer was accepted on:
- the evidence IDs of the builder's and checker's result queries (in `evidence/`);
- the columns code, builder and checker each used;
- "155 of 155 cells exact" (147 for green).

Run the same file twice and you get the same `answer_sha`.

## What "revenue" means here

**Revenue = sum of `fare_amount`**, the meter fare for time and distance. That's what the cab earns. **Gross = sum of `total_amount`**, what the passenger paid, is shown next to it.

- **Why not total minus fees?** On 29% of yellow rows (Flex Fare, code 0) the fee columns are empty and the money is all in the total. Total minus fees would count $3.8M of fees as revenue. Vendor 1 also puts congestion fees in `extra`. `fare_amount` means the same for every vendor and has no pass-through charges in it.
- **Tips, tolls and taxes are left out.** Tips go to the driver and are only recorded for card payments. Tolls and taxes are passed on to someone else.
- **Refunds are netted, not dropped.** 99.94% of negative rows have a matching positive row. Dropping them would overstate gross by $1.21M in January 2026.
- **Day = pickup date** as recorded (local time). **Period = the month with the most pickups.** Rows outside it are left out and counted.
- **A missing payment type gets its own row.** We never guess it. Codes outside 0–6 also get their own rows.

## Verdicts and the rules behind them

All 20 rules and their thresholds are in [`contract/revenue.toml`](contract/revenue.toml), each with a comment giving the numbers it was set from. Only code runs the rules; the agents never see them. You can change a threshold without touching code. A **flag** has to say which cells and what the reader should do; otherwise it's a note. Notes never change the verdict.

| Verdict | When | Examples |
|---|---|---|
| PASS | Builder matches code to the cent, checker agrees, nothing flagged | yellow 2011, 2020-04, 2023, 2024-03, 2026-01, 2026-02 |
| FLAG | Proven, but some cells need care | the agents had to convert values (text dates or text payment labels, yellow 2009 and 2010); no tip column, so nothing confirms the payment codes; 1–50% of trips end before they start (clock errors, yellow 2009); trips over $5,000 (yellow 2015, 2019, 2025-06); payment type missing on 5–50% of the money (green 2026-01); a day with no trips; the month in the file name isn't the data's month; the checker disagrees on some cells |
| REFUSED_FAILED | Couldn't prove it | rows that aren't taxi trips (median trip under 2 or over 60 minutes); a file copied into itself (over 30% of rows repeated); most trips not charged; two columns that could be the same thing, or agents that pick different columns; most trips ending before they start (time columns swapped); one payment code on over 95% of rows; fare outside 50–95% of the total; median fare outside $2–$100 (money stored in cents or thousands); payment type missing on over half the money; builder still wrong after one retry |
| REFUSED_ABSENT | Not in this file | a column the question needs has no known name and neither agent finds it in the data (FHV, FHVHV; retail, stock or sensor data, even with taxi column names) |

The thresholds were set from yellow files only (2009–2026), and the contract's comments show the numbers they came from. On every yellow month we measured, each rule is far from its threshold. The rules are there to catch a file that's broken, mislabelled, or not taxi trips at all.

## Assumptions (where the brief doesn't say)

1. The period is the month with the most pickups, not the month in the file name. If they differ, the run is flagged.
2. Built for yellow. A different file isn't flagged just for being different. The report notes it isn't the yellow layout, and it's flagged or refused only if a rule finds a problem.
3. Codes 3–6 (no charge, dispute, unknown, voided) keep their own rows; the reader decides what to do with them.
4. Every amount is rounded to the cent before adding, so all three tables add the same whole numbers.
5. We never guess a payment type. Tips are only used to doubt a label (cash with a tip, card without one). With no tip column we can't confirm the payment codes, so the run is flagged.
6. Times are NYC local time as recorded; we don't convert them. If the agents have to convert epoch numbers or times with a zone, they convert to NYC time. The engine runs in UTC so the result doesn't depend on the machine.
7. Columns are matched by name first. If a column the question needs has no known name, or its values are in another form (text dates, text payment labels), both agents find it on their own and write a SQL conversion if needed. Code uses it only if both give the same value on every row and the rules that check that column pass. A column that was just renamed is a note. A conversion is a flag, because if both agents made the same mistake, every comparison would still agree.
8. Each row has to be one metered NYC taxi trip. Anything else is refused, even with taxi column names and believable values.

## What I chose not to build

- **A framework.** The flow is a straight line with one retry per agent, so the loop is about 75 lines we wrote and can read.
- **`calc` and `sample` tools, SQL parsing, figuring out why an agent got it wrong, `--replay`.** Matching code's table to the cent already proves *what* was computed. These would mostly explain *how*.
- **Running builder and checker at the same time.** Doing them one after the other is simpler and costs about 30 s.
- **A time or token budget for the whole run.** It's already bounded: at most 5 agent runs (2 builder, 2 checker, 1 audit), each capped at 15 steps (8 for the audit), 150k tokens, and 60 s per query.

## Another kind of file

The engine in `harness/` doesn't know anything about taxis. Everything taxi-specific is in the contract, and `uv run python run.py FILE --contract other.toml` runs a different one. For a new kind of data you write a new contract (the question, what a row must be, column meanings and known names, codes, the definition, the output, the rules) and tune its rules on real files with `python -m harness.checks FILE --contract other.toml`; the engine doesn't change. What the engine still assumes: three column types (timestamp, code, money), output columns that are dates or codes, and one month per file. The taxi contract still refuses anything that isn't taxi trips.

## Settings

| Variable | Default |
|---|---|
| `OPENROUTER_API_KEY` | required (environment or `.env`) |
| `BUILDER_MODEL` / `BUILDER_PROVIDER` | `deepseek/deepseek-v4.1-flash-1017` / `tenstorrent/fp8` |
| `CHECKER_MODEL` / `CHECKER_PROVIDER` | `anthropic/claude-haiku-5.5` / `claude-on-aws` |

Each agent is pinned to one provider with no fallback, at temperature 0. The two models have to be different.

## What's in the repo

```
run.py                  the one command
contract/revenue.toml   the taxi contract: question, columns, codes, definition, output, 20 rules
harness/                the engine (no taxi knowledge): controller, screen, data and SQL guard, checks, agents, loop, trace, report
tests/                  105 tests; fake models, no network
examples/               three real runs
scripts/calibrate.py    measures rule values across real files; used to set the thresholds
NOTE.md                 how the agents split the work, and what the checker can't catch
```
