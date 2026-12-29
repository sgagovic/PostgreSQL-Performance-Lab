# PostgreSQL-Performance-Lab

I created this project to explore how PostgreSQL handles queries using synthetic electricity meter readings. I wanted to understand why PostgreSQL chooses a particular query plan, how introducing an index affects performance, and in which situations an index actually makes a difference rather than simply assuming it will make queries faster.

I wanted to keep the setup simple and reproducible, with the main focus on SQL rather than application code. I use Docker Compose to run PostgreSQL 17, SQL to define the schema, generate data, and experiment with different queries and indexes, and a simple Python script without external dependencies to automate and repeat the experiments.

All data used in this project is synthetic and does not contain any real customer, employer or personal information.

## Start here

Requires Docker with Compose v2 and Python 3.10+ (Make is optional). Run the following commands from the repository root.

```bash
docker compose up -d --wait
python3 seed.py                          # 5 million rows
python3 bench.py --repeats 3 --warmups 1
```

The data volume is persistent. The seed command refuses to overwrite an existing lab unless you explicitly pass `--reset`. **Reset deletes the
`perf_lab` schema and everything in it.** 

For a quick run:

```bash
make smoke                                   # requires make up first
```

Or, without Make:

```bash
python3 seed.py --rows 100000 --reset
python3 verify.py
python3 bench.py --repeats 1 --warmups 0 --output results/smoke
```
The purpose of seed.py is to prepare the PostgreSQL database for our performance experiments.

100,000 rows are enough to validate the workflow, not to draw meaningful
performance conclusions. Use the full 5-million-row run for the case study.
To scale to 10 million:

```bash
python3 seed.py --rows 10000000 --reset
python3 bench.py --repeats 5
```

Allow several GB of free disk space and sufficient time to seed and build
indexes. Runtime depends on hardware, Docker resources and cache state.
Benchmark runs create and remove indexes, so **do not run two concurrently**.

## Data model

```mermaid
erDiagram
    METER_READINGS {
        bigint reading_id PK
        integer meter_id
        timestamp recorded_at
        integer consumption_wh
        text quality
    }
```

Each synthetic meter has one measurement every 15 minutes. Data is loaded with
`generate_series()` in chronological order. There are 10,000 meters; the
default 5,000,000 rows cover 500 intervals (125 hours). The 10-million-row run
covers 1,000 intervals (250 hours). Roughly 1% of readings are marked estimated.
Consumption and flags are deterministic, not random, so the dataset is
repeatable on a fresh database.

`recorded_at` represents UTC stored as a timestamp without time zone solely to
keep this synthetic benchmark simple. For a real metering system consider a
`timestamptz` data model, timezone conversions and daylight-saving edge cases.
The only index initially present is the primary key on reading_id; it does not
help the lab's meter/time filters.

## Experiments

| Experiment | Query / change | Question to investigate |
|---|---|---|
| 01 Baseline | All four queries, no secondary index | Which scans and buffer costs occur naturally? |
| 02 Composite B-tree | Meter equality, timestamp range and ordering | Does the index narrow the range and avoid a sort? |
| 03 Covering B-tree | Same meter query, with included columns | Can the planner choose index-only access and avoid heap fetches? |
| 04 Partial B-tree | Filter estimated readings in a time window | Is a targeted smaller index effective for rare rows? |
| 05 BRIN | Time range vs function-wrapped timestamp | Does append order make page-range summaries useful? |
| 06 Timestamp B-tree | Same timestamp queries with a B-tree | How does index size/read cost compare with BRIN? |

Each stage runs on the same data with at most one secondary experiment index.
The planner is not forced to use indexes. A sequential scan is a valid choice,
especially when many rows qualify, or for small datasets. Raw JSON plans
capture parallel scans and nested plan nodes.

### 01 — Baseline: query planning and sequential scans

`EXPLAIN (ANALYZE, BUFFERS)` executes the query, reports actual execution
statistics, and shows how many blocks were accessed. Compare estimated vs
actual rows to spot poor selectivity estimates. A bitmap heap scan and index
scan are different ways to retrieve matching rows; neither is universally
best.

Example (on the full dataset):

```sql
EXPLAIN (ANALYZE, BUFFERS)
SELECT recorded_at, consumption_wh, quality
FROM perf_lab.meter_readings
WHERE meter_id = 42
  AND recorded_at >= timestamp '2025-01-05 16:30:00'
ORDER BY recorded_at;
```

### 02 — Composite index: equality followed by range

