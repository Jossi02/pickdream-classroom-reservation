"""Authenticated callable boundary for reservation mutations.

The command service owns persistence, idempotency, and reservation business
rules.  This module deliberately owns only untrusted callable input: it derives
the reservation owner from Firebase Auth, resolves the caller's student ID, and
normalizes public request payloads into the Reservation document shape.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import re
from typing import Any, Callable, Mapping, Optional

from firebase_functions import https_fn

from reservation_utils import KST, is_canonical_room_id, parse_korean_time


_RESERVATION_FIELDS = {
    "roomID",
    "eventName",
    "eventDescription",
    "eventTarget",
    "eventParticipants",
    "startTime",
    "endTime",
    "status",
}
_REQUIRED_RESERVATION_FIELDS = _RESERVATION_FIELDS
_ERROR_CODES = {
    "invalid-argument": https_fn.FunctionsErrorCode.INVALID_ARGUMENT,
    "not-found": https_fn.FunctionsErrorCode.NOT_FOUND,
    "already-exists": https_fn.FunctionsErrorCode.ALREADY_EXISTS,
    "permission-denied": https_fn.FunctionsErrorCode.PERMISSION_DENIED,
    "unauthenticated": https_fn.FunctionsErrorCode.UNAUTHENTICATED,
    "failed-precondition": https_fn.FunctionsErrorCode.FAILED_PRECONDITION,
    "aborted": https_fn.FunctionsErrorCode.ABORTED,
    "unavailable": https_fn.FunctionsErrorCode.UNAVAILABLE,
    "internal": https_fn.FunctionsErrorCode.INTERNAL,
}


@dataclass(frozen=True)
class ReservationCallableDependencies:
    """Collaborators supplied by production or a unit test.

    ``error_factory`` accepts a Firebase Functions error code and a message.
    Keeping it injectable means tests do not need a Firebase emulator or Admin
    SDK credentials.
    """

    db: Any
    create_reservation: Callable[..., Any]
    change_reservation: Callable[..., Any]
    cancel_reservation: Callable[..., Any]
    error_factory: Callable[[https_fn.FunctionsErrorCode, str], Exception]


def _https_error(code: https_fn.FunctionsErrorCode, message: str) -> https_fn.HttpsError:
    return https_fn.HttpsError(code, message)


def _production_dependencies() -> ReservationCallableDependencies:
    """Load Admin and command dependencies only when the callable is invoked."""
    from firebase_admin import firestore
    from reservation_command_service import ReservationCommandService

    db = firestore.client()

    def create_reservation(database: Any, *, uid: str, user_id: str, request_id: str, reservation: Mapping[str, Any]):
        return ReservationCommandService(database).create(
            {"requestId": request_id, "reservation": dict(reservation)}, uid, user_id
        )

    def change_reservation(
        database: Any,
        *,
        uid: str,
        user_id: str,
        request_id: str,
        reservation_id: str,
        patch: Mapping[str, Any],
    ):
        return ReservationCommandService(database).change(
            {
                "requestId": request_id,
                "reservationId": reservation_id,
                "patch": dict(patch),
            },
            uid,
            user_id,
        )

    def cancel_reservation(database: Any, *, uid: str, user_id: str, request_id: str, reservation_id: str):
        return ReservationCommandService(database).cancel(
            {"requestId": request_id, "reservationId": reservation_id}, uid, user_id
        )

    return ReservationCallableDependencies(
        db=db,
        create_reservation=create_reservation,
        change_reservation=change_reservation,
        cancel_reservation=cancel_reservation,
        error_factory=_https_error,
    )


def _error(
    dependencies: ReservationCallableDependencies,
    code: str,
    message: str,
) -> Exception:
    return dependencies.error_factory(
        _ERROR_CODES.get(code, https_fn.FunctionsErrorCode.INTERNAL), message
    )


def _require_nonempty_string(
    value: Any,
    field: str,
    dependencies: ReservationCallableDependencies,
) -> str:
    if not isinstance(value, str) or not value.strip():
        raise _error(dependencies, "invalid-argument", f"{field} is required.")
    return value.strip()


def _request_identity(
    request: Any, dependencies: ReservationCallableDependencies
) -> tuple[str, str]:
    auth = getattr(request, "auth", None)
    uid = getattr(auth, "uid", None)
    if not isinstance(uid, str) or not uid.strip():
        raise _error(dependencies, "unauthenticated", "Authentication is required.")
    uid = uid.strip()

    user_doc = dependencies.db.collection("User").document(uid).get()
    if not user_doc or not getattr(user_doc, "exists", False):
        raise _error(dependencies, "not-found", "User profile was not found.")
    user_data = user_doc.to_dict() or {}
    student_id = user_data.get("studentId") or user_data.get("userID")
    if not isinstance(student_id, (str, int)) or not str(student_id).strip():
        raise _error(
            dependencies,
            "failed-precondition",
            "User profile does not contain a student ID.",
        )
    return uid, str(student_id).strip()


def _parse_time(value: Any, field: str, dependencies: ReservationCallableDependencies) -> datetime:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            parsed = parse_korean_time(value)
    else:
        parsed = None
    if not isinstance(parsed, datetime):
        raise _error(dependencies, "invalid-argument", f"{field} must be a valid date-time.")
    return parsed.replace(tzinfo=parsed.tzinfo or KST)


def _parse_participants(value: Any, dependencies: ReservationCallableDependencies) -> int:
    participants: Optional[int] = None
    if isinstance(value, bool):
        participants = None
    elif isinstance(value, int):
        participants = value
    elif isinstance(value, float) and value.is_integer():
        participants = int(value)
    elif isinstance(value, str):
        match = re.fullmatch(r"\s*(\d+)\s*(?:명)?\s*", value)
        participants = int(match.group(1)) if match else None
    if participants is None or participants < 1:
        raise _error(
            dependencies,
            "invalid-argument",
            "reservation.eventParticipants must be a positive whole number.",
        )
    return participants


def _canonical_reservation(
    value: Any,
    uid: str,
    user_id: str,
    dependencies: ReservationCallableDependencies,
    *,
    require_all_fields: bool,
) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise _error(dependencies, "invalid-argument", "reservation must be an object.")

    unexpected = set(value).difference(_RESERVATION_FIELDS | {"ownerUid", "userID"})
    if unexpected:
        raise _error(
            dependencies,
            "invalid-argument",
            f"reservation contains unsupported fields: {', '.join(sorted(unexpected))}.",
        )
    if require_all_fields:
        missing = [field for field in sorted(_REQUIRED_RESERVATION_FIELDS) if field not in value]
        if missing:
            raise _error(
                dependencies,
                "invalid-argument",
                f"reservation is missing required fields: {', '.join(missing)}.",
            )

    result: dict[str, Any] = {"ownerUid": uid, "userID": user_id}
    if "roomID" in value:
        room_id = _require_nonempty_string(value["roomID"], "reservation.roomID", dependencies)
        if not is_canonical_room_id(room_id):
            raise _error(
                dependencies,
                "invalid-argument",
                "reservation.roomID must be a canonical four-digit room ID.",
            )
        result["roomID"] = room_id

    for field in ("eventName", "eventDescription", "eventTarget", "status"):
        if field in value:
            if not isinstance(value[field], str):
                raise _error(dependencies, "invalid-argument", f"reservation.{field} must be a string.")
            if field in {"eventName", "status"} and not value[field].strip():
                raise _error(dependencies, "invalid-argument", f"reservation.{field} is required.")
            result[field] = value[field].strip() if field in {"eventName", "status"} else value[field]

    if "eventParticipants" in value:
        result["eventParticipants"] = _parse_participants(
            value["eventParticipants"], dependencies
        )

    parsed_times: dict[str, datetime] = {}
    for field in ("startTime", "endTime"):
        if field in value:
            parsed_times[field] = _parse_time(value[field], f"reservation.{field}", dependencies)
            # Commands use an unambiguous transport representation and format
            # the established Korean display fields when persisting.
            result[field] = parsed_times[field].isoformat()
    if {"startTime", "endTime"}.issubset(parsed_times) and parsed_times["endTime"] <= parsed_times["startTime"]:
        raise _error(dependencies, "invalid-argument", "reservation.endTime must be after startTime.")

    return result


def _translate_command_error(
    error: Exception, dependencies: ReservationCallableDependencies
) -> Exception:
    """Turn the command layer's public errors into callable HttpsErrors."""
    # Deliberately duck-type here.  This keeps this boundary importable in unit
    # tests and compatible with the command service's small public error class.
    code = getattr(error, "code", None)
    if code is None:
        return error
    code_value = getattr(code, "value", code)
    if not isinstance(code_value, str):
        return error
    code_value = code_value.replace("_", "-")
    # Command errors deliberately communicate domain reasons rather than the
    # wire-level Functions vocabulary.  Preserve their safe messages while
    # translating to the corresponding callable category.
    if code_value in {"schedule-not-ready"}:
        code_value = "unavailable"
    elif code_value in {"schedule-corrupt"}:
        code_value = "internal"
    elif code_value == "contention":
        code_value = "aborted"
    elif code_value == "reservation-cancelled":
        code_value = "not-found"
    elif code_value in {
        "reservation-changed",
        "invalid-existing-reservation",
        "idempotency-mismatch",
        "capacity-exceeded",
        "room-configuration",
    }:
        code_value = "failed-precondition"
    elif code_value == "past-time" or code_value.startswith(("invalid-", "missing-")):
        code_value = "invalid-argument"
    elif code_value in {"room-conflict", "user-conflict", "reservation-exists"}:
        code_value = "already-exists"
    elif code_value == "forbidden":
        code_value = "permission-denied"
    message = getattr(error, "message", None) or str(error) or "Reservation command failed."
    return _error(dependencies, code_value, str(message))


