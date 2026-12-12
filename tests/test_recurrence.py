from datetime import date, datetime

import pytest

from cerberus.tasknotes import recurrence
from cerberus.tasknotes.model import Task


def task(rule: str, scheduled=None, done=(), skipped=()) -> Task:
    return Task(path=None, rel="x.md", title="x", status="open", tags=["task"], scheduled=scheduled, due=None,
                time_estimate=None, recurrence=rule, anchor="scheduled", complete_instances=set(done),
                skipped_instances=set(skipped), completed_date=None, archived=False, recurrence_parent=None,
                occurrence_date=None, fields={}, body_preview="", file_hash="")


def test_yearly_birthday():
    t = task("DTSTART:20261020;FREQ=YEARLY;INTERVAL=1;BYMONTH=10;BYMONTHDAY=20", scheduled=date(2027, 10, 20))
    assert recurrence.occurrences(t, date(2026, 1, 1), date(2028, 12, 31)) == [
        date(2026, 10, 20), date(2027, 10, 20), date(2028, 10, 20)]
    assert recurrence.describe(t) == "every year on 20 October"
    assert recurrence.occurrence_time(t) is None


def test_quoted_rule_and_other_order():
    t = task('"DTSTART:20261020;FREQ=YEARLY;BYMONTHDAY=20;BYMONTH=10"')
    assert recurrence.describe(t) == "every year on 20 October"


def test_weekly_with_time_from_scheduled():
    t = task("DTSTART:20261105;FREQ=WEEKLY;BYDAY=TH", scheduled=datetime(2026, 11, 19, 18, 0))
    assert recurrence.occurrences(t, date(2026, 11, 1), date(2026, 11, 30)) == [
        date(2026, 11, 5), date(2026, 11, 12), date(2026, 11, 19), date(2026, 11, 26)]
    assert recurrence.describe(t) == "every Thursday at 18:00"


def test_descriptions():
    assert recurrence.describe(task("DTSTART:20260105;FREQ=MONTHLY;BYDAY=1MO")) == "every month on the first Monday"
    assert recurrence.describe(task("DTSTART:20260105;FREQ=WEEKLY;INTERVAL=2;BYDAY=MO,WE")) == \
        "every 2 weeks on Monday and Wednesday"
    assert recurrence.describe(task("DTSTART:20260115;FREQ=MONTHLY;BYMONTHDAY=15")) == "every month on day 15"
    assert recurrence.describe(task("DTSTART:20260101;FREQ=DAILY")) == "every day"
    assert recurrence.describe(task("DTSTART:20260105;FREQ=MONTHLY;BYDAY=MO;BYSETPOS=-1")) == \
        "every month on the last Monday"
    assert recurrence.describe(task("DTSTART:20260105T090000Z;FREQ=WEEKLY;BYDAY=MO")) == "every Monday at 09:00"


def test_next_open_skips_done_and_skipped():
    t = task("DTSTART:20261105;FREQ=WEEKLY;BYDAY=TH", done=[date(2026, 11, 5)], skipped=[date(2026, 11, 12)])
    assert recurrence.next_open(t, date(2026, 11, 1)) == date(2026, 11, 19)
    assert recurrence.next_open(t, date(2026, 11, 1), also_done={date(2026, 11, 19)}) == date(2026, 11, 26)


def test_until_in_utc_is_accepted():
    t = task("DTSTART:20261105;FREQ=WEEKLY;BYDAY=TH;UNTIL=20261120T000000Z")
    assert recurrence.occurrences(t, date(2026, 11, 1), date(2026, 12, 31)) == [
        date(2026, 11, 5), date(2026, 11, 12), date(2026, 11, 19)]
    assert recurrence.describe(t).endswith("until 2026-11-20")


def test_bad_rule_raises():
    with pytest.raises(recurrence.RuleError):
        recurrence.parse("DTSTART:20261105")
    assert recurrence.describe(task("nonsense")) == "nonsense"