```sql
CREATE INDEX lab_meter_time_idx
ON perf_lab.meter_readings (meter_id, recorded_at);
```

The leading meter key matches equality; the second key supports range and
ordering. It is intended for the meter-specific query, not for all timestamp
lookups. Examine `Index Cond`, actual rows and whether a sort remains. A
different index order may be better for a different access pattern.

### 03 — Covering index: reduce heap access

```sql
CREATE INDEX lab_meter_cover_idx
ON perf_lab.meter_readings (meter_id, recorded_at)
INCLUDE (consumption_wh, quality);
```

All projected columns are in the index. An index-only scan still relies on the
visibility map to avoid fetching heap pages. The initial vacuum makes a
favorable read-mostly scenario; a busy table can require more heap fetches.
Check the `Heap Fetches` count. Compare its size and build time to the leaner
composite index; including columns increases storage and maintenance cost.

### 04 — Partial index: target rare readings

```sql
CREATE INDEX lab_estimated_time_idx
ON perf_lab.meter_readings (recorded_at)
WHERE quality = 'estimated';
```

Only estimated readings enter this index. Queries must imply the predicate;
a query with only a timestamp range cannot use it to retrieve actual rows.
Compare rows visited, scan type and index size. A parameterized predicate in
a generic prepared plan can prevent predicate implication.

### 05 — BRIN: exploit physical correlation

```sql
CREATE INDEX lab_time_brin_idx
ON perf_lab.meter_readings USING brin (recorded_at)
WITH (pages_per_range = 32);
```

BRIN summarizes value ranges across physical blocks rather than storing one
index entry per table row. A time-ordered append-heavy table is a useful
candidate. Plans may show lossy bitmap heap scans and rechecks; the smaller
index can still be worthwhile. Late-arriving data or random inserts can
degrade physical correlation. The metadata file includes the planner's
timestamp correlation estimate after ANALYZE.

### 06 — Sargability: rewrite an inefficient filter

These two predicates identify the same hour in this synthetic UTC dataset:

```sql
-- Function on the column may prevent a regular timestamp index condition
WHERE date_trunc('hour', recorded_at) = timestamp '2025-01-03 00:00:00'

-- Half-open range allows a raw timestamp index condition
WHERE recorded_at >= timestamp '2025-01-03 00:00:00'
  AND recorded_at <  timestamp '2025-01-03 01:00:00'
```

The verification command confirms identical count and sum for the selected
benchmark hour. Both forms are measured before and after a BRIN and a timestamp
B-tree index. Compare the actual plan: the function form can still benefit
from some access strategies (e.g. an expression index), and the planner may
choose a full scan regardless of syntax when cheaper.

## Benchmark artifacts

Every run creates a new timestamped directory in `results/`:

```text
results/<timestamp>/
  metadata.json        # data volume, PostgreSQL version, query windows, settings
  summary.csv          # median timings, buffers, index size/build time, speedup
  report.md            # readable comparison table
  plans/               # raw EXPLAIN JSON for every measured repetition
```

A report is generated from actual execution output, not pre-filled timings.
No fabricated before/after numbers are included in this repository.

### Method and interpretation

- By default, execute one warm-up and three measured repetitions per query;
  report the median of the measured values. EXPLAIN execution time is server
  execution time, not API latency; Python/psql startup is not included.
- Reuse the same window, projection and predicate for each before/after
  comparison. The range/function queries ask the same business question.
- Cache state is **not** reset: this is a warm-cache-oriented experiment,
  not a cold-disk benchmark. Index building can warm caches.
- Shared buffer hits and reads are PostgreSQL block counters; a shared read
  may still be served by the OS cache. Root counters are inclusive, so child
  counters are not summed. Actual rows describes the root node, not total
  rows visited. Inspect inner nodes in raw plans.
- Speedup = baseline median execution time / experiment median execution time.
  Below 1x means slower. Compare absolute elapsed times as well as ratios.
- Index size excludes heap/table storage; build time includes psql/client
  startup. Index creation cost is measured outside query execution.
- This is a synthetic, read-heavy, single-database experiment. Real workloads
  need write-rate benchmarks, contention tests and representative distributions.
- Results may vary due to data volume, cache, disk, memory, planner settings,
  PostgreSQL version, concurrent workloads and vacuum visibility.

## Inspect an experiment manually

```bash
docker compose exec db psql -U lab -d performance_lab
```

