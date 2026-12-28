"""Pure fake tests for the atomic reservation command service."""

import sys
import unittest
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from reservation_command_service import (  # noqa: E402
    KST,
    METADATA,
    MUTEXES,
    OPERATIONS,
    RESERVATIONS,
    SCHEDULE_READY_DOCUMENT,
    SCHEDULE_SCHEMA_VERSION,
    ReservationCommandError,
    ReservationCommandService,
    kst_date_keys,
    mutex_document_ids,
    reservation_interval,
    schedule_entry_key,
)


class Snapshot:
    def __init__(self, doc_id, data=None):
        self.id, self._data, self.exists = doc_id, data, data is not None

    def to_dict(self):
        return dict(self._data or {})


class Ref:
    def __init__(self, collection, doc_id):
        self.collection, self.id = collection, doc_id


class Query:
    def __init__(self, collection, field, value):
        self.collection, self.field, self.value = collection, field, value


class Collection:
    def __init__(self):
        self.documents = {}

    def document(self, doc_id):
        return Ref(self, doc_id)

    def where(self, field, operator, value):
        assert operator == "=="
        return Query(self, field, value)


class Database:
    def __init__(self):
        self.collections = {}

    def collection(self, name):
        return self.collections.setdefault(name, Collection())


class Transaction:
    def __init__(self):
        self.reads, self.writes = [], []

    def get(self, item):
        self.reads.append(item)
        if isinstance(item, Ref):
            return Snapshot(item.id, item.collection.documents.get(item.id))
        return [Snapshot(doc_id, data) for doc_id, data in item.collection.documents.items() if data.get(item.field) == item.value]

    def set(self, ref, data, merge=False):
        if merge is True and data.get("entries"):
            # Firestore merges non-empty nested maps by leaf field.
            current = ref.collection.documents.get(ref.id, {}).get("entries", {})
            data = {**data, "entries": {**current, **data["entries"]}}
        previous = ref.collection.documents.get(ref.id, {}) if merge else {}
        ref.collection.documents[ref.id] = {**previous, **dict(data)}
        self.writes.append(("set", ref))

    def delete(self, ref):
        ref.collection.documents.pop(ref.id, None)
        self.writes.append(("delete", ref))


