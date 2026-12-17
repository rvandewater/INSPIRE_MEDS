"""The ``inspire_subject_table`` pre-stage: the subject side table, and diagnoses tied to admissions.

`MEDS_BIRTH` and `MEDS_DEATH` are properties of a *subject*, but INSPIRE records the facts
they derive from on `operations`, which is one row per operation:

- `age` is the age on the operation date, rounded to the nearest five years. A subject with
  several operations during their first admission can therefore straddle a bin boundary and carry
  two different ages, which yields two birth dates five years apart.
- `inhosp_death_time` is recorded only on the rows of the admission during which the patient
  died, while `allcause_death_time` is invariant across all of a subject's rows. A row-wise
  expression sees different values on different rows and emits two death events.

MESSY cannot reduce a table over its own rows -- self-joins are rejected, and dftly is strictly
row-wise with no aggregates -- so the reduction happens here instead, and the event config joins
the result back per subject.

Diagnoses carry a date and no admission id. The INSPIRE team recommends not using the diagnoses of
an admission as features during that admission (INSPIRE team, personal communication, 2026-11-22):
a diagnosis entered at or after discharge can carry a date inside the stay. Which admission a
diagnosis date falls in needs a range match against the admissions of `operations`, which MESSY
cannot express either, so the stage also writes a copy of `diagnosis` with the discharge time of
that admission (`admission_discharge_time`), and the spec places such a diagnosis at the discharge.

It runs as a MEDS-Extract pre-stage (MEDS-Extract 0.8.1 or later), which the spec declares::

    etl:
      pre_stages:
        - inspire_subject_table

``meds-extract-run`` runs it before ``convert_to_parquet``. It reads ``operations`` and ``diagnosis``
from the run's ``input_dir`` and writes ``subjects.parquet`` and ``diagnosis.parquet`` into its own
output directory, which ``convert_to_parquet`` searches before ``input_dir``, so the staged
``diagnosis`` replaces the raw one as a whole. The raw release is never modified.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

import polars as pl
from MEDS_transforms.stages import Stage

logger = logging.getLogger(__name__)

STAGE_NAME = "inspire_subject_table"

#: Name of the derived table, matching the `subjects:` join target in `messy.yaml`.
SIDE_TABLE_NAME = "subjects"

#: The raw table every derived column comes from.
SOURCE_TABLE = "operations"

#: The raw diagnosis table, staged again with `ADMISSION_DISCHARGE` added.
DIAGNOSIS_TABLE = "diagnosis"

#: The column the staged diagnosis table adds (minutes, like every INSPIRE offset).
ADMISSION_DISCHARGE = "admission_discharge_time"

#: Minutes in a day; INSPIRE dates are offsets at 00:00.
MINUTES_PER_DAY = 24 * 60

#: Minutes in a Julian year (365.25 days), the year the spec uses to turn ages into days.
MINUTES_PER_YEAR = 365.25 * 24 * 60


def build_subject_table(operations: pl.LazyFrame) -> pl.LazyFrame:
    """Reduce `operations` to one row per subject, carrying the birth and death inputs.

    Args:
        operations: The raw operations table.

    Returns:
        A frame of `subject_id`, `birth_age`, `death_min` and `death_source`, one row per subject.

    `birth_age` is the patient's estimated age, in years, at the start of their first admission
    (offset 0, the anchor of every INSPIRE offset): the smallest age recorded in that admission,
    minus the time from the anchor to the date of the earliest operation with that age. Age rises
    with time, so that is normally the first operation; taking the smallest age keeps the choice
    of 1.2.0 where a release's ages are not monotonic, and does not depend on row order. INSPIRE
    rounds ages to the nearest five years (INSPIRE team, personal communication, 2026-11-22), so
    the recorded age is already the centre of its bin and needs no half-bin or half-year offset;
    the spec places `MEDS_BIRTH` at the anchor minus `birth_age` years, i.e. at that operation's
    date minus the recorded age. `admission_time == 0` identifies the first admission because
    INSPIRE anchors each subject's offsets at their own first admission.

    `death_min` is the in-hospital death time when the subject has one, else the all-cause death
    time. `inhosp_death_time` is the actual time of death from the EMR, while
    `allcause_death_time` is 00:00 of the date the death was registered with the Ministry of the
    Interior and Safety, a median of about 11 days later (INSPIRE team, 2026-11-22), so the
    in-hospital time is preferred even where the registration date is earlier (a death registered
    on the day it happened). `death_min` is null only when the subject has neither record.

    `death_source` says which of the two `death_min` is: ``"in-hospital"`` (the exact time) or
    ``"registry"`` (00:00 of the registration date, a median of about 11 days after the death), so
    that a mortality task can tell an exact death time from an upper bound. Null without a death.

    Examples:
        >>> ops = pl.LazyFrame({
        ...     "subject_id": [1, 1, 2, 3, 4],
        ...     "admission_time": [0, 0, 0, 5, 0],
        ...     "opdate": [0, 1440, 2 * 1440, 1440, 0],
        ...     "age": [75, 80, 60, 40, 50],
        ...     "inhosp_death_time": [None, None, 3000.0, None, 4500.0],
        ...     "allcause_death_time": [1440.0, 1440.0, None, None, 4320.0],
        ... })
        >>> table = build_subject_table(ops).collect().sort("subject_id")
        >>> table.select("subject_id", "death_min", "death_source")
        shape: (4, 3)
        ┌────────────┬───────────┬──────────────┐
        │ subject_id ┆ death_min ┆ death_source │
        │ ---        ┆ ---       ┆ ---          │
        │ i64        ┆ f64       ┆ str          │
        ╞════════════╪═══════════╪══════════════╡
        │ 1          ┆ 1440.0    ┆ registry     │
        │ 2          ┆ 3000.0    ┆ in-hospital  │
        │ 3          ┆ null      ┆ null         │
        │ 4          ┆ 4500.0    ┆ in-hospital  │
        └────────────┴───────────┴──────────────┘
        >>> [None if a is None else round(a, 4) for a in table["birth_age"]]
        [75.0, 59.9945, None, 50.0]

        Subject 1 straddles a 5-year bin (75 and 80) and takes the smaller age, of its first
        operation;
        subject 2 was operated on two days after admission, so its age at the anchor is two days
        less than 60; subject 3's first admission is not in the table and has no death, so both
        are null. Subject 4's death was registered at 00:00 of the day it died in hospital: the
        in-hospital time wins.
    """
    first_admission = pl.col("admission_time") == 0
    age_at_anchor = pl.col("age") - pl.col("opdate") / MINUTES_PER_YEAR
    # The first-admission rows first, by age and operation date; null if there is none.
    birth_age = (
        pl.when(first_admission)
        .then(age_at_anchor)
        .sort_by([~first_admission, pl.col("age"), pl.col("opdate")], nulls_last=True)
        .first()
    )
    inhosp = pl.col("inhosp_death_time").min()
    registry = pl.col("allcause_death_time").min()
    return operations.group_by("subject_id").agg(
        birth_age=birth_age.cast(pl.Float64),
        death_min=pl.coalesce(inhosp, registry).cast(pl.Float64),
        death_source=pl.when(inhosp.is_not_null())
        .then(pl.lit("in-hospital"))
        .when(registry.is_not_null())
        .then(pl.lit("registry")),
    )


def build_diagnosis_table(
    diagnosis: pl.LazyFrame, operations: pl.LazyFrame
) -> pl.LazyFrame:
    """Add to every diagnosis the discharge time of the admission its date falls in.

    Args:
        diagnosis: The raw `diagnosis` table (`subject_id`, `chart_time`, ...), one row per row of
            the release; an `admission_discharge_time` column already there is replaced.
        operations: The raw `operations` table; every row carries its admission's `hadm_id`,
            `admission_time` (00:00 of the admission date) and `discharge_time`.

    Returns:
        `diagnosis` with its rows and columns unchanged, in the same order, plus
        `admission_discharge_time`: the `discharge_time` of the patient's admission whose days, from
        the admission date to the discharge date, include the diagnosis date; the latest such
        discharge where the date falls in two admissions (a discharge and a readmission on one day);
        null where it falls in none.

    Examples:
        >>> ops = pl.LazyFrame({
        ...     "subject_id": [1, 1, 1, 2],
        ...     "hadm_id": [10, 10, 11, 20],
        ...     "admission_time": [0, 0, 4 * 1440, 0],
        ...     "discharge_time": [4 * 1440 + 600, 4 * 1440 + 600, 9 * 1440 + 30, 1440 + 60],
        ... })
        >>> dx = pl.LazyFrame({
        ...     "subject_id": [1, 1, 1, 1, 2, 3],
        ...     "chart_time": [-1440, 2 * 1440, 4 * 1440, 12 * 1440, 1440, 0],
        ...     "icd10_cm": ["I10", "E11", "J18", "K35", "N39", "R50"],
        ... })
        >>> build_diagnosis_table(dx, ops).collect()["admission_discharge_time"].to_list()
        [None, 6360.0, 12990.0, None, 1500.0, None]

        Day -1 is before subject 1's first admission. Day 2 falls in admission 10 (days 0 to 4).
        Day 4 is admission 10's discharge day and admission 11's admission day: the later discharge
        wins. Day 12 is after both. Subject 2's day 1 is its discharge day; subject 3 has no
        operations.
    """
    day = lambda column: (pl.col(column) // MINUTES_PER_DAY) * MINUTES_PER_DAY  # noqa: E731
    admissions = (
        operations.group_by("subject_id", "hadm_id")
        .agg(
            pl.col("admission_time").min().cast(pl.Float64),
            pl.col("discharge_time").max().cast(pl.Float64),
        )
        .filter(pl.col("discharge_time").is_not_null())
        .with_columns(first_day=day("admission_time"), last_day=day("discharge_time"))
    )
    rows = diagnosis.drop(ADMISSION_DISCHARGE, strict=False).with_row_index("_row")
    discharge = (
        rows.select("_row", "subject_id", chart_day=day("chart_time"))
        .join(admissions, on="subject_id")
        .filter(pl.col("chart_day").is_between(pl.col("first_day"), pl.col("last_day")))
        .group_by("_row")
        .agg(pl.col("discharge_time").max().alias(ADMISSION_DISCHARGE))
    )
    return (
        rows.join(discharge, on="_row", how="left", maintain_order="left")
        .sort("_row")
        .drop("_row")
    )


def _source(raw_input_dir: Path, table: str) -> Path:
    sources = sorted(Path(raw_input_dir).glob(f"{table}.*"))
    if not sources:
        raise FileNotFoundError(
            f"No {table} table under {raw_input_dir}. Expected the INSPIRE release: "
            "download it, or point input_dir at an existing copy."
        )
    return sources[0]


def _write(table: pl.DataFrame, out: Path) -> Path:
    tmp = out.with_name(f".{out.name}.tmp")
    table.write_parquet(tmp)
    os.replace(tmp, out)
    return out


def write_diagnosis_table(raw_input_dir: Path, output_dir: Path) -> Path:
    """Write the diagnosis table of the release in `raw_input_dir`, with `ADMISSION_DISCHARGE`, to
    `output_dir` (`diagnosis.parquet`, replaced atomically). `icd10_cm` stays text."""
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    operations = pl.scan_csv(
        _source(raw_input_dir, SOURCE_TABLE), infer_schema_length=None
    )
    diagnosis = pl.scan_csv(
        _source(raw_input_dir, DIAGNOSIS_TABLE),
        infer_schema_length=None,
        schema_overrides={"icd10_cm": pl.Utf8},
    )
    table = build_diagnosis_table(diagnosis, operations).collect()
    out = _write(table, output_dir / f"{DIAGNOSIS_TABLE}.parquet")
    n = table[ADMISSION_DISCHARGE].is_not_null().sum()
    logger.info(
        f"Wrote {table.height:,} diagnosis rows ({n:,} dated inside an admission) to {out}"
    )
    return out


def write_subject_table(raw_input_dir: Path, output_dir: Path) -> Path:
    """Write the subject side table of the release in `raw_input_dir` to `output_dir`.

    Args:
        raw_input_dir: The INSPIRE release, as downloaded.
        output_dir: Where to write `subjects.parquet`; created if needed.

    Returns:
        The written file. It is replaced atomically, so a rerun gives the same file.

    Raises:
        FileNotFoundError: If the operations table is not present in `raw_input_dir`.
    """
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    table = build_subject_table(
        pl.scan_csv(_source(raw_input_dir, SOURCE_TABLE), infer_schema_length=None)
    ).collect()
    out = _write(table, output_dir / f"{SIDE_TABLE_NAME}.parquet")
    logger.info(f"Wrote {table.height:,} subject rows to {out}")
    return out


@Stage.register(stage_name=STAGE_NAME, is_metadata=False, default_config={})
def main(cfg) -> None:
    """Write the `subjects` side table and the staged `diagnosis` of the release in ``input_dir``."""
    if cfg.worker != 0:
        return
    write_subject_table(Path(cfg.input_dir), Path(cfg.stage_cfg.output_dir))
    write_diagnosis_table(Path(cfg.input_dir), Path(cfg.stage_cfg.output_dir))