def handle_reservation_mutation(
    request: Any,
    *,
    dependencies: Optional[ReservationCallableDependencies] = None,
) -> Any:
    """Validate one callable reservation mutation and execute its command."""
    dependencies = dependencies or _production_dependencies()
    uid, user_id = _request_identity(request, dependencies)
    data = getattr(request, "data", None)
    if not isinstance(data, dict):
        raise _error(dependencies, "invalid-argument", "Callable data must be an object.")

    operation = _require_nonempty_string(data.get("operation"), "operation", dependencies)
    if operation not in {"create", "change", "cancel"}:
        raise _error(dependencies, "invalid-argument", "operation must be create, change, or cancel.")
    request_id = _require_nonempty_string(data.get("requestId"), "requestId", dependencies)

    try:
        if operation == "create":
            reservation = _canonical_reservation(
                data.get("reservation"), uid, user_id, dependencies, require_all_fields=True
            )
            return dependencies.create_reservation(
                dependencies.db,
                uid=uid,
                user_id=user_id,
                request_id=request_id,
                reservation=reservation,
            )

        reservation_id = _require_nonempty_string(
            data.get("reservationId"), "reservationId", dependencies
        )
        if operation == "cancel":
            return dependencies.cancel_reservation(
                dependencies.db,
                uid=uid,
                user_id=user_id,
                request_id=request_id,
                reservation_id=reservation_id,
            )

        has_reservation = "reservation" in data
        has_patch = "patch" in data
        if has_reservation == has_patch:
            raise _error(
                dependencies,
                "invalid-argument",
                "change requires exactly one of reservation or patch.",
            )
        patch = _canonical_reservation(
            data.get("reservation") if has_reservation else data.get("patch"),
            uid,
            user_id,
            dependencies,
            require_all_fields=has_reservation,
        )
        # The command receives identity separately. Do not let a caller's
        # submitted owner fields become a patch on someone else's reservation.
        patch.pop("ownerUid", None)
        patch.pop("userID", None)
        if not patch:
            raise _error(dependencies, "invalid-argument", "patch must contain a reservation field.")
        return dependencies.change_reservation(
            dependencies.db,
            uid=uid,
            user_id=user_id,
            request_id=request_id,
            reservation_id=reservation_id,
            patch=patch,
        )
    except Exception as error:
        translated = _translate_command_error(error, dependencies)
        if translated is error:
            raise
        raise translated from error


@https_fn.on_call(invoker="public")
def reservation_mutation(request: https_fn.CallableRequest[Any]) -> Any:
    """Firebase callable export; re-export this symbol from ``main.py``."""
    return handle_reservation_mutation(request)
