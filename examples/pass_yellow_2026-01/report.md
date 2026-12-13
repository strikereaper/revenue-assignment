# PASS

The numbers are proven: the builder's table equals a fixed-code recompute to the cent, and an independent checker agrees.

File `yellow_tripdata_2026-01.parquet`, period 2026-01. Question: Revenue by payment type and day

## Answer

Full table: `output.csv`, 155 rows (pickup date × payment type). Totals for the period:

| payment type | trips | fare revenue | gross | reversals | reversed |
|---|---:|---:|---:|---:|---:|
| 0 Flex Fare | 1,088,058 | 27,614,189.66 | 34,473,806.35 | 14 | -344.24 |
| 1 Credit card | 2,249,744 | 44,002,428.03 | 66,616,181.83 | 268 | -3,178.66 |
| 2 Cash | 314,041 | 5,694,944.38 | 7,352,118.38 | 9,170 | -288,679.18 |
| 3 No charge | 16,639 | 109,283.99 | 148,566.82 | 4,492 | -130,226.97 |
| 4 Dispute | 56,400 | 72,469.22 | 95,810.31 | 26,039 | -791,155.79 |

## Why

Each agent's result is the evidence ID of its own SQL query, stored in `evidence/<id>.json` (query, columns, rows, result hash). Code re-ran each query, got the same hash, and compared the table with its own recompute cell by cell, in integer cents.

- **screen**: ok. pickup_at=tpep_pickup_datetime payment_type=payment_type fare=fare_amount gross=total_amount tip=tip_amount dropoff_at=tpep_dropoff_datetime
- **load**: ok. 3,724,889 rows, sha 8b3933fe, engine locked
- **checks**: ok. period 2026-01, 3,724,882 rows in scope, 7 excluded, 155 cells recomputed, 3 note
- **builder**: ok. 10 steps, 57,527 tokens; mapping agrees, 155 of 155 cells exact; result EV-2558a116409c
- **checker**: ok. 3 steps, 17,017 tokens; mapping agrees, 155 of 155 cells exact; result EV-7804bcb8373c
- **audit**: ok. 5 probes, 4 objection(s) as notes, 3 steps, 18,152 tokens

## Flags and notes

- **note** `layout`: Recognised layout: yellow.
- **note** `out_of_period_rows`: 7 rows (0.000%) have pickups outside 2026-01 and are excluded.
- **note** `reversals_netted`: 39,983 negative rows (1.07%) worth -1,213,584.84 are netted inside their cells.

## Checks run

Every rule in the contract, run by code on this file (20 rules). Thresholds and the numbers behind them are in the contract.

| rule | what it checks | measured | result |
|---|---|---:|---|
| `period_not_dominant` | No single month dominates | 1.0 | pass |
| `out_of_period_rows` | Rows outside the period | 1.879e-06 | note |
| `null_pickup` | Null pickup times | 0.0 | pass |
| `null_amounts` | Null fare or gross | 0.0 | pass |
| `codes_undocumented` | Payment codes outside the dictionary | 0.0 | pass |
| `one_code_dominates` | One payment code holds almost every row | 0.604 | pass |
| `fare_share_of_gross` | Fare as a share of gross, file-wide | 0.7139 | pass |
| `fare_scale` | Fares are in dollars | 15.6 | pass |
| `gross_below_fare` | Gross at least fare | 0.9993 | pass |
| `pickup_after_dropoff` | Pickup comes before dropoff | 1.0 | pass |
| `trip_duration` | Rows last as long as taxi trips | 13.37 | pass |
| `positive_totals` | Most trips are charged | 0.9891 | pass |
| `null_payment_type` | Null payment type holds money | 0.0 | pass |
| `zero_row_days` | Days in the period with no trips | no rows | pass |
| `implausible_trip_amount` | A single trip costs more than any metered trip can | no rows | pass |
| `cash_with_tips` | Cash rows carrying card tips | 7.642e-05 | pass |
| `card_tip_rate_low` | Card rows rarely tipped | 0.9061 | pass |
| `duplicate_rows` | Exact duplicate rows | 0.0 | pass |
| `repeated_trips` | The same trip, repeated with only other columns differing | 1.074e-05 | pass |
| `reversals_netted` | Reversals netted | 0.01073 | note |

