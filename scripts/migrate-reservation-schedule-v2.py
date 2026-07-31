#!/usr/bin/env python3
"""Rebuild the ReservationMutexes v2 schedule index from active Reservations.

The script is deliberately dry-run by default.  ``--apply`` is a cutover: it
first validates every active reservation, then writes the complete desired
schedule, verifies it, and only then publishes ReservationMetadata/scheduleV2
as ready.  It never contacts Firestore unless ``main`` is invoked.
"""

from __future__ import annotations

import argparse
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
import hashlib
import json
from pathlib import Path
import sys
from typing import Any, DefaultDict, Dict, Iterable, List, Mapping, Sequence, Tuple


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "functions"))

from reservation_command_service import (  # noqa: E402
    KST,
    MIN_RESERVATION_DURATION,
    kst_date_keys,
    reservation_interval,
    schedule_entry_key,
)
from reservation_utils import is_canonical_room_id  # noqa: E402


MUTEXES = "ReservationMutexes"
METADATA = "ReservationMetadata"
METADATA_ID = "scheduleV2"
SCHEMA_VERSION = 2
MAX_BATCH_WRITES = 500
ACTIVE_EXCLUDED_STATUSES = {"cancelled", "canceled", "취소", "거절"}
SCHEDULE_PREFIXES = ("room:", "uid:", "student:")


@dataclass(frozen=True)
class InvalidReservation:
    reservation_id: str
    reason: str


@dataclass(frozen=True)
class SchedulePlan:
    documents: Dict[str, Dict[str, Any]]
    active_count: int
    invalid: Tuple[InvalidReservation, ...]


def stable_hash(value: Any) -> str:
    """Return a document/key-safe, non-reversible identifier."""
    return hashlib.sha256(str(value).encode("utf-8")).hexdigest()[:32]


def entry_key(reservation_id: Any) -> str:
    """Do not use reservation IDs directly as Firestore map keys."""
    return schedule_entry_key(str(reservation_id))


def active_reservation(data: Mapping[str, Any]) -> bool:
    return str(data.get("status") or "").strip().lower() not in ACTIVE_EXCLUDED_STATUSES


def iso_kst(value: datetime) -> str:
    value = value.replace(tzinfo=KST) if value.tzinfo is None else value.astimezone(KST)
    return value.isoformat()


def validate_active_reservation(reservation_id: str, data: Mapping[str, Any]) -> Tuple[str, datetime, datetime, str, str]:
    """Return the normalized legacy row or raise ValueError with an audit reason."""
    room_id = str(data.get("roomID") or data.get("room") or "").strip()
    if not is_canonical_room_id(room_id):
        raise ValueError("roomID is not a canonical four-digit ID")
    start, end = reservation_interval(data)
    if not start or not end:
        raise ValueError("startTime/endTime could not be parsed")
    if end <= start:
        raise ValueError("interval is not half-open (end must be after start)")
    if end - start < MIN_RESERVATION_DURATION:
        raise ValueError("interval is shorter than the 10-minute minimum")
    owner_uid = str(data.get("ownerUid") or "").strip()
    user_id = str(data.get("userID") or "").strip()
    if not user_id:
        raise ValueError("userID is blank")
    return room_id, start, end, owner_uid, user_id


def schedule_document_id(scope: str, key: str, day: str) -> str:
    return f"{scope}:{key}:{day}"


def build_schedule_plan(
    rows: Iterable[Tuple[str, Mapping[str, Any]]],
    now: datetime | None = None,
) -> SchedulePlan:
    """Build fully authoritative daily schedule documents without Firestore access."""
    cutoff = now or datetime.now(KST)
    cutoff = cutoff.replace(tzinfo=KST) if cutoff.tzinfo is None else cutoff.astimezone(KST)
    schedules: DefaultDict[str, Dict[str, Any]] = defaultdict(dict)
    invalid: List[InvalidReservation] = []
    active_count = 0
    for reservation_id, data in rows:
        if not active_reservation(data):
            continue
        raw_start, raw_end = reservation_interval(data)
        if raw_start and raw_end and max(raw_start, raw_end) <= cutoff:
            # Historical malformed rows remain visible in reservation history,
            # but cannot affect any future booking and must not block cutover.
            continue
        try:
            room_id, start, end, owner_uid, user_id = validate_active_reservation(reservation_id, data)
        except ValueError as error:
            invalid.append(InvalidReservation(str(reservation_id), str(error)))
            continue
        # Past reservations remain untouched in Reservations for history and
        # reviews, but they cannot conflict with a future command and do not
        # need permanent schedule documents.
        if end <= cutoff:
            continue
        active_count += 1

        entry = {
            "reservationId": str(reservation_id),
            "roomID": room_id,
            "ownerUid": owner_uid,
            "userID": user_id,
            "startTime": iso_kst(start),
            "endTime": iso_kst(end),
            "status": data.get("status"),
        }
        safe_key = entry_key(reservation_id)
        for day in kst_date_keys(start, end):
            scopes = [
                ("room", room_id),
                ("student", stable_hash(user_id)),
            ]
            if owner_uid:
                scopes.append(("uid", stable_hash(owner_uid)))
            for scope, scope_key in scopes:
                document_id = schedule_document_id(scope, scope_key, day)
                existing = schedules[document_id].get(safe_key)
                if existing and existing != entry:
                    invalid.append(InvalidReservation(str(reservation_id), "hashed entry-key collision"))
                schedules[document_id][safe_key] = entry

    documents = {
        document_id: {
            "schemaVersion": SCHEMA_VERSION,
            "scope": document_id.split(":", 1)[0],
            "scopeKey": document_id.split(":", 2)[1],
            "date": document_id.rsplit(":", 1)[1],
            "entries": dict(sorted(entries.items())),
        }
        for document_id, entries in sorted(schedules.items())
    }
    overlap_pairs = set()
    for document_id, document in documents.items():
        intervals = sorted(
            (
                datetime.fromisoformat(entry["startTime"]),
                datetime.fromisoformat(entry["endTime"]),
                str(entry["reservationId"]),
            )
            for entry in document["entries"].values()
        )
        latest_end = None
        latest_id = None
        for start, end, reservation_id in intervals:
            if latest_end is not None and start < latest_end:
                pair = tuple(sorted((str(latest_id), reservation_id)))
                if pair not in overlap_pairs:
                    overlap_pairs.add(pair)
                    invalid.append(
                        InvalidReservation(
                            reservation_id,
                            f"overlaps Reservations/{latest_id} in {document_id}",
                        )
                    )
            if latest_end is None or end > latest_end:
                latest_end = end
                latest_id = reservation_id
        encoded_size = len(json.dumps(document, ensure_ascii=False).encode("utf-8"))
        if encoded_size > 900_000:
            invalid.append(
                InvalidReservation(
                    document_id,
                    f"schedule document is too large ({encoded_size} bytes)",
                )
            )
    return SchedulePlan(documents, active_count, tuple(invalid))