class CommandServiceTest(unittest.TestCase):
    def setUp(self):
        self.db = Database()
        self.transactions = []

        def runner(callback):
            tx = Transaction()
            self.transactions.append(tx)
            return callback(tx)

        self.service = ReservationCommandService(
            self.db, transaction_runner=runner, now=lambda: datetime(2025, 1, 1, 8, tzinfo=KST)
        )
        self.db.collection(METADATA).documents[SCHEDULE_READY_DOCUMENT] = {
            "ready": True,
            "schemaVersion": SCHEDULE_SCHEMA_VERSION,
        }
        for room_id, capacity in (("7202", 30), ("4303", 40), ("4101", 20), ("5101", 50)):
            self.db.collection("rooms").documents[f"room-{room_id}"] = {
                "roomID": room_id,
                "capacity": capacity,
            }

    def command(self, request_id="one", room="7202", start="2025-01-02T10:07:00+09:00", duration=43, **extra):
        return {"requestId": request_id, "roomID": room, "startTime": start, "duration": duration, "eventParticipants": 3, **extra}

    def seed(self, reservation_id, room, start, end, user="other", uid="other-uid", **extra):
        reservation = {
            "roomID": room,
            "startTime": start,
            "endTime": end,
            "userID": user,
            "ownerUid": uid,
            "status": "대기",
            **extra,
        }
        self.db.collection(RESERVATIONS).documents[reservation_id] = reservation
        parsed_start, parsed_end = reservation_interval(reservation)
        assert parsed_start and parsed_end
        schedule_ids = mutex_document_ids(
            [(room, parsed_start, parsed_end)],
            uid or "legacy-without-uid",
            user,
        )
        if not uid:
            schedule_ids = [value for value in schedule_ids if not value.startswith("uid:")]
        entry = {
            "reservationId": reservation_id,
            "roomID": room,
            "ownerUid": uid,
            "userID": user,
            "startTime": parsed_start.isoformat(),
            "endTime": parsed_end.isoformat(),
            "status": "대기",
        }
        for schedule_id in schedule_ids:
            schedule = self.db.collection(MUTEXES).documents.setdefault(
                schedule_id,
                {"schemaVersion": SCHEDULE_SCHEMA_VERSION, "entries": {}},
            )
            schedule["entries"][schedule_entry_key(reservation_id)] = entry

    def test_create_success_writes_schema_mutexes_and_operation(self):
        result = self.service.create(self.command(), "uid-a", "student-a")
        reservation_id = result["reservation"]["documentId"]
        self.assertEqual("create", result["operation"])
        saved = self.db.collection(RESERVATIONS).documents[reservation_id]
        self.assertEqual("", saved["documentId"])
        self.assertEqual("7202", saved["roomID"])
        self.assertEqual("student-a", saved["userID"])
        self.assertEqual("uid-a", saved["ownerUid"])
        self.assertIn("10시 7분", saved["startTime"])
        self.assertEqual(3, len(self.db.collection(MUTEXES).documents))
        self.assertEqual(1, len(self.db.collection(OPERATIONS).documents))
        operation = next(iter(self.db.collection(OPERATIONS).documents.values()))
        self.assertIsInstance(operation["expiresAt"], datetime)
        reservations = self.db.collection(RESERVATIONS)
        self.assertFalse(
            any(
                isinstance(item, Query) and item.collection is reservations
                for item in self.transactions[-1].reads
            )
        )

    def test_rejects_commands_until_schedule_migration_is_ready(self):
        self.db.collection(METADATA).documents.pop(SCHEDULE_READY_DOCUMENT)
        with self.assertRaises(ReservationCommandError) as caught:
            self.service.create(self.command(), "uid-a", "student-a")
        self.assertEqual("schedule_not_ready", caught.exception.code)

    def test_rejects_reservations_shorter_than_ten_minutes(self):
        with self.assertRaises(ReservationCommandError) as caught:
            self.service.create(
                self.command(duration=9),
                "uid-a",
                "student-a",
            )
        self.assertEqual("invalid_duration", caught.exception.code)

    def test_rejects_unknown_rooms_and_capacity_overflow(self):
        with self.assertRaises(ReservationCommandError) as unknown:
            self.service.create(self.command(room="9999"), "uid-a", "student-a")
        self.assertEqual("invalid_room", unknown.exception.code)

        with self.assertRaises(ReservationCommandError) as too_many:
            self.service.create(
                self.command(eventParticipants=31),
                "uid-a",
                "student-a",
            )
        self.assertEqual("capacity_exceeded", too_many.exception.code)

    def test_room_conflict(self):
        self.seed("existing", "7202", "2025-01-02T10:00:00+09:00", "2025-01-02T11:00:00+09:00")
        with self.assertRaises(ReservationCommandError) as caught:
            self.service.create(self.command(), "uid-a", "student-a")
        self.assertEqual("room_conflict", caught.exception.code)

    def test_user_conflict(self):
        self.seed("existing", "4101", "2025-01-02T10:00:00+09:00", "2025-01-02T11:00:00+09:00", "student-a", "uid-a")
        with self.assertRaises(ReservationCommandError) as caught:
            self.service.create(self.command(), "uid-a", "student-a")
        self.assertEqual("user_conflict", caught.exception.code)

    def test_adjacent_reservations_are_allowed(self):
        self.seed("existing", "7202", "2025-01-02T09:00:00+09:00", "2025-01-02T10:07:00+09:00")
        result = self.service.create(self.command(), "uid-a", "student-a")
        self.assertTrue(result["ok"])

    def test_idempotent_retry_returns_original_result_without_duplicate(self):
        first = self.service.create(self.command(), "uid-a", "student-a")
        second = self.service.create(self.command(), "uid-a", "student-a")
        self.assertEqual(first, second)
        self.assertEqual(1, len(self.db.collection(RESERVATIONS).documents))
        with self.assertRaises(ReservationCommandError) as caught:
            self.service.create(self.command(room="4101"), "uid-a", "student-a")
        self.assertEqual("idempotency_mismatch", caught.exception.code)

    def test_replay_after_start_returns_receipt_but_new_requests_still_fail(self):
        created = self.service.create(self.command(), "uid-a", "student-a")
        self.service.now = lambda: datetime(2025, 1, 2, 10, 8, tzinfo=KST)
        self.assertEqual(created, self.service.create(self.command(), "uid-a", "student-a"))
        self.assertEqual([], self.transactions[-1].writes)
        with self.assertRaises(ReservationCommandError) as caught:
            self.service.create(self.command("new"), "uid-a", "student-a")
        self.assertEqual("past_time", caught.exception.code)
        with self.assertRaises(ReservationCommandError) as caught:
            self.service.create(self.command(room="4101"), "uid-a", "student-a")
        self.assertEqual("idempotency_mismatch", caught.exception.code)

    def test_cancelled_create_replay_does_not_confirm_or_replace_another_booking(self):
        original = self.service.create(self.command(), "uid-a", "student-a")
        cancel = {"requestId": "cancel", "reservationId": original["reservation"]["documentId"]}
        cancelled = self.service.cancel(cancel, "uid-a", "student-a")
        replacement = self.service.create(self.command("other"), "uid-b", "student-b")
        for _ in range(2):
            with self.assertRaises(ReservationCommandError) as caught:
                self.service.create(self.command(), "uid-a", "student-a")
            self.assertEqual("reservation_cancelled", caught.exception.code)
            self.assertEqual([], self.transactions[-1].writes)
        self.assertEqual([replacement["reservation"]["documentId"]], list(self.db.collection(RESERVATIONS).documents))
        self.assertEqual(3, len(self.db.collection(OPERATIONS).documents))
        self.assertEqual(cancelled, self.service.cancel(cancel, "uid-a", "student-a"))
        with self.assertRaises(ReservationCommandError) as caught:
            self.service.create(self.command(eventName="changed"), "uid-a", "student-a")
        self.assertEqual("idempotency_mismatch", caught.exception.code)
        self.assertEqual(1, len(self.transactions[-1].reads))

    def test_replay_checks_the_current_version_of_each_create_and_change(self):
        original = self.service.create(self.command(), "uid-a", "student-a")
        rid = original["reservation"]["documentId"]
        change = {"requestId": "move", "reservationId": rid, "patch": {"roomID": "4101"}}
        moved = self.service.change(change, "uid-a", "student-a")
        self.assertEqual(moved, self.service.change(change, "uid-a", "student-a"))
        with self.assertRaises(ReservationCommandError) as caught:
            self.service.create(self.command(), "uid-a", "student-a")
        self.assertEqual("reservation_changed", caught.exception.code)
        self.assertEqual([], self.transactions[-1].writes)
        self.service.change(
            {"requestId": "rename", "reservationId": rid, "patch": {"eventName": "새 행사"}},
            "uid-a", "student-a",
        )
        with self.assertRaises(ReservationCommandError) as caught:
            self.service.change(change, "uid-a", "student-a")
        self.assertEqual("reservation_changed", caught.exception.code)
        self.assertEqual("새 행사", self.db.collection(RESERVATIONS).documents[rid]["eventName"])

    def test_replay_authentication_and_student_match_precede_reservation_lookup(self):
        self.service.create(self.command(), "uid-a", "student-a")
        with self.assertRaises(ReservationCommandError) as anonymous:
            self.service.create(self.command(), "", "student-a")
        self.assertEqual("unauthenticated", anonymous.exception.code)
        self.assertEqual(1, len(self.transactions))
        with self.assertRaises(ReservationCommandError) as mismatch:
            self.service.create(self.command(), "uid-a", "student-b")
        self.assertEqual("idempotency_mismatch", mismatch.exception.code)
        self.assertEqual(1, len(self.transactions[-1].reads))
        self.assertEqual([], self.transactions[-1].writes)

    def test_replay_requires_same_owner_and_booking_but_ignores_unrelated_metadata(self):
        original = self.service.create(self.command(), "uid-a", "student-a")
        rid = original["reservation"]["documentId"]
        reservations = self.db.collection(RESERVATIONS).documents
        saved = {**reservations[rid], "auditField": "updated", "documentId": rid}
        reservations[rid] = saved
        self.assertEqual(original, self.service.create(self.command(), "uid-a", "student-a"))
        for patch, code in [
            ({"ownerUid": "uid-b"}, "forbidden"),
            ({"ownerUid": ""}, "forbidden"),
            ({"userID": "student-b"}, "forbidden"),
            ({"status": "취소"}, "reservation_cancelled"),
            ({"status": "cancelled"}, "reservation_cancelled"),
            ({"status": "승인"}, "reservation_changed"),
            ({"eventDescription": "새 목적"}, "reservation_changed"),
            ({"eventTarget": "다른 대상"}, "reservation_changed"),
            ({"eventParticipants": 4}, "reservation_changed"),
            ({"startTime": "2025-01-02T10:10:00+09:00"}, "reservation_changed"),
            ({"endTimestamp": "2025-01-02T12:00:00+09:00"}, "reservation_changed"),
        ]:
            with self.subTest(patch=patch):
                reservations[rid] = {**saved, **patch}
                with self.assertRaises(ReservationCommandError) as caught:
                    self.service.create(self.command(), "uid-a", "student-a")
                self.assertEqual(code, caught.exception.code)
                self.assertEqual({}, caught.exception.details)
                self.assertEqual([], self.transactions[-1].writes)

    def test_cancel_with_another_booking_releases_room_and_user_indexes(self):
        self.seed("a", "7202", "2025-01-02T09:00:00+09:00", "2025-01-02T10:00:00+09:00", "student-a", "uid-a")
        self.seed("b", "7202", "2025-01-02T11:00:00+09:00", "2025-01-02T12:00:00+09:00", "student-a", "uid-a")
        self.service.cancel({"requestId": "cancel", "reservationId": "a"}, "uid-a", "student-a")
        schedules = self.db.collection(MUTEXES).documents
        self.assertEqual(3, len(schedules))
        for schedule in schedules.values():
            self.assertEqual({schedule_entry_key("b")}, set(schedule["entries"]))

    def test_change_preserves_document_identity_and_ignores_its_old_slot(self):
        self.seed(
            "mine",
            "7202",
            "2025-01-02T09:00:00+09:00",
            "2025-01-02T10:00:00+09:00",
            "student-a",
            "uid-a",
            auditField="keep-me",
        )
        result = self.service.change(self.command("change", "4101", "2025-01-02T09:30:00+09:00", 30, reservationId="mine"), "uid-a", "student-a")
        self.assertEqual("mine", result["reservation"]["documentId"])
        changed = self.db.collection(RESERVATIONS).documents["mine"]
        self.assertEqual("4101", changed["roomID"])
        self.assertIn("9시 30분", changed["startTime"])
        self.assertEqual("keep-me", changed["auditField"])

        old_slot = self.service.create(
            self.command("old-slot", "7202", "2025-01-02T09:00:00+09:00", 60),
            "uid-b",
            "student-b",
        )
        self.assertTrue(old_slot["ok"])
        with self.assertRaises(ReservationCommandError) as caught:
            self.service.create(
                self.command("new-slot-conflict", "4101", "2025-01-02T09:30:00+09:00", 30),
                "uid-c",
                "student-c",
            )
        self.assertEqual("room_conflict", caught.exception.code)

    def test_cancel_accepts_legacy_user_id_owner(self):
        self.seed("legacy", "7202", "2025-01-02T09:00:00+09:00", "2025-01-02T10:00:00+09:00", "student-a", "")
        result = self.service.cancel({"requestId": "cancel", "reservationId": "legacy"}, "uid-a", "student-a")
        self.assertTrue(result["ok"])
        self.assertNotIn("legacy", self.db.collection(RESERVATIONS).documents)
        replacement = self.service.create(
            self.command("after-cancel", "7202", "2025-01-02T09:00:00+09:00", 60),
            "uid-b",
            "student-b",
        )
        self.assertTrue(replacement["ok"])

    def test_cross_day_date_keys_and_mutexes(self):
        start = datetime(2025, 1, 2, 23, 45, tzinfo=KST)
        end = start + timedelta(minutes=30)
        self.assertEqual(["2025-01-02", "2025-01-03"], kst_date_keys(start, end))
        mutexes = mutex_document_ids([("7202", start, end)], "uid-a")
        self.assertEqual(["room:7202:2025-01-02", "room:7202:2025-01-03"], mutexes[:2])
        self.assertEqual(2, len([value for value in mutexes if value.startswith("uid:")]))
        self.assertNotIn("uid-a", "".join(mutexes))
        self.assertEqual(["2025-01-02"], kst_date_keys(start, datetime(2025, 1, 3, 0, 0, tzinfo=KST)))


if __name__ == "__main__":
    unittest.main()