Then run the SQL from the corresponding index and query files (replace the
query template tokens with a valid timestamp). Use \d perf_lab.meter_readings
in psql to see the table/indexes. Inspect the actual plan, particularly
`Index Cond`, `Filter`, `Rows Removed by Filter`, `Heap Fetches`,
`Buffers` and parallel worker statistics.

The automated runner manages the five named indexes and removes them after
benchmarking, including on errors. Avoid manually creating other indexes on
the table before a run because that would invalidate the baseline.

## Tests and CI

```bash
python3 -m unittest discover -s tests -v
```

Unit tests cover input validation, complete benchmark windows, query template
generation, plan metric extraction and report generation. Their small JSON
fixture is only test data, not an actual benchmark.

GitHub Actions starts the Docker database, seeds 100,000 rows, checks dataset
invariants and query equivalence, runs all six stages, and uploads the smoke
benchmark report and raw plans as a CI artifact. This tests SQL execution
and reporting without committing measured machine-specific timings or
hundreds of MB of data.

## Publishing a portfolio-quality result

1. Run the full workload on your machine, ideally with five repetitions.
2. Read the generated report and raw plans. Save one real example in a new
   `docs/benchmark-case-study.md` (the ignored results directory prevents
   accidentally committing transient artifacts).
3. Describe your hardware, seed size, measured changes and why the planner
   chose each scan; mention experiments where the improvement was small or
   negative. Include repeatability limitations.
4. Explain the write/storage trade-off and what additional production evidence
   would be needed before deploying each index.

Recommended questions for your write-up:

- Why did the composite index influence the sort and filter?
- How does covering differ from index-only execution?
- Why is the partial index smaller, and when is it unusable?
- What makes BRIN appropriate or inappropriate for readings arriving late?
- Why does a function-wrapped predicate change the available index conditions?
- When is a sequential scan preferable to an index scan?
- How would indexes change insertion throughput and vacuum requirements?

## Repository layout

```text
compose.yaml           PostgreSQL 17 local environment
seed.py                create and populate synthetic readings
verify.py              validate data and query equivalence
bench.py               execute experiments and generate reports
common.py              shared PostgreSQL and query helpers
sql/01_schema.sql      schema
sql/02_seed.sql        deterministic generate_series() seed
sql/queries/           four query templates
sql/indexes/           five index experiments
tests/                 Python unit tests
.github/workflows/     database smoke-test pipeline
```

To use an existing **dedicated disposable database**, set `LAB_DSN` to its
PostgreSQL connection URI and install the psql client. The lab will then use
local psql rather than Docker Compose. Do not commit credentials.

Stop the lab with `docker compose down`. To permanently remove the local lab
database and volume, use `docker compose down -v`.


## Start here

Requires Docker with Compose v2 and Python 3.10+ (Make is optional).
Run the commands from the repository root.

```bash
docker compose up -d --wait
python3 lab.py seed                          # 5 million rows
python3 lab.py bench --repeats 3 --warmups 1
```

The data volume is persistent. The seed command refuses to overwrite an
existing lab unless you explicitly pass `--reset`. **Reset deletes the
`perf_lab` schema and everything in it.** Use a dedicated local database,
never a shared or production database.

For a quick run:

```bash
make smoke                                   # requires make up first
```

Or, without Make:

```bash
python3 lab.py seed --rows 100000 --reset
python3 lab.py verify
python3 lab.py bench --repeats 1 --warmups 0 --output results/smoke
```

100,000 rows are enough to validate the workflow, not to draw meaningful
performance conclusions. Use the full 5-million-row run for the case study.
To scale to 10 million:

```bash
python3 lab.py seed --rows 10000000 --reset
python3 lab.py bench --repeats 5
```

Allow several GB of free disk space and sufficient time to seed and build
indexes. Runtime depends on hardware, Docker resources and cache state.
Benchmark runs create and remove indexes, so **do not run two concurrently**.

## Data model

```mermaid
erDiagram
    METER_READINGS {
        bigint reading_id PK
        integer meter_id
        timestamp recorded_at
        integer consumption_wh
        text quality
    }
```

Each synthetic meter has one measurement every 15 minutes. Data is loaded with
`generate_series()` in chronological order. There are 10,000 meters; the
default 5,000,000 rows cover 500 intervals (125 hours). The 10-million-row run
covers 1,000 intervals (250 hours). Roughly 1% of readings are marked estimated.
Consumption and flags are deterministic, not random, so the dataset is
repeatable on a fresh database.

