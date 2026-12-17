"""An operation's own codes sit at its operating-room entry or exit; a diagnosis at the end of its date.

`OPERATION_DATE`, `ASA//…`, `EMERGENCY_OPERATION//…`, `ADMISSION_DEPARTMENT//…` and `ANESTHESIA_TYPE//…`
describe one operation before it starts; `ICD//10PCS//…` is the procedure it performed. Up to 1.3.0 all six
sat at 00:00 of `operations.opdate`, hours before the operation took place. The first five now sit at its
`OR_IN` time and the procedure code at its `OR_OUT` time, each with fallbacks where that time is missing.
`VITALDB_CASE_ID`, one row per operation, was static (untimed) up to 1.3.0, so every prediction saw how many
operations the patient would have (#38); it now sits with the first five, only for operations with a VitalDB
case id. `OPERATION_ID` sits at the operation start, or with the first five where the start is missing.
A diagnosis, dated by the release to 00:00 of a day, now sits at the discharge of the admission its date
falls in, or else at 23:59:59 of that day (README, "Operation times" and "Source caveats").
"""

from datetime import datetime, timedelta
from pathlib import Path

import polars as pl
import pytest
from conftest import OPERATIONS, TABLES

from MEDS_extract.config import MessyConfig

from INSPIRE_MEDS import MESSY_CFG

ORIGIN = datetime(2016, 1, 1)
END_OF_DAY = timedelta(hours=23, minutes=59, seconds=59)
PREOPERATIVE_CODES = r"^(OPERATION_DATE$|ASA//|EMERGENCY_OPERATION//|ADMISSION_DEPARTMENT//|ANESTHESIA_TYPE//)"
N_PREOPERATIVE = 5
# The synthetic operations with a VitalDB case id, and the id as VitalDB writes it.
LINKED = {400000001: "1", 400000002: "-2"}
PROCEDURE_CODES = r"^ICD//10PCS//"


def _events(output: Path) -> pl.DataFrame:
    return pl.concat(
        [pl.read_parquet(fp) for fp in (output / "data").rglob("*.parquet")]
    )


def _times(codes: pl.DataFrame) -> list[tuple[int, datetime]]:
    # Sorted rows, not a dict: a second time for one operation must fail the test.
    return codes.select("operation_id", "time").unique().sort("operation_id").rows()


def _at(column: str) -> list[tuple[int, datetime]]:
    return sorted(
        (op_id, ORIGIN + timedelta(minutes=minutes))
        for op_id, minutes in zip(OPERATIONS["op_id"], OPERATIONS[column])
    )


def test_operation_codes_sit_at_the_operating_room_entry_and_exit(plain_output: Path):
    events = _events(plain_output)
    preoperative = events.filter(pl.col("code").str.contains(PREOPERATIVE_CODES))
    procedure = events.filter(pl.col("code").str.contains(PROCEDURE_CODES))
    # Five pre-operative codes and one procedure code for each operation, one row each.
    op_ids = sorted(OPERATIONS["op_id"])
    assert preoperative.group_by("operation_id").len().sort("operation_id").rows() == [
        (op_id, N_PREOPERATIVE) for op_id in op_ids
    ]
    assert sorted(procedure["operation_id"]) == op_ids
    # Operation 400000001 is dated day 0, enters the operating room at 10:00 and leaves at 13:00:
    # its ASA class is at 10:00 of day 0 and its ICD-10-PCS code at 13:00, neither at 00:00.
    assert _times(preoperative) == _at("orin_time")
    assert _times(procedure) == _at("orout_time")
    # Those are the times of the operation's own OR_IN and OR_OUT events.
    for codes, event in ((preoperative, "OR_IN"), (procedure, "OR_OUT")):
        built = events.filter(pl.col("code") == event).select(
            "operation_id", event_time="time"
        )
        joined = codes.join(built, on="operation_id", how="left")
        assert (joined["time"] == joined["event_time"]).all()


def _extract_operations(**nulls: pl.DataType) -> pl.DataFrame:
    operations = next(
        table
        for table in MessyConfig.load(MESSY_CFG).event_tables
        if table.input_prefix == "operations"
    )
    # The synthetic operations with the given columns set to null, plus the two columns that the
    # `subjects` join (written by the inspire_subject_table pre-stage) adds.
    raw = pl.DataFrame(OPERATIONS).with_columns(
        *(pl.lit(None, pl.Int64).alias(column) for column in nulls),
        birth_age=pl.col("age").cast(pl.Float64),
        death_min=pl.col("allcause_death_time"),
        death_source=pl.lit("registry"),
    )
    return operations.extract_events(raw.lazy()).collect()


def _end_of_date() -> list[tuple[int, datetime]]:
    return sorted(
        (op_id, ORIGIN + timedelta(minutes=opdate) + END_OF_DAY)
        for op_id, opdate in zip(OPERATIONS["op_id"], OPERATIONS["opdate"])
    )