def is_schedule_document_id(document_id: str) -> bool:
    # Keys are controlled by this script: scope:key(4-digit or 32 hex):YYYY-MM-DD.
    import re

    return bool(re.fullmatch(r"room:[1-9]\d{3}:\d{4}-\d{2}-\d{2}", document_id) or re.fullmatch(
        r"(?:uid|user|student):[0-9a-f]{32}:\d{4}-\d{2}-\d{2}", document_id
    ))


def batched(items: Sequence[Any], size: int = MAX_BATCH_WRITES) -> Iterable[Sequence[Any]]:
    for offset in range(0, len(items), size):
        yield items[offset : offset + size]


def apply_schedule_plan(db: Any, plan: SchedulePlan) -> Tuple[int, int]:
    """Write desired schedules and remove only recognized stale schedule documents."""
    expected = plan.documents
    existing = {document.id: document.reference for document in db.collection(MUTEXES).stream() if is_schedule_document_id(document.id)}
    operations: List[Tuple[str, Any, Any]] = []
    for document_id, fields in expected.items():
        operations.append(("set", db.collection(MUTEXES).document(document_id), fields))
    for document_id, reference in existing.items():
        if document_id not in expected:
            operations.append(("delete", reference, None))

    for chunk in batched(operations):
        batch = db.batch()
        for action, reference, fields in chunk:
            if action == "set":
                batch.set(reference, fields)  # overwrite legacy revision-only documents
            else:
                batch.delete(reference)
        batch.commit()
    return len(expected), len(existing.keys() - expected.keys())


def verify_schedule_plan(db: Any, plan: SchedulePlan) -> bool:
    """Read back exact v2 fields before making the cutover discoverable."""
    actual_ids = {
        document.id
        for document in db.collection(MUTEXES).stream()
        if is_schedule_document_id(document.id)
    }
    if actual_ids != set(plan.documents):
        return False
    for document_id, expected in plan.documents.items():
        snapshot = db.collection(MUTEXES).document(document_id).get()
        actual = snapshot.to_dict() if snapshot.exists else None
        if actual != expected:
            return False
    return True


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Dry-run-first ReservationMutexes v2 schedule backfill")
    parser.add_argument("--project", default="pickdreamtest")
    parser.add_argument("--apply", action="store_true", help="write schedules after all active rows validate")
    args = parser.parse_args(argv)

    # Import lazily so pure planner tests do not require firebase-admin.
    import firebase_admin
    from firebase_admin import firestore

    if not firebase_admin._apps:
        firebase_admin.initialize_app(options={"projectId": args.project})
    db = firestore.client()
    metadata = db.collection(METADATA).document(METADATA_ID)
    if args.apply:
        # Close the transaction gate before the authoritative scan. Commands
        # read this document inside their transaction, so an in-flight command
        # that observed the old version is retried and then rejected. Deploy
        # the server-only Reservations rules before this cutover so legacy app
        # clients cannot bypass the gate.
        metadata.set({"schemaVersion": SCHEMA_VERSION, "ready": False}, merge=True)
    rows = [(document.id, document.to_dict() or {}) for document in db.collection("Reservations").stream()]
    plan = build_schedule_plan(rows)
    mode = "APPLY" if args.apply else "DRY RUN"
    print(f"[{mode}] active={plan.active_count} schedules={len(plan.documents)} invalid={len(plan.invalid)}")
    for item in plan.invalid:
        print(f"INVALID Reservations/{item.reservation_id}: {item.reason}")
    if plan.invalid:
        print(
            "No schedule documents were changed; the ready flag remains false for safety."
            if args.apply
            else "No schedule documents or ready flag were changed.",
            file=sys.stderr,
        )
        return 2
    if not args.apply:
        print("No data was changed. Re-run with --apply after reviewing this report.")
        return 0

    written, deleted = apply_schedule_plan(db, plan)
    if not verify_schedule_plan(db, plan):
        print("Schedule read-back verification failed; ready flag remains false.", file=sys.stderr)
        return 3
    metadata.set(
        {
            "schemaVersion": SCHEMA_VERSION,
            "ready": True,
            "activeReservationCount": plan.active_count,
            "scheduleDocumentCount": written,
            "staleScheduleDocumentCount": deleted,
        },
        merge=True,
    )
    print(f"Cutover complete: wrote {written} schedules and removed {deleted} stale schedules.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
