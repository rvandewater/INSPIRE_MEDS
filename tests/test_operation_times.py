"""An operation's own codes sit at its entry into the operating room, not at 00:00 of its date.

`OPERATION_DATE`, `ASA//…`, `EMERGENCY_OPERATION//…`, `ADMISSION_DEPARTMENT//…`, `ANESTHESIA_TYPE//…`
and `ICD//10PCS//…` describe one operation. Up to 1.3.0 they sat at 00:00 of `operations.opdate`,
hours before the operation took place. They now sit at its `OR_IN` time, or at 23:59:59 of its date
where it has no `orin_time` (README, "Operation times").
"""

from datetime import datetime, timedelta
from pathlib import Path

import polars as pl
from conftest import OPERATIONS

from MEDS_extract.config import MessyConfig

from INSPIRE_MEDS import MESSY_CFG

ORIGIN = datetime(2016, 1, 1)
END_OF_DAY = timedelta(hours=23, minutes=59, seconds=59)
OPERATION_CODES = (
    r"^(OPERATION_DATE$|ASA//|EMERGENCY_OPERATION//|ADMISSION_DEPARTMENT//"
    r"|ANESTHESIA_TYPE//|ICD//10PCS//)"
)


def test_operation_codes_sit_at_the_operating_room_entry(plain_output: Path):
    events = pl.concat(
        [pl.read_parquet(fp) for fp in (plain_output / "data").rglob("*.parquet")]
    )
    codes = events.filter(pl.col("code").str.contains(OPERATION_CODES))
    # Six codes for each operation, one row each.
    assert codes.group_by("operation_id").len().sort("operation_id").rows() == [
        (op_id, 6) for op_id in sorted(OPERATIONS["op_id"])
    ]
    # Each at its operation's operating-room entry: operation 400000001 is dated day 0 and enters
    # the operating room at 10:00, so its ASA class is at 10:00 of day 0, not at 00:00.
    or_in = {
        op_id: ORIGIN + timedelta(minutes=minutes)
        for op_id, minutes in zip(OPERATIONS["op_id"], OPERATIONS["orin_time"])
    }
    # Sorted rows, not a dict: a second time for one operation must fail the test.
    times = codes.select("operation_id", "time").unique().sort("operation_id").rows()
    assert times == sorted(or_in.items())
    # That is the time of the operation's own OR_IN event.
    built_or_in = events.filter(pl.col("code") == "OR_IN").select(
        "operation_id", or_in="time"
    )
    joined = codes.join(built_or_in, on="operation_id", how="left")
    assert (joined["time"] == joined["or_in"]).all()


def test_an_operation_without_an_orin_time_falls_back_to_the_end_of_its_date():
    """No operation of INSPIRE 1.4.2 lacks an orin_time; this pins the fallback for one that does."""
    operations = next(
        table
        for table in MessyConfig.load(MESSY_CFG).event_tables
        if table.input_prefix == "operations"
    )
    # The synthetic operations with orin_time set to null, plus the two columns that the `subjects`
    # join (written by the inspire_subject_table pre-stage) adds.
    raw = pl.DataFrame(OPERATIONS).with_columns(
        orin_time=pl.lit(None, pl.Int64),
        birth_age=pl.col("age").cast(pl.Float64),
        death_min=pl.col("allcause_death_time"),
    )
    events = operations.extract_events(raw.lazy()).collect()
    codes = events.filter(pl.col("code").str.contains(OPERATION_CODES))
    assert codes.height == 6 * len(OPERATIONS["op_id"])
    end_of_date = {
        op_id: ORIGIN + timedelta(minutes=opdate) + END_OF_DAY
        for op_id, opdate in zip(OPERATIONS["op_id"], OPERATIONS["opdate"])
    }
    # Sorted rows, not a dict: a second time for one operation must fail the test.
    times = codes.select("operation_id", "time").unique().sort("operation_id").rows()
    assert times == sorted(end_of_date.items())
    # Only the OR_IN event itself has no time, and is dropped.
    assert events.filter(pl.col("code") == "OR_IN").height == 0