`recorded_at` represents UTC stored as a timestamp without time zone solely to
keep this synthetic benchmark simple. For a real metering system consider a
`timestamptz` data model, timezone conversions and daylight-saving edge cases.
The only index initially present is the primary key on reading_id; it does not
help the lab's meter/time filters.

## Experiments

| Experiment | Query / change | Question to investigate |
|---|---|---|
| 01 Baseline | All four queries, no secondary index | Which scans and buffer costs occur naturally? |
| 02 Composite B-tree | Meter equality, timestamp range and ordering | Does the index narrow the range and avoid a sort? |
| 03 Covering B-tree | Same meter query, with included columns | Can the planner choose index-only access and avoid heap fetches? |
| 04 Partial B-tree | Filter estimated readings in a time window | Is a targeted smaller index effective for rare rows? |
| 05 BRIN | Time range vs function-wrapped timestamp | Does append order make page-range summaries useful? |
| 06 Timestamp B-tree | Same timestamp queries with a B-tree | How does index size/read cost compare with BRIN? |

Each stage runs on the same data with at most one secondary experiment index.
The planner is not forced to use indexes. A sequential scan is a valid choice,
especially when many rows qualify, or for small datasets. Raw JSON plans
capture parallel scans and nested plan nodes.

### 01 — Baseline: query planning and sequential scans

`EXPLAIN (ANALYZE, BUFFERS)` executes the query, reports actual execution
statistics, and shows how many blocks were accessed. Compare estimated vs
actual rows to spot poor selectivity estimates. A bitmap heap scan and index
scan are different ways to retrieve matching rows; neither is universally
best.

Example (on the full dataset):

```sql
EXPLAIN (ANALYZE, BUFFERS)
SELECT recorded_at, consumption_wh, quality
FROM perf_lab.meter_readings
WHERE meter_id = 42
  AND recorded_at >= timestamp '2025-01-05 16:30:00'
ORDER BY recorded_at;
```

### 02 — Composite index: equality followed by range

```sql
CREATE INDEX lab_meter_time_idx
ON perf_lab.meter_readings (meter_id, recorded_at);
```

The leading meter key matches equality; the second key supports range and
ordering. It is intended for the meter-specific query, not for all timestamp
lookups. Examine `Index Cond`, actual rows and whether a sort remains. A
different index order may be better for a different access pattern.

### 03 — Covering index: reduce heap access

```sql
CREATE INDEX lab_meter_cover_idx
ON perf_lab.meter_readings (meter_id, recorded_at)
INCLUDE (consumption_wh, quality);
```

All projected columns are in the index. An index-only scan still relies on the
visibility map to avoid fetching heap pages. The initial vacuum makes a
favorable read-mostly scenario; a busy table can require more heap fetches.
Check the `Heap Fetches` count. Compare its size and build time to the leaner
composite index; including columns increases storage and maintenance cost.

### 04 — Partial index: target rare readings

```sql
CREATE INDEX lab_estimated_time_idx
ON perf_lab.meter_readings (recorded_at)
WHERE quality = 'estimated';
```

Only estimated readings enter this index. Queries must imply the predicate;
a query with only a timestamp range cannot use it to retrieve actual rows.
Compare rows visited, scan type and index size. A parameterized predicate in
a generic prepared plan can prevent predicate implication.

### 05 — BRIN: exploit physical correlation

```sql
CREATE INDEX lab_time_brin_idx
ON perf_lab.meter_readings USING brin (recorded_at)
WITH (pages_per_range = 32);
```

BRIN summarizes value ranges across physical blocks rather than storing one
index entry per table row. A time-ordered append-heavy table is a useful
candidate. Plans may show lossy bitmap heap scans and rechecks; the smaller
index can still be worthwhile. Late-arriving data or random inserts can
degrade physical correlation. The metadata file includes the planner's
timestamp correlation estimate after ANALYZE.

### 06 — Sargability: rewrite an inefficient filter

These two predicates identify the same hour in this synthetic UTC dataset:

```sql
-- Function on the column may prevent a regular timestamp index condition
WHERE date_trunc('hour', recorded_at) = timestamp '2025-01-03 00:00:00'

-- Half-open range allows a raw timestamp index condition
WHERE recorded_at >= timestamp '2025-01-03 00:00:00'
  AND recorded_at <  timestamp '2025-01-03 01:00:00'
```

The verification command confirms identical count and sum for the selected
benchmark hour. Both forms are measured before and after a BRIN and a timestamp
B-tree index. Compare the actual plan: the function form can still benefit
from some access strategies (e.g. an expression index), and the planner may
choose a full scan regardless of syntax when cheaper.

