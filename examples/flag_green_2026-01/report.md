# FLAG

The numbers are proven, but some cells need care before use: see Flags.

File `green_tripdata_2026-01.parquet`, period 2026-01. Question: Revenue by payment type and day

## Answer

Full table: `output.csv`, 147 rows (pickup date × payment type). Totals for the period:

| payment type | trips | fare revenue | gross | reversals | reversed |
|---|---:|---:|---:|---:|---:|
| (no payment type) | 5,414 | 53,294.78 | 171,710.28 | 0 | 0.00 |
| 1 Credit card | 26,211 | 444,026.36 | 631,206.54 | 3 | -14.40 |
| 2 Cash | 8,294 | 145,509.34 | 169,175.56 | 1 | -1.50 |
| 3 No charge | 237 | 1,158.00 | 1,448.13 | 82 | -869.60 |
| 4 Dispute | 94 | 245.20 | 282.95 | 34 | -504.05 |

## Why

Each agent's result is the evidence ID of its own SQL query, stored in `evidence/<id>.json` (query, columns, rows, result hash). Code re-ran each query, got the same hash, and compared the table with its own recompute cell by cell, in integer cents.

- **screen**: ok. payment_type=payment_type fare=fare_amount gross=total_amount tip=tip_amount; for the agents: pickup_at, dropoff_at
- **load**: ok. 40,272 rows, sha b0b188cd, engine locked
- **agents map**: ok. pickup_at = lpep_pickup_datetime, dropoff_at = lpep_dropoff_datetime
- **checks**: ok. period 2026-01, 40,250 rows in scope, 22 excluded, 147 cells recomputed, 1 flag, 5 note
- **builder**: ok. 5 steps, 23,049 tokens; mapping agrees, 147 of 147 cells exact; result EV-a9a302199ad5
- **checker**: ok. 3 steps, 16,727 tokens; mapping agrees, 147 of 147 cells exact; result EV-2327effc99a6
- **audit**: ok. 6 probes, 0 objection(s) as notes, 6 steps, 39,834 tokens

## Flags and notes

- **flag** `null_payment_type`: 5,378 rows with no payment type and positive gross hold 17.61% of gross; reported as their own row. Action: Treat the payment split as incomplete by this share; these trips are not assigned to any type.
- **note** `roles_not_named`: Code has no usable column for pickup_at (no column by name), dropoff_at (no column by name); the builder and the checker will each map them from the data.
- **note** `roles_mapped_by_agents`: Code had no usable column for pickup_at, dropoff_at. Both agents independently mapped pickup_at = lpep_pickup_datetime, dropoff_at = lpep_dropoff_datetime, giving the same value on every row; code then ran every check on that choice, including the rules that confirm it.
- **note** `layout`: Not the layout the thresholds were calibrated on (yellow); every check still ran on it.
- **note** `out_of_period_rows`: 22 rows (0.055%) have pickups outside 2026-01 and are excluded.
- **note** `reversals_netted`: 120 negative rows (0.30%) worth -1,389.55 are netted inside their cells.

## Column mapping

| role | code | builder | checker |
|---|---|---|---|
| pickup_at | lpep_pickup_datetime | lpep_pickup_datetime | lpep_pickup_datetime |
| payment_type | payment_type | payment_type | payment_type |
| fare | fare_amount | fare_amount | fare_amount |
| gross | total_amount | total_amount | total_amount |
| tip | tip_amount | tip_amount | tip_amount |
| dropoff_at | lpep_dropoff_datetime | lpep_dropoff_datetime | lpep_dropoff_datetime |

## Exclusions

40,272 rows in the file = 40,250 in scope + 22 outside 2026-01 (or no pickup_at) + 0 with a required amount null. Each part is counted separately; code checks they add up, and that the cells sum to the totals.

## Definition

1. Query only the table v. Find for yourself which column of v plays each role; cite the evidence.
2. Money: wrap every amount in to_cents(...) before summing. All money outputs are integer cents.
3. Period: 2026-01. Include only rows whose `lpep_pickup_datetime` is in [2026-01-01 00:00:00, 2026-02-01 00:00:00). Rows with a null `lpep_pickup_datetime` are excluded.
4. Rows whose `fare_amount` or `total_amount` is null are excluded.
5. pickup_date is the calendar date of `lpep_pickup_datetime`, as recorded (no timezone conversion).
6. Group by pickup_date and `payment_type`. A null `payment_type` is its own group. Codes not in the payment_type codes are kept as their own groups.
7. trips = number of rows in the group.
8. fare_revenue_cents = sum of to_cents(`fare_amount`). gross_cents = sum of to_cents(`total_amount`).
9. Negative amounts are reversals and stay in the sums: reversals = rows with `total_amount` < 0; reversed_cents = sum of to_cents(`total_amount`) over those rows, 0 if none.

## Audit (checker, phase 2)

6 probes; objections are notes and do not change the verdict.
Probes (evidence): EV-e3aa9f16395e, EV-a4f6979537ab, EV-26ec070f4e10, EV-22d2afed4174, EV-f8ff2a18ac6c, EV-e4bf9220b831.


## Run details

- models: builder = deepseek/deepseek-v4.1-flash-1017 @ tenstorrent/fp8; checker = anthropic/claude-haiku-5.5 @ claude-on-aws
- builder: submitted, 5 steps, 23,049 tokens
- checker: submitted, 3 steps, 16,727 tokens
- contract sha256 `feb26c619388ee04dbe00b36f1e6c1651114e3c69fd9103423cf08bdad4f8e63`
- file sha256 `b0b188cd9ded91a9dfc931d9250aaca09fe388355d87802422707c6fc14762e0`
- answer_sha `b0985683605f96f7f727b7273382b472312f41e11031f863ed6bda787036d891`
- trace head `0b1f77203bf83d2f5d02455206035c073a7ba9cc656f67e063265fd449ea52b8` (`trace.jsonl`; evidence in `evidence/`)
- 51.6 s