## Column mapping

| role | code | builder | checker |
|---|---|---|---|
| pickup_at | tpep_pickup_datetime | tpep_pickup_datetime | tpep_pickup_datetime |
| payment_type | payment_type | payment_type | payment_type |
| fare | fare_amount | fare_amount | fare_amount |
| gross | total_amount | total_amount | total_amount |
| tip | tip_amount | tip_amount | tip_amount |
| dropoff_at | tpep_dropoff_datetime | tpep_dropoff_datetime | tpep_dropoff_datetime |

## Exclusions

3,724,889 rows in the file = 3,724,882 in scope + 7 outside 2026-01 (or no pickup_at) + 0 with a required amount null. Each part is counted separately; code checks they add up, and that the cells sum to the totals.

## Definition

1. Query only the table v. Find for yourself which column of v plays each role; cite the evidence.
2. Money: wrap every amount in to_cents(...) before summing. All money outputs are integer cents.
3. Period: 2026-01. Include only rows whose `tpep_pickup_datetime` is in [2026-01-01 00:00:00, 2026-02-01 00:00:00). Rows with a null `tpep_pickup_datetime` are excluded.
4. Rows whose `fare_amount` or `total_amount` is null are excluded.
5. pickup_date is the calendar date of `tpep_pickup_datetime`, as recorded (no timezone conversion).
6. Group by pickup_date and `payment_type`. A null `payment_type` is its own group. Codes not in the payment_type codes are kept as their own groups.
7. trips = number of rows in the group.
8. fare_revenue_cents = sum of to_cents(`fare_amount`). gross_cents = sum of to_cents(`total_amount`).
9. Negative amounts are reversals and stay in the sums: reversals = rows with `total_amount` < 0; reversed_cents = sum of to_cents(`total_amount`) over those rows, 0 if none.

## Audit (checker, phase 2)

5 probes; objections are notes and do not change the verdict.
Probes (evidence): EV-6b192e898d88, EV-f7b0db27a2be, EV-3afe7fdad9ee, EV-24950633934f, EV-4da5dfb585dc.

- Row with fare 2500.0 and gross 2500.0 on 2026-01-15, payment_type 1: pickup equals dropoff, distance 0, RatecodeID 99. Extreme value that dominates this cell's fare and gross sums. (evidence EV-4da5dfb585dc)
- Row on 2026-01-17, payment_type 1: dropoff (19:18:18) is before pickup (19:30:00). Contract keeps it; it is an invalid trip record inside this cell. (evidence EV-4da5dfb585dc)
- Two rows on 2026-01-22, payment_type 1 share pickup, dropoff, fare, total, and locations, differing only in trip_distance (1.09 vs 1.2). Likely a duplicate trip that is double-counted in trips and sums. (evidence EV-4da5dfb585dc, EV-3afe7fdad9ee)
- payment_type 0 (labelled Flex Fare) has about 1.09M rows, and 88k of them record tip_amount>0. Tips are said to be recorded only for card payments, and the code 0 trip profile differs by day. The label may not match these rows; treat the code 0 cells with caution. (evidence EV-f7b0db27a2be, EV-24950633934f)

## Run details

- models: builder = deepseek/deepseek-v4.1-flash-1017 @ tenstorrent/fp8; checker = anthropic/claude-haiku-5.5 @ claude-on-aws
- builder: submitted, 10 steps, 57,527 tokens
- checker: submitted, 3 steps, 17,017 tokens
- contract sha256 `77e412be48ef1e68a1526c63b5f708e38557870b9d44318b8c0ae52bda93fb30`
- file sha256 `8b3933fe6f0d7b6d8826613c0dd724edc680ff7c49e2bd4c7635c05102728637`
- answer_sha `3c668cf10427eba43414ca5ff079799c4b0d5bcc5f8f89e8c25483d6ee22ecbe`
- trace head `09bf761a6f2ae3db2d999388221a537a6782a8745fd2aa517e20eb079ee9d7af` (`trace.jsonl`; evidence in `evidence/`)
- 87.7 s
