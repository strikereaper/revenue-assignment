# How the two agents split the work, and what the checker can't catch

## The split

Three parties make the same table, and code decides which one ships.

- **Code** holds the definition in `contract/revenue.toml`. It matches columns by name and type, runs 20 rules on the data, and computes the table itself with fixed SQL (the *recompute*). It never calls a model.
- **Builder** (DeepSeek V4.1 Flash). It's told what each column *means* and given the column list, but not which column is which. It picks the columns and writes one SQL query for the whole table. It hands in that query's evidence ID, never numbers; code re-runs the query, checks the hash, and builds the table from the stored result.
- **Checker** (Claude Haiku 5.5, a different model family), run twice from a fresh start:
  1. **Blind:** same instructions and tools, and nothing the builder made. A test checks that nothing from the builder reaches it.
  2. **Audit:** it can query the builder's finished table next to the file, and looks for what could still mislead (duplicates, one trip dominating a cell, codes that don't behave like their label). Objections are shown as notes.

**"The checker sees the output and the rules."** My reading: the checker gets the output and the rules of the answer, meaning the definition. The 20 data rules are run by code, not by a model, because thresholds applied by a model would be the weakest link, while code applies them the same way every time.

**When code can't find a column** (unknown name, or text where a date or code should be), both agents find it from the data. Code uses it only if both give the same value on every row and the rules for that column pass. A rename is a note; a conversion is a flag.

**How code judges them.** Columns are compared with code's, and tables with the recompute, cell by cell in cents. An agent that's off gets one retry with a hint that never contains a number. Builder still wrong: refuse. Checker picks other columns: refuse. Checker's cells differ: flag those cells. No answer: refuse, marked temporary.

## What the checker can't catch

1. **A wrong definition.** Everyone reads the same contract, so if "revenue = sum of `fare_amount`" is the wrong question, all three agree on the wrong answer.
2. **File errors that look normal:** a card trip with no tip recorded as cash; a payment code reused with a new meaning; a fare that isn't a meter fare for some trips (green's vendor 6 always writes $2.90); fares that include surcharges, clocks off by hours, or another currency; duplication under 30% of rows (2009–11 files reach 14% on their own).
3. **A wrong column that passes the rules.** If both agents choose the same wrong column or conversion, code recomputes from the same mistake and all three agree. It's caught only if it breaks a rule: fare 50–95% of the total, cash trips rarely tipped and card trips mostly tipped, a median trip of 2–60 minutes, most trips ending after they start.
4. **Other file types.** Thresholds come from yellow months only, so another kind of file can pass for the wrong reason. The report says when a file isn't the yellow layout.
5. **The audit's own mistakes.** Objections are shown, not checked.
6. **How a number was computed.** We prove a table *equals* the recompute, not that its SQL is sound. "Agents never type numbers" is enforced by evidence IDs and the comparison, not by parsing their SQL.
