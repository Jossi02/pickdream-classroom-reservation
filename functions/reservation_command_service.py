"""Atomic, idempotent reservation commands.

This module deliberately has no dependency on the conversational reservation
flow.  Callers pass a Firestore client (or a small compatible adapter) and use
``create``, ``change`` or ``cancel``.  Every mutating command is performed in
one transaction and keeps the established ``Reservations`` document fields.

The transaction adapter is injectable, which keeps the concurrency policy
unit-testable without a Firestore emulator.  The production default uses a
normal Firestore transaction when firebase-admin is available.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
import random
import re
import time
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Tuple

from reservation_utils import coerce_capacity, format_korean_time, is_canonical_room_id, parse_korean_time


KST = timezone(timedelta(hours=9))
RESERVATIONS = "Reservations"
MUTEXES = "ReservationMutexes"
OPERATIONS = "ReservationOperations"
METADATA = "ReservationMetadata"
SCHEDULE_READY_DOCUMENT = "scheduleV2"
SCHEDULE_SCHEMA_VERSION = 2
MIN_RESERVATION_DURATION = timedelta(minutes=10)
OPERATION_RETENTION = timedelta(days=30)
CANCELLED_STATUSES = {"cancelled", "canceled", "취소", "거절"}


class ReservationCommandError(Exception):
    """A safe, structured command failure suitable for an API response."""

    def __init__(self, code: str, message: str, **details: Any) -> None:
        super().__init__(message)
        self.code = code
        self.details = details

    def as_result(self) -> Dict[str, Any]:
        return {"ok": False, "code": self.code, "message": str(self), **self.details}


def reservation_command_http_status(error: ReservationCommandError) -> int:
    if error.code in {"room_conflict", "user_conflict", "reservation_exists", "reservation_changed"}:
        return 409
    if error.code in {"not_found", "reservation_cancelled"}:
        return 404
    if error.code == "forbidden":
        return 403
    if error.code == "unauthenticated":
        return 401
    if error.code in {"contention", "schedule_not_ready", "room_configuration", "schedule_corrupt"}:
        return 503
    return 400


def as_kst(value: Any) -> datetime:
    """Parse an ISO datetime or normalize a datetime to Korea Standard Time."""
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    else:
        raise ReservationCommandError("invalid_time", "예약 시간을 확인해 주세요.")
    return (parsed.replace(tzinfo=KST) if parsed.tzinfo is None else parsed.astimezone(KST))


def _legacy_time(value: Any) -> Optional[datetime]:
    """Read the established Korean display format as well as ISO legacy data."""
    if not value:
        return None
    if isinstance(value, datetime):
        return as_kst(value)
    try:
        return as_kst(value)
    except (ValueError, ReservationCommandError):
        pass
    return parse_korean_time(value)


def reservation_interval(data: Mapping[str, Any]) -> Tuple[Optional[datetime], Optional[datetime]]:
    """Return a reservation interval without requiring a migration."""
    start = _legacy_time(data.get("startTimestamp")) or _legacy_time(data.get("startTime"))
    end = _legacy_time(data.get("endTimestamp")) or _legacy_time(data.get("endTime"))
    return start, end


def kst_date_keys(start: datetime, end: datetime) -> List[str]:
    """KST date keys touched by a half-open interval (end midnight is excluded)."""
    start, end = as_kst(start), as_kst(end)
    if end <= start:
        raise ReservationCommandError("invalid_time_range", "종료 시간은 시작 시간 이후여야 합니다.")
    final_day = (end - timedelta(microseconds=1)).date()
    day = start.date()
    keys: List[str] = []
    while day <= final_day:
        keys.append(day.isoformat())
        day += timedelta(days=1)
    return keys


def _hashed_identity(value: str) -> str:
    return hashlib.sha256(str(value).encode("utf-8")).hexdigest()[:32]


def mutex_document_ids(
    room_ids_and_ranges: Iterable[Tuple[str, datetime, datetime]],
    uid: str,
    user_id: Optional[str] = None,
) -> List[str]:
    """Stable schedule document IDs for every room and user identity day.

    ``uid`` is the authority identity. ``user_id`` is also indexed when it is
    available so reservations created before ``ownerUid`` was introduced keep
    participating in same-user conflict checks after the schedule migration.
    """
    identifiers = set()
    uid_key = _hashed_identity(uid)
    student_key = _hashed_identity(user_id) if str(user_id or "").strip() else None
    for room_id, start, end in room_ids_and_ranges:
        for date_key in kst_date_keys(start, end):
            identifiers.add("room:%s:%s" % (str(room_id), date_key))
            identifiers.add("uid:%s:%s" % (uid_key, date_key))
            if student_key:
                identifiers.add("student:%s:%s" % (student_key, date_key))
    return sorted(identifiers)


def schedule_entry_key(reservation_id: str) -> str:
    """Return a Firestore-map-safe, stable key for a reservation entry."""
    return hashlib.sha256(str(reservation_id).encode("utf-8")).hexdigest()


def _snapshot_data(snapshot: Any) -> Optional[Dict[str, Any]]:
    if snapshot is None or not getattr(snapshot, "exists", False):
        return None
    return dict(snapshot.to_dict() or {})


def _transaction_get_one(transaction: Any, document_ref: Any) -> Any:
    """Support both Firestore's one-item generator and lightweight test fakes."""
    result = transaction.get(document_ref)
    if hasattr(result, "exists"):
        return result
    return next(iter(result), None)


