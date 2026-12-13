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
- **builder**: ok. 8 steps, 46,023 tokens; mapping agrees, 155 of 155 cells exact; result EV-aa7042ea4810
- **checker**: ok. 3 steps, 17,083 tokens; mapping agrees, 155 of 155 cells exact; result EV-a9cd2cc1c28e
- **audit**: ok. 8 probes, 0 objection(s) as notes, 4 steps, 26,904 tokens

## Flags and notes

- **note** `layout`: Recognised layout: yellow.
- **note** `out_of_period_rows`: 7 rows (0.000%) have pickups outside 2026-01 and are excluded.
- **note** `reversals_netted`: 39,983 negative rows (1.07%) worth -1,213,584.84 are netted inside their cells.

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

8 probes; objections are notes and do not change the verdict.
Probes (evidence): EV-91e6a53ea3fa, EV-5d37febf9cfd, EV-f07f48f391c8, EV-be059dfe3ef1, EV-59ed7e000fde, EV-9951ec20fd96, EV-05a49a8cff93, EV-0a284faa990c.


## Run details

- models: builder = deepseek/deepseek-v4.1-flash-1017 @ tenstorrent/fp8; checker = anthropic/claude-haiku-5.5 @ claude-on-aws
- builder: submitted, 8 steps, 46,023 tokens
- checker: submitted, 3 steps, 17,083 tokens
- contract sha256 `feb26c619388ee04dbe00b36f1e6c1651114e3c69fd9103423cf08bdad4f8e63`
- file sha256 `8b3933fe6f0d7b6d8826613c0dd724edc680ff7c49e2bd4c7635c05102728637`
- answer_sha `ca147bd5f0f55e2ed884edd120f85b5ae3f1491d3a0d8c77207d1d56384a48fc`
- trace head `cbbe9fa190a079b5f630fc92f6d0ee9a6fa53b02a792f9086453fd1a507ed1b9` (`trace.jsonl`; evidence in `evidence/`)
- 72.4 s
