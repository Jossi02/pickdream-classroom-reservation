"""Firestore-emulator concurrency tests for authoritative reservation commands."""

import os
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from threading import Barrier


sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from google.auth.credentials import AnonymousCredentials  # noqa: E402
from google.cloud import firestore  # noqa: E402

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
)


@unittest.skipUnless(
    os.environ.get("FIRESTORE_EMULATOR_HOST"),
    "FIRESTORE_EMULATOR_HOST is required",
)
class ReservationCommandEmulatorTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.db = firestore.Client(
            project="demo-pickdream",
            credentials=AnonymousCredentials(),
        )

    def setUp(self):
        for collection_name in (RESERVATIONS, MUTEXES, OPERATIONS, METADATA):
            for document in self.db.collection(collection_name).stream():
                document.reference.delete()
        self.db.collection(METADATA).document(SCHEDULE_READY_DOCUMENT).set(
            {"ready": True, "schemaVersion": SCHEDULE_SCHEMA_VERSION}
        )
        for room_id, capacity in (("7202", 30), ("4303", 40), ("5101", 50)):
            self.db.collection("rooms").document(f"room-{room_id}").set(
                {"roomID": room_id, "capacity": capacity}
            )
        self.service = ReservationCommandService(
            self.db,
            now=lambda: datetime(2098, 1, 1, tzinfo=KST),
        )

    @staticmethod
    def create_command(request_id, room_id, start, end):
        return {
            "requestId": request_id,
            "reservation": {
                "roomID": room_id,
                "eventName": "동시성 테스트",
                "eventDescription": "원자적 예약 검증",
                "eventTarget": "테스터",
                "eventParticipants": 2,
                "startTime": start,
                "endTime": end,
                "status": "대기",
            },
        }

    def run_concurrently(self, calls):
        barrier = Barrier(len(calls))

        def invoke(call):
            barrier.wait(timeout=10)
            try:
                return "ok", call()
            except ReservationCommandError as error:
                return error.code, None

        with ThreadPoolExecutor(max_workers=len(calls)) as executor:
            return list(executor.map(invoke, calls))

    def test_same_room_overlap_allows_exactly_one_create(self):
        command_a = self.create_command(
            "room-a",
            "7202",
            "2099-07-20T10:00:00+09:00",
            "2099-07-20T12:00:00+09:00",
        )
        command_b = self.create_command(
            "room-b",
            "7202",
            "2099-07-20T11:00:00+09:00",
            "2099-07-20T13:00:00+09:00",
        )

        results = self.run_concurrently(
            [
                lambda: self.service.create(command_a, "uid-a", "student-a"),
                lambda: self.service.create(command_b, "uid-b", "student-b"),
            ]
        )

        self.assertEqual(1, [status for status, _ in results].count("ok"))
        self.assertEqual(1, [status for status, _ in results].count("room_conflict"))
        self.assertEqual(1, len(list(self.db.collection(RESERVATIONS).stream())))

    def test_same_user_overlap_in_different_rooms_allows_one_create(self):
        first = self.create_command(
            "user-a",
            "7202",
            "2099-07-21T10:00:00+09:00",
            "2099-07-21T12:00:00+09:00",
        )
        second = self.create_command(
            "user-b",
            "4303",
            "2099-07-21T11:00:00+09:00",
            "2099-07-21T13:00:00+09:00",
        )

        results = self.run_concurrently(
            [
                lambda: self.service.create(first, "uid-a", "student-a"),
                lambda: self.service.create(second, "uid-a", "student-a"),
            ]
        )

        self.assertEqual(1, [status for status, _ in results].count("ok"))
        self.assertEqual(1, [status for status, _ in results].count("user_conflict"))

    def test_adjacent_reservations_both_succeed(self):
        first = self.create_command(
            "adjacent-a",
            "5101",
            "2099-07-22T10:00:00+09:00",
            "2099-07-22T11:00:00+09:00",
        )
        second = self.create_command(
            "adjacent-b",
            "5101",
            "2099-07-22T11:00:00+09:00",
            "2099-07-22T12:00:00+09:00",
        )

        results = self.run_concurrently(
            [
                lambda: self.service.create(first, "uid-a", "student-a"),
                lambda: self.service.create(second, "uid-b", "student-b"),
            ]
        )

        self.assertEqual(["ok", "ok"], sorted(status for status, _ in results))
        self.assertEqual(2, len(list(self.db.collection(RESERVATIONS).stream())))

    def test_repeated_adjacent_contention_remains_live(self):
        for offset in range(3):
            day = 27 + offset
            first = self.create_command(
                f"stress-a-{offset}",
                "5101",
                f"2099-07-{day:02d}T10:00:00+09:00",
                f"2099-07-{day:02d}T11:00:00+09:00",
            )
            second = self.create_command(
                f"stress-b-{offset}",
                "5101",
                f"2099-07-{day:02d}T11:00:00+09:00",
                f"2099-07-{day:02d}T12:00:00+09:00",
            )
            results = self.run_concurrently(
                [
                    lambda command=first, index=offset: self.service.create(
                        command, f"stress-uid-a-{index}", f"stress-student-a-{index}"
                    ),
                    lambda command=second, index=offset: self.service.create(
                        command, f"stress-uid-b-{index}", f"stress-student-b-{index}"
                    ),
                ]
            )
            self.assertEqual(["ok", "ok"], sorted(status for status, _ in results))

    def test_same_request_is_idempotent_under_concurrency(self):
        command = self.create_command(
            "same-request",
            "4303",
            "2099-07-23T10:00:00+09:00",
            "2099-07-23T11:00:00+09:00",
        )

        results = self.run_concurrently(
            [
                lambda: self.service.create(command, "uid-a", "student-a"),
                lambda: self.service.create(command, "uid-a", "student-a"),
            ]
        )

        self.assertEqual(["ok", "ok"], sorted(status for status, _ in results))
        reservation_ids = {
            result["reservation"]["documentId"]
            for _, result in results
        }
        self.assertEqual(1, len(reservation_ids))
        self.assertEqual(1, len(list(self.db.collection(RESERVATIONS).stream())))

    def test_cancel_preserves_adjacent_booking_in_shared_indexes(self):
        def book(key, hour):
            command = self.create_command(
                key, "7202", f"2099-07-25T{hour}:00:00+09:00", f"2099-07-25T{hour + 1}:00:00+09:00"
            )
            return self.service.create(command, "uid-a", "student-a")

        first = book("first", 10)
        book("second", 11)
        self.service.cancel(
            {"requestId": "cancel", "reservationId": first["reservation"]["documentId"]},
            "uid-a", "student-a",
        )
        self.assertTrue(book("replacement", 10)["ok"])
        with self.assertRaises(ReservationCommandError) as caught:
            book("conflict", 11)
        self.assertEqual("room_conflict", caught.exception.code)

    def test_replay_after_change_and_cancellation_never_confirms_a_replacement(self):
        command = self.create_command(
            "lost", "7202", "2099-07-25T10:00:00+09:00", "2099-07-25T11:00:00+09:00"
        )
        created = self.service.create(command, "uid-a", "student-a")
        rid = created["reservation"]["documentId"]
        self.service.change(
            {"requestId": "edit", "reservationId": rid, "patch": {"eventName": "변경"}},
            "uid-a", "student-a",
        )
        with self.assertRaises(ReservationCommandError) as changed:
            self.service.create(command, "uid-a", "student-a")
        self.assertEqual("reservation_changed", changed.exception.code)
        self.service.cancel({"requestId": "cancel", "reservationId": rid}, "uid-a", "student-a")
        replacement = self.service.create(command, "uid-b", "student-b")
        with self.assertRaises(ReservationCommandError) as cancelled:
            self.service.create(command, "uid-a", "student-a")
        self.assertEqual("reservation_cancelled", cancelled.exception.code)
        self.assertEqual(
            [replacement["reservation"]["documentId"]],
            [doc.id for doc in self.db.collection(RESERVATIONS).stream()],
        )

    def test_change_and_cancel_move_then_release_schedule_entries(self):
        created = self.service.create(
            self.create_command(
                "move-create",
                "7202",
                "2099-07-24T10:00:00+09:00",
                "2099-07-24T11:00:00+09:00",
            ),
            "uid-a",
            "student-a",
        )
        reservation_id = created["reservation"]["documentId"]
        changed = self.service.change(
            {
                "requestId": "move-change",
                "reservationId": reservation_id,
                "patch": {
                    "roomID": "4303",
                    "startTime": "2099-07-24T12:00:00+09:00",
                    "endTime": "2099-07-24T13:00:00+09:00",
                },
            },
            "uid-a",
            "student-a",
        )
        self.assertEqual("4303", changed["reservation"]["roomID"])

        old_slot = self.service.create(
            self.create_command(
                "move-old-slot",
                "7202",
                "2099-07-24T10:00:00+09:00",
                "2099-07-24T11:00:00+09:00",
            ),
            "uid-b",
            "student-b",
        )
        self.assertTrue(old_slot["ok"])

        self.service.cancel(
            {"requestId": "move-cancel", "reservationId": reservation_id},
            "uid-a",
            "student-a",
        )
        released_slot = self.service.create(
            self.create_command(
                "move-new-slot",
                "4303",
                "2099-07-24T12:00:00+09:00",
                "2099-07-24T13:00:00+09:00",
            ),
            "uid-c",
            "student-c",
        )
        self.assertTrue(released_slot["ok"])

    def test_cross_midnight_overlap_is_protected_on_both_days(self):
        self.service.create(
            self.create_command(
                "overnight-first",
                "5101",
                "2099-07-25T23:30:00+09:00",
                "2099-07-26T00:30:00+09:00",
            ),
            "uid-a",
            "student-a",
        )
        with self.assertRaises(ReservationCommandError) as caught:
            self.service.create(
                self.create_command(
                    "overnight-conflict",
                    "5101",
                    "2099-07-26T00:00:00+09:00",
                    "2099-07-26T01:00:00+09:00",
                ),
                "uid-b",
                "student-b",
            )
        self.assertEqual("room_conflict", caught.exception.code)


if __name__ == "__main__":
    unittest.main()
