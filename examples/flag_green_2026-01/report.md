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
- **builder**: ok. 5 steps, 28,332 tokens; mapping agrees, 147 of 147 cells exact; result EV-d65f24300320
- **checker**: ok. 3 steps, 16,168 tokens; mapping agrees, 147 of 147 cells exact; result EV-2327effc99a6
- **audit**: ok. 7 probes, 1 objection(s) as notes, 6 steps, 37,008 tokens

## Flags and notes

- **flag** `null_payment_type`: 5,378 rows with no payment type and positive gross hold 17.61% of gross; reported as their own row. Action: Treat the payment split as incomplete by this share; these trips are not assigned to any type.
- **note** `roles_not_named`: Code has no usable column for pickup_at (no column by name), dropoff_at (no column by name); the builder and the checker will each map them from the data.
- **note** `roles_mapped_by_agents`: Code had no usable column for pickup_at, dropoff_at. Both agents independently mapped pickup_at = lpep_pickup_datetime, dropoff_at = lpep_dropoff_datetime, giving the same value on every row; code then ran every check on that choice, including the rules that confirm it.
- **note** `layout`: Not the layout the thresholds were calibrated on (yellow); every check still ran on it.
- **note** `out_of_period_rows`: 22 rows (0.055%) have pickups outside 2026-01 and are excluded.
- **note** `reversals_netted`: 120 negative rows (0.30%) worth -1,389.55 are netted inside their cells.

## Checks run

Every rule in the contract, run by code on this file (20 rules). Thresholds and the numbers behind them are in the contract.

| rule | what it checks | measured | result |
|---|---|---:|---|
| `period_not_dominant` | No single month dominates | 0.9995 | pass |
| `out_of_period_rows` | Rows outside the period | 0.0005463 | note |
| `null_pickup` | Null pickup times | 0.0 | pass |
| `null_amounts` | Null fare or gross | 0.0 | pass |
| `codes_undocumented` | Payment codes outside the dictionary | 0.0 | pass |
| `one_code_dominates` | One payment code holds almost every row | 0.6512 | pass |
| `fare_share_of_gross` | Fare as a share of gross, file-wide | 0.6617 | pass |
| `fare_scale` | Fares are in dollars | 12.8 | pass |
| `gross_below_fare` | Gross at least fare | 0.9992 | pass |
| `pickup_after_dropoff` | Pickup comes before dropoff | 1.0 | pass |
| `trip_duration` | Rows last as long as taxi trips | 12.88 | pass |
| `positive_totals` | Most trips are charged | 0.9956 | pass |
| `null_payment_type` | Null payment type holds money | 0.1761 | flag |
| `zero_row_days` | Days in the period with no trips | no rows | pass |
| `implausible_trip_amount` | A single trip costs more than any metered trip can | no rows | pass |
| `cash_with_tips` | Cash rows carrying card tips | 0.0 | pass |
| `card_tip_rate_low` | Card rows rarely tipped | 0.9069 | pass |
| `duplicate_rows` | Exact duplicate rows | 0.0 | pass |
| `repeated_trips` | The same trip, repeated with only other columns differing | 0.0 | pass |
| `reversals_netted` | Reversals netted | 0.002981 | note |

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

7 probes; objections are notes and do not change the verdict.
Probes (evidence): EV-f57c0d2da586, EV-ed70a4ea9d6f, EV-20d8aa06380b, EV-197b1061c592, EV-371dfe296734, EV-aa7263788f2a, EV-d13f47e12ba3.

- The null payment_type group (5,414 rows in period) has 1,144 rows with tip>0, avg total ~31.7, and no RatecodeID or congestion_surcharge. Looks like card trips with a missing code or a different record format. Kept per contract, but the null group may be misleading. (evidence EV-aa7263788f2a, EV-d13f47e12ba3)

## Run details

- models: builder = deepseek/deepseek-v4.1-flash-1017 @ tenstorrent/fp8; checker = anthropic/claude-haiku-5.5 @ claude-on-aws
- builder: submitted, 5 steps, 28,332 tokens
- checker: submitted, 3 steps, 16,168 tokens
- contract sha256 `77e412be48ef1e68a1526c63b5f708e38557870b9d44318b8c0ae52bda93fb30`
- file sha256 `b0b188cd9ded91a9dfc931d9250aaca09fe388355d87802422707c6fc14762e0`
- answer_sha `c1207718d12e16312952e7e7a47660df9592c97ed8c98310bdde9753903d1d8f`
- trace head `51b4ca1121790abeb4ac9edd42dbb42abc07278c8831f456562b27ada2f29f76` (`trace.jsonl`; evidence in `evidence/`)
- 60.0 s