def _fingerprint(value: Mapping[str, Any]) -> str:
    def normalise(item: Any) -> Any:
        if isinstance(item, datetime):
            return as_kst(item).isoformat()
        if isinstance(item, Mapping):
            return {str(key): normalise(item[key]) for key in sorted(item, key=str)}
        if isinstance(item, (list, tuple)):
            return [normalise(entry) for entry in item]
        return item

    encoded = json.dumps(normalise(value), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class _PreparedCommand:
    action: str
    request_id: str
    user_id: str
    target_id: Optional[str]
    room_id: Optional[str]
    start: Optional[datetime]
    end: Optional[datetime]
    reservation_fields: Dict[str, Any]
    fingerprint: str


class ReservationCommandService:
    """Execute atomic create/change/cancel commands against Firestore.

    ``transaction_runner`` receives a callback taking one transaction.  For
    example, a fake runner can simply call ``callback(fake_transaction)``.
    Production callers normally omit it and let the service open Firestore's
    optimistic transaction.
    """

    def __init__(
        self,
        db: Any,
        transaction_runner: Optional[Callable[[Callable[[Any], Dict[str, Any]]], Dict[str, Any]]] = None,
        now: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self.db = db
        self.transaction_runner = transaction_runner
        self.now = now or (lambda: datetime.now(KST))

    def create(self, command: Mapping[str, Any], auth_uid: str, user_id: Optional[str] = None) -> Dict[str, Any]:
        return self.execute("create", command, auth_uid, user_id)

    def change(self, command: Mapping[str, Any], auth_uid: str, user_id: Optional[str] = None) -> Dict[str, Any]:
        return self.execute("change", command, auth_uid, user_id)

    def cancel(self, command: Mapping[str, Any], auth_uid: str, user_id: Optional[str] = None) -> Dict[str, Any]:
        return self.execute("cancel", command, auth_uid, user_id)

    def execute(self, action: str, command: Mapping[str, Any], auth_uid: str, user_id: Optional[str] = None) -> Dict[str, Any]:
        if not str(auth_uid or "").strip():
            raise ReservationCommandError("unauthenticated", "로그인이 필요합니다.")
        prepared = self._prepare(action, command, user_id or auth_uid, auth_uid)
        callback = lambda transaction: self._execute_in_transaction(transaction, prepared, str(auth_uid))
        if self.transaction_runner:
            return self.transaction_runner(callback)
        return self._run_firestore_transaction(callback)

    def _prepare(self, action: str, command: Mapping[str, Any], user_id: str, auth_uid: str) -> _PreparedCommand:
        action = str(action).lower().strip()
        if action not in {"create", "change", "cancel"}:
            raise ReservationCommandError("invalid_action", "지원하지 않는 예약 작업입니다.")
        request_id = str(command.get("requestId") or "").strip()
        if not request_id:
            raise ReservationCommandError("missing_request_id", "예약 요청 ID가 필요합니다.")
        target_id = str(command.get("reservationId") or command.get("targetReservationId") or "").strip() or None
        if action in {"change", "cancel"} and not target_id:
            raise ReservationCommandError("missing_reservation_id", "예약 ID가 필요합니다.")

        room_id: Optional[str] = None
        start: Optional[datetime] = None
        end: Optional[datetime] = None
        fields: Dict[str, Any] = {}
        if action == "create":
            raw_reservation = command.get("reservation")
            source = dict(raw_reservation) if isinstance(raw_reservation, Mapping) else dict(command)
            room_id = str(source.get("roomID") or source.get("room") or "").strip()
            if not room_id:
                raise ReservationCommandError("missing_room", "강의실 정보가 필요합니다.")
            start = self._required_time(source.get("startTime"), "startTime")
            end_value = source.get("endTime")
            if end_value is None:
                try:
                    end = start + timedelta(minutes=int(source["duration"]))
                except (KeyError, TypeError, ValueError):
                    raise ReservationCommandError("invalid_time", "예약 종료 시간을 확인해 주세요.")
            else:
                end = self._required_time(end_value, "endTime")
            fields = self._reservation_fields(source, room_id, start, end, user_id, auth_uid)
        elif action == "change":
            raw_patch = command.get("patch")
            fields = dict(raw_patch) if isinstance(raw_patch, Mapping) else {
                key: value
                for key, value in command.items()
                if key not in {"requestId", "reservationId", "targetReservationId"}
            }

        fingerprint_input = {"action": action, "authUid": auth_uid, "userId": user_id, "command": dict(command)}
        return _PreparedCommand(action, request_id, user_id, target_id, room_id, start, end, fields, _fingerprint(fingerprint_input))

    @staticmethod
    def _required_time(value: Any, field_name: str) -> datetime:
        parsed = _legacy_time(value)
        if parsed is None:
            raise ReservationCommandError("invalid_time", f"{field_name} 값을 확인해 주세요.")
        return parsed

    def _validate_interval(self, room_id: str, start: datetime, end: datetime) -> None:
        if not is_canonical_room_id(room_id):
            raise ReservationCommandError("invalid_room", "강의실 ID는 네 자리 표준 형식이어야 합니다.")
        if end <= start:
            raise ReservationCommandError("invalid_time_range", "종료 시간은 시작 시간 이후여야 합니다.")
        if end - start < MIN_RESERVATION_DURATION:
            raise ReservationCommandError("invalid_duration", "예약 시간은 최소 10분이어야 합니다.")
        if end - start > timedelta(hours=6):
            raise ReservationCommandError("invalid_duration", "예약 시간은 최대 6시간까지 가능합니다.")
        if start <= as_kst(self.now()):
            raise ReservationCommandError("past_time", "예약 시작 시간은 현재 시간 이후여야 합니다.")

    def _reservation_fields(
        self, command: Mapping[str, Any], room_id: str, start: datetime, end: datetime, user_id: str, auth_uid: str
    ) -> Dict[str, Any]:
        # These are the existing Reservations schema fields.  No slot/date
        # index is embedded in a reservation document; mutexes live elsewhere.
        return {
            "documentId": "",
            "roomID": room_id,
            "startTime": format_korean_time(start),
            "endTime": format_korean_time(end),
            "eventName": command.get("eventName", "예약"),
            "eventDescription": command.get("eventDescription", ""),
            "eventTarget": command.get("eventTarget", ""),
            "eventParticipants": self._participants(command.get("eventParticipants")),
            "status": command.get("status", "대기"),
            "userID": user_id,
            "ownerUid": auth_uid,
        }

    @staticmethod
    def _participants(value: Any) -> int:
        match = re.search(r"\d+", str(value or ""))
        participants = int(match.group()) if match else 0
        if participants <= 0:
            raise ReservationCommandError("invalid_participants", "이용 인원은 1명 이상이어야 합니다.")
        return participants

    def _operation_ref(self, uid: str, request_id: str) -> Any:
        digest = hashlib.sha256((uid + "\0" + request_id).encode("utf-8")).hexdigest()
        return self.db.collection(OPERATIONS).document(digest)

    def _created_reservation_id(self, uid: str, request_id: str, requested_id: Optional[str]) -> str:
        return requested_id or ("cmd-" + self._operation_ref(uid, request_id).id[:24])

    def _check_replayed_reservation(
        self, tx: Any, saved: Mapping[str, Any], auth_uid: str, user_id: str
    ) -> None:
        ref = self.db.collection(RESERVATIONS).document(saved["documentId"])
        current = _snapshot_data(_transaction_get_one(tx, ref))
        if current is not None and (current.get("ownerUid") != auth_uid or current.get("userID") != user_id):
            raise ReservationCommandError("forbidden", "본인의 예약만 확인할 수 있습니다.")
        if current is None or str(current.get("status")).lower() in CANCELLED_STATUSES:
            raise ReservationCommandError("reservation_cancelled", "이미 취소되었거나 거절된 예약입니다.")

        # documentId is populated on the receipt, but blank in the stored document.
        # Legacy timestamp fields can override the display times used by the app.
        if any(current.get(key) != value for key, value in saved.items() if key != "documentId") or (
            reservation_interval(current) != reservation_interval(saved)
        ):
            raise ReservationCommandError("reservation_changed", "예약이 변경되었습니다. 내 예약에서 확인해 주세요.")

    def _execute_in_transaction(self, tx: Any, prepared: _PreparedCommand, auth_uid: str) -> Dict[str, Any]:
        operation_ref = self._operation_ref(auth_uid, prepared.request_id)
        operation = _snapshot_data(_transaction_get_one(tx, operation_ref))
        if operation:
            if operation.get("fingerprint") != prepared.fingerprint:
                raise ReservationCommandError("idempotency_mismatch", "같은 요청 ID를 다른 예약에 사용할 수 없습니다.")
            result = dict(operation["result"])
            if prepared.action in {"create", "change"}:
                self._check_replayed_reservation(tx, result["reservation"], auth_uid, prepared.user_id)
            return result

        ready_ref = self.db.collection(METADATA).document(SCHEDULE_READY_DOCUMENT)
        ready = _snapshot_data(_transaction_get_one(tx, ready_ref)) or {}
        if ready.get("ready") is not True or ready.get("schemaVersion") != SCHEDULE_SCHEMA_VERSION:
            raise ReservationCommandError(
                "schedule_not_ready",
                "예약 시스템을 안전하게 준비하고 있습니다. 잠시 후 다시 시도해 주세요.",
            )

        target_ref = (
            self.db.collection(RESERVATIONS).document(prepared.target_id)
            if prepared.target_id and prepared.action != "create"
            else None
        )
        target = _snapshot_data(_transaction_get_one(tx, target_ref)) if target_ref else None
        if target_ref and not target:
            raise ReservationCommandError("not_found", "예약을 찾을 수 없습니다.")
        if target and not self._is_owner(target, auth_uid, prepared.user_id):
            raise ReservationCommandError("forbidden", "본인의 예약만 변경하거나 취소할 수 있습니다.")

        final_room_id = prepared.room_id
        final_start = prepared.start
        final_end = prepared.end
        final_fields = dict(prepared.reservation_fields)
        if prepared.action == "change":
            assert target is not None
            merged = dict(target)
            merged.update({key: value for key, value in prepared.reservation_fields.items() if value is not None})
            final_room_id = str(merged.get("roomID") or merged.get("room") or "").strip()
            final_start = self._required_time(merged.get("startTime"), "startTime")
            final_end = self._required_time(merged.get("endTime"), "endTime")
            self._validate_interval(final_room_id, final_start, final_end)
            final_fields = self._reservation_fields(
                merged,
                final_room_id,
                final_start,
                final_end,
                prepared.user_id,
                auth_uid,
            )

        created_reservation_id: Optional[str] = None
        create_exists = None
        if prepared.action == "create":
            # An authenticated replay above must still work after the original slot starts.
            assert final_room_id and final_start and final_end
            self._validate_interval(final_room_id, final_start, final_end)
            created_reservation_id = self._created_reservation_id(auth_uid, prepared.request_id, prepared.target_id)
            create_ref = self.db.collection(RESERVATIONS).document(created_reservation_id)
            create_exists = _snapshot_data(_transaction_get_one(tx, create_ref))

        affected: List[Tuple[str, datetime, datetime]] = []
        if final_start and final_end and final_room_id:
            affected.append((final_room_id, final_start, final_end))
        if target:
            old_start, old_end = reservation_interval(target)
            old_room = str(target.get("roomID") or target.get("room") or "").strip()
            if not old_room or not old_start or not old_end or old_end <= old_start:
                raise ReservationCommandError("invalid_existing_reservation", "기존 예약의 시간 정보를 확인할 수 없습니다.")
            affected.append((old_room, old_start, old_end))

        schedule_ids = mutex_document_ids(affected, auth_uid, prepared.user_id)
        schedule_refs = {
            schedule_id: self.db.collection(MUTEXES).document(schedule_id)
            for schedule_id in schedule_ids
        }
        schedule_entries: Dict[str, Dict[str, Dict[str, Any]]] = {}
        for schedule_id in schedule_ids:
            schedule_data = _snapshot_data(_transaction_get_one(tx, schedule_refs[schedule_id]))
            if schedule_data and schedule_data.get("schemaVersion") != SCHEDULE_SCHEMA_VERSION:
                raise ReservationCommandError(
                    "schedule_corrupt",
                    "예약 일정 데이터가 아직 준비되지 않았습니다. 잠시 후 다시 시도해 주세요.",
                )
            raw_entries = (schedule_data or {}).get("entries", {})
            if not isinstance(raw_entries, Mapping):
                raise ReservationCommandError("schedule_corrupt", "예약 일정 데이터를 확인할 수 없습니다.")
            schedule_entries[schedule_id] = {
                str(key): dict(value)
                for key, value in raw_entries.items()
                if isinstance(value, Mapping)
            }

        final_schedule_ids: set[str] = set()
        final_room_schedule_ids: set[str] = set()
        final_user_schedule_ids: set[str] = set()
        if final_room_id and final_start and final_end:
            final_schedule_ids = set(
                mutex_document_ids(
                    [(final_room_id, final_start, final_end)],
                    auth_uid,
                    prepared.user_id,
                )
            )
            final_room_schedule_ids = {
                schedule_id for schedule_id in final_schedule_ids if schedule_id.startswith("room:")
            }
            final_user_schedule_ids = final_schedule_ids.difference(final_room_schedule_ids)

        excluded_id = prepared.target_id if prepared.action == "change" else None
        if prepared.action in {"create", "change"}:
            assert final_start and final_end and final_room_id
            self._validate_room_capacity(
                tx,
                final_room_id,
                self._participants(final_fields.get("eventParticipants")),
            )
            conflict = self._find_schedule_conflict(
                schedule_entries,
                final_room_schedule_ids,
                final_start,
                final_end,
                excluded_id,
            )
            if conflict:
                raise ReservationCommandError(
                    "room_conflict",
                    "해당 시간에 이미 강의실이 예약되어 있습니다.",
                    reservationId=conflict,
                )
            conflict = self._find_schedule_conflict(
                schedule_entries,
                final_user_schedule_ids,
                final_start,
                final_end,
                excluded_id,
            )
            if conflict:
                raise ReservationCommandError(
                    "user_conflict",
                    "같은 시간대에 이미 예약하신 기록이 있습니다.",
                    reservationId=conflict,
                )

        reservation_id = prepared.target_id or created_reservation_id
        if not reservation_id:
            raise ReservationCommandError("invalid_reservation", "예약 ID를 확인할 수 없습니다.")

        if prepared.action in {"change", "cancel"}:
            target_entry_key = schedule_entry_key(reservation_id)
            for entries in schedule_entries.values():
                entries.pop(target_entry_key, None)
                for key, entry in list(entries.items()):
                    if str(entry.get("reservationId") or "") == reservation_id:
                        entries.pop(key, None)

        if prepared.action in {"create", "change"}:
            assert final_start and final_end and final_room_id
            entry = self._reservation_schedule_entry(
                reservation_id,
                final_room_id,
                final_start,
                final_end,
                final_fields,
                auth_uid,
                prepared.user_id,
            )
            entry_key = schedule_entry_key(reservation_id)
            for schedule_id in final_schedule_ids:
                schedule_entries[schedule_id][entry_key] = entry

        revision_time = as_kst(self.now()).isoformat()
        for schedule_id in schedule_ids:
            scope, scope_key, date_key = schedule_id.split(":", 2)
            tx.set(
                schedule_refs[schedule_id],
                {
                    "schemaVersion": SCHEDULE_SCHEMA_VERSION,
                    "scope": scope,
                    "scopeKey": scope_key,
                    "date": date_key,
                    "entries": schedule_entries[schedule_id],
                    "revision": revision_time,
                    "updatedBy": auth_uid,
                },
                # Replace the complete index map, including removals, without dropping metadata.
                merge=["schemaVersion", "scope", "scopeKey", "date", "entries", "revision", "updatedBy"],
            )

        if prepared.action == "cancel":
            assert target_ref and prepared.target_id
            tx.delete(target_ref)
            result = {"ok": True, "operation": "cancel", "reservationId": prepared.target_id}
        elif prepared.action == "change":
            assert target_ref and prepared.target_id and final_start and final_end
            stored = dict(final_fields)
            # Preserve legacy timestamp fields when present, but keep them in
            # sync so future readers never prefer stale values over startTime.
            if "startTimestamp" in (target or {}):
                stored["startTimestamp"] = final_start
            if "endTimestamp" in (target or {}):
                stored["endTimestamp"] = final_end
            tx.set(target_ref, stored, merge=True)
            returned = dict(stored)
            returned["documentId"] = prepared.target_id
            result = {"ok": True, "operation": "change", "reservation": returned}
        else:
            assert created_reservation_id is not None
            reservation_ref = self.db.collection(RESERVATIONS).document(created_reservation_id)
            if create_exists:
                raise ReservationCommandError("reservation_exists", "이미 처리된 예약입니다.")
            created = dict(final_fields)
            tx.set(reservation_ref, created)
            returned = dict(created)
            returned["documentId"] = created_reservation_id
            result = {"ok": True, "operation": "create", "reservation": returned}

        tx.set(
            operation_ref,
            {
                "fingerprint": prepared.fingerprint,
                "result": result,
                "completedAt": revision_time,
                # Configure Firestore TTL for ReservationOperations.expiresAt.
                # Until then this remains useful cleanup metadata.
                "expiresAt": as_kst(self.now()) + OPERATION_RETENTION,
            },
        )
        return result

    def _validate_room_capacity(self, tx: Any, room_id: str, participants: int) -> None:
        # Room documents historically used opaque IDs, so canonical roomID is
        # resolved through the normalized schema field. This query is safe in
        # the transaction: the room catalog is server-only and is never
        # written by reservation commands.
        room_collection = self.db.collection("rooms")
        matches = list(tx.get(room_collection.where("roomID", "==", room_id)))
        if not matches:
            direct = _transaction_get_one(tx, room_collection.document(room_id))
            if direct and getattr(direct, "exists", False):
                matches = [direct]
        if len(matches) != 1:
            raise ReservationCommandError("invalid_room", "존재하는 강의실을 선택해 주세요.")
        room_data = _snapshot_data(matches[0]) or {}
        capacity = coerce_capacity(room_data.get("capacity"))
        if capacity <= 0:
            raise ReservationCommandError(
                "room_configuration",
                "강의실 수용 인원 정보를 확인할 수 없습니다.",
            )
        if participants > capacity:
            raise ReservationCommandError(
                "capacity_exceeded",
                f"{room_id} 강의실의 최대 수용 인원은 {capacity}명입니다.",
            )

    @staticmethod
    def _reservation_schedule_entry(
        reservation_id: str,
        room_id: str,
        start: datetime,
        end: datetime,
        fields: Mapping[str, Any],
        auth_uid: str,
        user_id: str,
    ) -> Dict[str, Any]:
        return {
            "reservationId": reservation_id,
            "roomID": room_id,
            "ownerUid": auth_uid,
            "userID": user_id,
            "startTime": as_kst(start).isoformat(),
            "endTime": as_kst(end).isoformat(),
            "status": fields.get("status", "대기"),
        }

    @staticmethod
    def _find_schedule_conflict(
        schedules: Mapping[str, Mapping[str, Mapping[str, Any]]],
        schedule_ids: Iterable[str],
        start: datetime,
        end: datetime,
        excluded_id: Optional[str],
    ) -> Optional[str]:
        seen = set()
        for schedule_id in sorted(schedule_ids):
            for key, data in schedules.get(schedule_id, {}).items():
                reservation_id = str(data.get("reservationId") or key)
                if reservation_id in seen or reservation_id == excluded_id:
                    continue
                seen.add(reservation_id)
                if str(data.get("status") or "").lower() in CANCELLED_STATUSES:
                    continue
                other_start, other_end = reservation_interval(data)
                if other_start and other_end and start < other_end and end > other_start:
                    return reservation_id
        return None

    @staticmethod
    def _is_owner(data: Mapping[str, Any], auth_uid: str, user_id: str) -> bool:
        # Prefer authenticated UID; old Reservations only had userID.
        owner_uid = str(data.get("ownerUid") or "").strip()
        return owner_uid == auth_uid if owner_uid else str(data.get("userID") or "") == str(user_id)

    def _run_firestore_transaction(self, callback: Callable[[Any], Dict[str, Any]]) -> Dict[str, Any]:
        if hasattr(self.db, "run_transaction"):
            return self.db.run_transaction(callback)
        try:
            from firebase_admin import firestore
        except ImportError as error:  # pragma: no cover - production integration guard
            raise RuntimeError("Provide transaction_runner when firebase-admin is unavailable") from error

        # Firestore's server transaction runner retries contention, but its
        # fixed cadence can keep two lock-upgrade contenders synchronized (the
        # emulator exposes this reliably). Use one SDK attempt at a time and a
        # bounded full-jitter outer retry. Domain/validation errors bypass this
        # path and are never retried.
        max_attempts = 8
        last_error: Optional[BaseException] = None
        for attempt in range(max_attempts):
            transaction = self.db.transaction(max_attempts=1)

            @firestore.transactional
            def run(tx: Any) -> Dict[str, Any]:
                return callback(tx)

            try:
                return run(transaction)
            except Exception as error:
                if not self._is_retryable_transaction_error(error):
                    raise
                last_error = error
                if attempt + 1 >= max_attempts:
                    break
                ceiling = min(0.8, 0.05 * (2 ** attempt))
                time.sleep(random.uniform(0.01, ceiling))

        raise ReservationCommandError(
            "contention",
            "예약 요청이 동시에 처리되고 있습니다. 잠시 후 다시 시도해 주세요.",
        ) from last_error

    @staticmethod
    def _is_retryable_transaction_error(error: BaseException) -> bool:
        current: Optional[BaseException] = error
        while current is not None:
            name = current.__class__.__name__.lower()
            if name in {"aborted", "deadlineexceeded", "serviceunavailable"}:
                return True
            details = str(current).lower()
            if "transaction lock timeout" in details or "failed to commit transaction" in details:
                return True
            current = current.__cause__ or current.__context__
        return False