## Benchmark artifacts

Every run creates a new timestamped directory in `results/`:

```text
results/<timestamp>/
  metadata.json        # data volume, PostgreSQL version, query windows, settings
  summary.csv          # median timings, buffers, index size/build time, speedup
  report.md            # readable comparison table
  plans/               # raw EXPLAIN JSON for every measured repetition
```

A report is generated from actual execution output, not pre-filled timings.
No fabricated before/after numbers are included in this repository.

### Method and interpretation

- By default, execute one warm-up and three measured repetitions per query;
  report the median of the measured values. EXPLAIN execution time is server
  execution time, not API latency; Python/psql startup is not included.
- Reuse the same window, projection and predicate for each before/after
  comparison. The range/function queries ask the same business question.
- Cache state is **not** reset: this is a warm-cache-oriented experiment,
  not a cold-disk benchmark. Index building can warm caches.
- Shared buffer hits and reads are PostgreSQL block counters; a shared read
  may still be served by the OS cache. Root counters are inclusive, so child
  counters are not summed. Actual rows describes the root node, not total
  rows visited. Inspect inner nodes in raw plans.
- Speedup = baseline median execution time / experiment median execution time.
  Below 1x means slower. Compare absolute elapsed times as well as ratios.
- Index size excludes heap/table storage; build time includes psql/client
  startup. Index creation cost is measured outside query execution.
- This is a synthetic, read-heavy, single-database experiment. Real workloads
  need write-rate benchmarks, contention tests and representative distributions.
- Results may vary due to data volume, cache, disk, memory, planner settings,
  PostgreSQL version, concurrent workloads and vacuum visibility.

## Inspect an experiment manually

```bash
docker compose exec db psql -U lab -d performance_lab
```

Then run the SQL from the corresponding index and query files (replace the
query template tokens with a valid timestamp). Use \d perf_lab.meter_readings
in psql to see the table/indexes. Inspect the actual plan, particularly
`Index Cond`, `Filter`, `Rows Removed by Filter`, `Heap Fetches`,
`Buffers` and parallel worker statistics.

The automated runner manages the five named indexes and removes them after
benchmarking, including on errors. Avoid manually creating other indexes on
the table before a run because that would invalidate the baseline.

## Tests and CI

```bash
python3 -m unittest discover -s tests -v
```

Unit tests cover input validation, complete benchmark windows, query template
generation, plan metric extraction and report generation. Their small JSON
fixture is only test data, not an actual benchmark.

GitHub Actions starts the Docker database, seeds 100,000 rows, checks dataset
invariants and query equivalence, runs all six stages, and uploads the smoke
benchmark report and raw plans as a CI artifact. This tests SQL execution
and reporting without committing measured machine-specific timings or
hundreds of MB of data.

## Publishing a portfolio-quality result

1. Run the full workload on your machine, ideally with five repetitions.
2. Read the generated report and raw plans. Save one real example in a new
   `docs/benchmark-case-study.md` (the ignored results directory prevents
   accidentally committing transient artifacts).
3. Describe your hardware, seed size, measured changes and why the planner
   chose each scan; mention experiments where the improvement was small or
   negative. Include repeatability limitations.
4. Explain the write/storage trade-off and what additional production evidence
   would be needed before deploying each index.

Recommended questions for your write-up:

- Why did the composite index influence the sort and filter?
- How does covering differ from index-only execution?
- Why is the partial index smaller, and when is it unusable?
- What makes BRIN appropriate or inappropriate for readings arriving late?
- Why does a function-wrapped predicate change the available index conditions?
- When is a sequential scan preferable to an index scan?
- How would indexes change insertion throughput and vacuum requirements?

## Repository layout

```text
compose.yaml           PostgreSQL 17 local environment
lab.py                 dataset/benchmark/report runner
sql/01_schema.sql      schema
sql/02_seed.sql        deterministic generate_series() seed
sql/queries/           four query templates
sql/indexes/           five index experiments
tests/                 Python unit tests
.github/workflows/     database smoke-test pipeline
```

To use an existing **dedicated disposable database**, set `LAB_DSN` to its
PostgreSQL connection URI and install the psql client. The lab will then use
local psql rather than Docker Compose. Do not commit credentials.

Stop the lab with `docker compose down`. To permanently remove the local lab
database and volume, use `docker compose down -v`.
