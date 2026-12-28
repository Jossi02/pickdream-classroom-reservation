"""Unit coverage for the callable boundary without Firebase services."""

from dataclasses import replace
from types import SimpleNamespace
import unittest

from reservation_callable import (
    ReservationCallableDependencies,
    handle_reservation_mutation,
)


class FakeError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


class DomainError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


class FakeDocument:
    exists = True

    def __init__(self, data):
        self._data = data

    def to_dict(self):
        return self._data


class FakeDb:
    def __init__(self, profile):
        self.profile = profile

    def collection(self, name):
        assert name == "User"
        return self

    def document(self, uid):
        assert uid == "uid-1"
        return self

    def get(self):
        return FakeDocument(self.profile)


def _dependencies(profile=None):
    calls = []

    def command(kind):
        def invoke(db, **kwargs):
            calls.append((kind, kwargs))
            return {"kind": kind, **kwargs}

        return invoke

    return (
        ReservationCallableDependencies(
            db=FakeDb(profile or {"studentId": "20201234"}),
            create_reservation=command("create"),
            change_reservation=command("change"),
            cancel_reservation=command("cancel"),
            error_factory=lambda code, message: FakeError(code.value, message),
        ),
        calls,
    )


def _request(data, uid="uid-1"):
    return SimpleNamespace(data=data, auth=SimpleNamespace(uid=uid) if uid else None)


def _reservation(**overrides):
    reservation = {
        "roomID": "7202",
        "eventName": "Study group",
        "eventDescription": "Weekly discussion",
        "eventTarget": "Students",
        "eventParticipants": "5명",
        "startTime": "2099-07-11T11:00:00+09:00",
        "endTime": "2099-07-11T13:00:00+09:00",
        "status": "confirmed",
    }
    reservation.update(overrides)
    return reservation


class ReservationCallableTest(unittest.TestCase):
    def test_create_derives_identity_and_discards_client_owner_fields(self):
        deps, calls = _dependencies()
        result = handle_reservation_mutation(
            _request(
                {
                    "operation": "create",
                    "requestId": "request-1",
                    "reservation": _reservation(ownerUid="attacker", userID="99999999"),
                }
            ),
            dependencies=deps,
        )

        self.assertEqual("create", result["kind"])
        _, command = calls[0]
        self.assertEqual("uid-1", command["uid"])
        self.assertEqual("20201234", command["user_id"])
        self.assertEqual("uid-1", command["reservation"]["ownerUid"])
        self.assertEqual("20201234", command["reservation"]["userID"])
        self.assertEqual(5, command["reservation"]["eventParticipants"])

    def test_change_accepts_a_patch_and_keeps_identity_out_of_the_patch(self):
        deps, calls = _dependencies({"userID": "fallback-id"})
        handle_reservation_mutation(
            _request(
                {
                    "operation": "change",
                    "requestId": "request-2",
                    "reservationId": "reservation-1",
                    "patch": {"eventParticipants": 7, "ownerUid": "attacker"},
                }
            ),
            dependencies=deps,
        )

        _, command = calls[0]
        self.assertEqual("fallback-id", command["user_id"])
        self.assertEqual({"eventParticipants": 7}, command["patch"])

    def test_cancel_requires_an_authenticated_user(self):
        deps, _ = _dependencies()
        with self.assertRaises(FakeError) as raised:
            handle_reservation_mutation(
                _request(
                    {"operation": "cancel", "requestId": "request-3", "reservationId": "reservation-1"},
                    uid=None,
                ),
                dependencies=deps,
            )

        self.assertEqual("unauthenticated", raised.exception.code)

    def test_change_rejects_an_empty_patch(self):
        deps, _ = _dependencies()
        with self.assertRaises(FakeError) as raised:
            handle_reservation_mutation(
                _request(
                    {
                        "operation": "change",
                        "requestId": "request-4",
                        "reservationId": "reservation-1",
                        "patch": {},
                    }
                ),
                dependencies=deps,
            )

        self.assertEqual("invalid-argument", raised.exception.code)

    def test_create_rejects_malformed_participant_count(self):
        deps, _ = _dependencies()
        with self.assertRaises(FakeError) as raised:
            handle_reservation_mutation(
                _request(
                    {
                        "operation": "create",
                        "requestId": "request-invalid-participants",
                        "reservation": _reservation(eventParticipants="many"),
                    }
                ),
                dependencies=deps,
            )

        self.assertEqual("invalid-argument", raised.exception.code)

    def test_command_conflict_becomes_an_already_exists_callable_error(self):
        deps, _ = _dependencies()

        def conflicting_create(*args, **kwargs):
            raise DomainError("room_conflict", "The room is already reserved")

        deps = ReservationCallableDependencies(
            db=deps.db,
            create_reservation=conflicting_create,
            change_reservation=deps.change_reservation,
            cancel_reservation=deps.cancel_reservation,
            error_factory=deps.error_factory,
        )
        with self.assertRaises(FakeError) as raised:
            handle_reservation_mutation(
                _request(
                    {
                        "operation": "create",
                        "requestId": "request-5",
                        "reservation": _reservation(),
                    }
                ),
                dependencies=deps,
            )

        self.assertEqual("already-exists", raised.exception.code)
        self.assertEqual("The room is already reserved", raised.exception.message)

    def test_stale_replay_errors_keep_distinct_codes_and_safe_messages(self):
        deps, _ = _dependencies()
        request = _request({"operation": "create", "requestId": "lost", "reservation": _reservation()})
        for code, expected, message in [
            ("reservation_cancelled", "not-found", "이미 취소되었거나 거절된 예약입니다."),
            ("reservation_changed", "failed-precondition", "예약이 변경되었습니다. 내 예약에서 확인해 주세요."),
        ]:
            def reject(*args, **kwargs):
                raise DomainError(code, message)

            with self.subTest(code=code):
                with self.assertRaises(FakeError) as raised:
                    handle_reservation_mutation(request, dependencies=replace(deps, create_reservation=reject))
                self.assertEqual(expected, raised.exception.code)
                self.assertEqual(message, raised.exception.message)