# No operation of INSPIRE 1.4.2 lacks an orin_time; these pin the fallbacks for one that does.
@pytest.mark.parametrize(
    ("missing", "expected"),
    [
        (["orin_time"], lambda: _at("anstart_time")),
        (["orin_time", "anstart_time"], lambda: _at("opstart_time")),
        (["orin_time", "anstart_time", "opstart_time"], _end_of_date),
    ],
)
def test_preoperative_codes_fall_back_to_the_anesthesia_start_then_operation_start_then_end_of_date(
    missing, expected
):
    events = _extract_operations(**dict.fromkeys(missing, pl.Int64))
    codes = events.filter(pl.col("code").str.contains(PREOPERATIVE_CODES))
    assert codes.height == N_PREOPERATIVE * len(OPERATIONS["op_id"])
    assert _times(codes) == expected()


@pytest.mark.parametrize(
    ("missing", "expected"),
    [
        (["orout_time"], lambda: _at("opend_time")),
        (["orout_time", "opend_time"], lambda: _at("anend_time")),
        (["orout_time", "opend_time", "anend_time"], _end_of_date),
    ],
)
def test_the_procedure_code_falls_back_to_the_operation_end_then_anesthesia_end_then_end_of_date(
    missing, expected
):
    events = _extract_operations(**dict.fromkeys(missing, pl.Int64))
    codes = events.filter(pl.col("code").str.contains(PROCEDURE_CODES))
    assert codes.height == len(OPERATIONS["op_id"])
    assert _times(codes) == expected()


def test_diagnoses_sit_at_the_discharge_of_their_admission_or_the_end_of_their_date(
    plain_output: Path,
):
    diagnoses = _events(plain_output).filter(
        pl.col("code").str.starts_with("DIAGNOSIS//")
    )
    # Subject 3 is admitted on day 0 and discharged at minute 4,000 (day 2): its diagnosis dated
    # day 0 is inside the admission, so it sits at the discharge (the INSPIRE team's advice not to
    # use an admission's diagnoses during it). The others are dated before any admission and sit
    # at 23:59:59 of their date.
    discharge = dict(zip(OPERATIONS["subject_id"], OPERATIONS["discharge_time"]))
    expected = sorted(
        (
            subject_id,
            ORIGIN + timedelta(minutes=discharge[subject_id])
            if subject_id == 3
            else ORIGIN + timedelta(minutes=chart_time) + END_OF_DAY,
        )
        for subject_id, chart_time in zip(
            TABLES["diagnosis"]["subject_id"], TABLES["diagnosis"]["chart_time"]
        )
    )
    assert sorted(diagnoses.select("subject_id", "time").rows()) == expected
    # It shares its time with the admission's HOSPITAL_DISCHARGE.
    events = _events(plain_output)
    discharge_times = set(
        events.filter(pl.col("code") == "HOSPITAL_DISCHARGE")
        .select("subject_id", "time")
        .rows()
    )
    assert (3, ORIGIN + timedelta(minutes=discharge[3])) in discharge_times


def test_only_sex_and_race_are_static(plain_output: Path):
    # A static row is in every input window. One per operation (as VITALDB_CASE_ID was up to 1.3.0)
    # would tell every prediction how many operations the patient will have, so only the
    # subject-level SEX and RACE are untimed, once per subject.
    static = _events(plain_output).filter(pl.col("time").is_null())
    assert static["code"].str.extract(r"^([A-Z_]+)//").unique().sort().to_list() == [
        "RACE",
        "SEX",
    ]
    assert (
        static.group_by("subject_id", pl.col("code").str.extract(r"^([A-Z_]+)//"))
        .len()["len"]
        .max()
        == 1
    )


def test_case_ids_are_integers_at_the_operating_room_entry_of_linked_operations_only(
    plain_output: Path,
):
    events = _events(plain_output)
    case_ids = events.filter(pl.col("code") == "VITALDB_CASE_ID")
    # No row for an operation without a VitalDB case id, and the id without the release's ".0".
    assert dict(case_ids.select("operation_id", "text_value").iter_rows()) == LINKED
    assert _times(case_ids) == [t for t in _at("orin_time") if t[0] in LINKED]


def test_case_ids_and_operation_ids_fall_back_like_the_preoperative_codes():
    events = _extract_operations(orin_time=pl.Int64, opstart_time=pl.Int64)
    case_ids = events.filter(pl.col("code") == "VITALDB_CASE_ID")
    assert _times(case_ids) == [t for t in _at("anstart_time") if t[0] in LINKED]
    # Without an operation start, the id row is not dropped: it sits at the anesthesia start here.
    op_ids = events.filter(pl.col("code") == "OPERATION_ID")
    assert _times(op_ids) == _at("anstart_time")
