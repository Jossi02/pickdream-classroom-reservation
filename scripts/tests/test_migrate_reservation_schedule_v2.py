from datetime import datetime
import importlib.util
from pathlib import Path
import sys
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "migrate-reservation-schedule-v2.py"
SPEC = importlib.util.spec_from_file_location("migration", SCRIPT)
assert SPEC and SPEC.loader
migration = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = migration
SPEC.loader.exec_module(migration)


class SchedulePlanTests(unittest.TestCase):
    def test_builds_three_daily_scopes_with_hashed_keys(self):
        plan = migration.build_schedule_plan(
            [
                (
                    "reservation/unsafe.key",
                    {
                        "roomID": "7202",
                        "ownerUid": "firebase-user",
                        "userID": "20201234",
                        "startTime": "2026-08-01T23:00:00+09:00",
                        "endTime": "2026-08-02T01:00:00+09:00",
                        "status": "approved",
                    },
                )
            ],
            now=datetime(2026, 7, 31, 12, 0),
        )

        self.assertEqual([], list(plan.invalid))
        self.assertEqual(6, len(plan.documents))
        for document in plan.documents.values():
            self.assertEqual(2, document["schemaVersion"])
            self.assertEqual([migration.entry_key("reservation/unsafe.key")], list(document["entries"]))
            self.assertEqual("reservation/unsafe.key", next(iter(document["entries"].values()))["reservationId"])

    def test_rejects_invalid_active_rows_but_ignores_cancelled_rows(self):
        plan = migration.build_schedule_plan(
            [
                ("bad", {"roomID": "202", "startTime": "2026-08-01T09:00:00+09:00", "endTime": "2026-08-01T10:00:00+09:00"}),
                ("cancelled", {"status": "cancelled", "roomID": "bad"}),
            ],
            now=datetime(2026, 7, 31, 12, 0),
        )

        self.assertEqual(0, plan.active_count)
        self.assertEqual("bad", plan.invalid[0].reservation_id)
        self.assertEqual({}, plan.documents)

    def test_half_open_midnight_only_indexes_the_start_day(self):
        plan = migration.build_schedule_plan(
            [
                (
                    "one",
                    {
                        "roomID": "7202",
                        "ownerUid": "uid",
                        "userID": "student",
                        "startTime": datetime(2026, 8, 1, 23, 0),
                        "endTime": datetime(2026, 8, 2, 0, 0),
                    },
                )
            ],
            now=datetime(2026, 7, 31, 12, 0),
        )
        self.assertEqual([], list(plan.invalid))
        self.assertEqual(3, len(plan.documents))
        self.assertTrue(all(document["date"] == "2026-08-01" for document in plan.documents.values()))

    def test_past_reservations_remain_history_without_schedule_entries(self):
        plan = migration.build_schedule_plan(
            [
                (
                    "past",
                    {
                        "roomID": "7202",
                        "ownerUid": "uid",
                        "userID": "student",
                        "startTime": "2026-08-01T09:00:00+09:00",
                        "endTime": "2026-08-01T10:00:00+09:00",
                    },
                )
            ],
            now=datetime(2026, 8, 2, 0, 0),
        )
        self.assertEqual(0, plan.active_count)
        self.assertEqual({}, plan.documents)

        malformed_past = migration.build_schedule_plan(
            [
                (
                    "malformed-past",
                    {
                        "roomID": "5101",
                        "ownerUid": "uid",
                        "userID": "student",
                        "startTime": "2026-08-01T10:00:00+09:00",
                        "endTime": "2026-07-31T10:00:00+09:00",
                    },
                )
            ],
            now=datetime(2026, 8, 2, 0, 0),
        )
        self.assertEqual([], list(malformed_past.invalid))
        self.assertEqual({}, malformed_past.documents)

    def test_legacy_row_without_owner_uid_uses_student_and_room_scopes(self):
        plan = migration.build_schedule_plan(
            [
                (
                    "legacy",
                    {
                        "roomID": "5101",
                        "userID": "20201234",
                        "startTime": "2026-08-01T09:00:00+09:00",
                        "endTime": "2026-08-01T10:00:00+09:00",
                    },
                )
            ],
            now=datetime(2026, 7, 31, 12, 0),
        )

        self.assertEqual([], list(plan.invalid))
        self.assertEqual(2, len(plan.documents))
        self.assertTrue(any(key.startswith("room:") for key in plan.documents))
        self.assertTrue(any(key.startswith("student:") for key in plan.documents))
        self.assertFalse(any(key.startswith("uid:") for key in plan.documents))

    def test_rejects_non_half_open_interval(self):
        plan = migration.build_schedule_plan(
            [
                (
                    "backwards",
                    {
                        "roomID": "7202",
                        "ownerUid": "uid",
                        "userID": "student",
                        "startTime": "2026-08-01T10:00:00+09:00",
                        "endTime": "2026-08-01T10:00:00+09:00",
                    },
                )
            ],
            now=datetime(2026, 7, 31, 12, 0),
        )
        self.assertEqual("interval is not half-open (end must be after start)", plan.invalid[0].reason)

    def test_rejects_short_and_overlapping_legacy_intervals(self):
        short = migration.build_schedule_plan(
            [
                (
                    "short",
                    {
                        "roomID": "7202",
                        "ownerUid": "uid-a",
                        "userID": "student-a",
                        "startTime": "2026-08-01T10:00:00+09:00",
                        "endTime": "2026-08-01T10:09:00+09:00",
                    },
                )
            ],
            now=datetime(2026, 7, 31, 12, 0),
        )
        self.assertEqual("interval is shorter than the 10-minute minimum", short.invalid[0].reason)

        overlap = migration.build_schedule_plan(
            [
                (
                    "first",
                    {
                        "roomID": "7202",
                        "ownerUid": "uid-a",
                        "userID": "student-a",
                        "startTime": "2026-08-01T10:00:00+09:00",
                        "endTime": "2026-08-01T11:00:00+09:00",
                    },
                ),
                (
                    "second",
                    {
                        "roomID": "7202",
                        "ownerUid": "uid-b",
                        "userID": "student-b",
                        "startTime": "2026-08-01T10:30:00+09:00",
                        "endTime": "2026-08-01T11:30:00+09:00",
                    },
                ),
            ],
            now=datetime(2026, 7, 31, 12, 0),
        )
        self.assertEqual(1, len(overlap.invalid))
        self.assertIn("overlaps Reservations/first", overlap.invalid[0].reason)


if __name__ == "__main__":
    unittest.main()
