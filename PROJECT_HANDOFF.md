# PickDream final project handoff

## Final status

PickDream is finalized as an Android-only classroom reservation application. Feature development is frozen as of 2026-07-31. Future changes should be limited to production incidents, security updates, dependency vulnerabilities, and compatibility fixes.

- Repository: `https://github.com/Jossi02/pickdream-classroom-reservation`
- Main branch: `main`
- Firebase project: contributor supplied; no personal project is configured in Git
- Android package: `com.example.pick_dream`
- Backend runtime: Firebase Functions Gen2, Python 3.12

Fresh installations should follow [`SETUP.md`](SETUP.md) and use only contributor-owned credentials.

## Supported product scope

- Firebase Authentication login and optional automatic login
- Room browsing, aliases, equipment search, favorites, and details
- Manual reservation creation, history, modification, and cancellation
- Reservation completion, cancellation, and start-time notifications
- Notices and room reviews
- Gemini-assisted reservation creation, lookup, modification, cancellation, and alternative-room suggestions
- Structured AI cards and action buttons
- Offline-aware repository errors and loading-state termination

iOS and other cross-platform clients are intentionally out of scope.

## Runtime architecture

The Android client uses Kotlin, XML layouts, View Binding, Material Components, Navigation Component, ViewModel, LiveData, and coroutines. Reads use Firestore repositories. Reservation writes do not write to Firestore directly.

The backend exports three production functions:

- `ai_assistant`: HTTP AI conversation endpoint
- `reservation_mutation`: authenticated Callable Function for reservation create/change/cancel operations
- `cleanup_old_chat_history`: scheduled cleanup of expired chat history

The AI and manual interfaces share the same authoritative reservation command layer. Core reservation decisions must not be reimplemented in Android or in an LLM prompt.

## Reservation consistency model

`Reservations` is the user-facing reservation record collection. Each mutation is executed transactionally by `reservation_mutation` and serialized through KST day documents in `ReservationMutexes`.

- Room schedules prevent overlapping reservations for one room.
- UID and student schedules prevent one user from holding conflicting reservations.
- `ReservationOperations` stores idempotency receipts keyed by the authenticated user and request ID.
- `ReservationMetadata/scheduleV2` controls availability of the schedule-v2 command path.
- Firestore Rules deny all client-side create, update, and delete operations on reservation and schedule collections.

The Cloud Run transport for the Callable Function permits public invocation, but the function rejects requests without a valid Firebase Authentication context. Public transport access must not be confused with anonymous reservation access.

Identity fields have separate roles:

- `ownerUid`: Firebase Auth UID used for authorization
- `userID`: student number used for display and legacy-compatible lookup
- `roomID`: canonical four-digit room identifier

## Firestore collections

- `User`: user profiles and student IDs
- `rooms`: canonical room data and aliases
- `Reservations`: reservation records
- `ReservationMutexes`: authoritative per-day schedule documents
- `ReservationOperations`: idempotency receipts with `expiresAt`
- `ReservationMetadata`: reservation schema readiness
- `PendingReservations`: pending AI confirmations and flow state
- `ChatHistory`: recent AI conversation history
- `Reviews`: room reviews
- `Notices`: global notices

Before long-term operation, confirm that a Firestore TTL policy is enabled for `ReservationOperations.expiresAt` so expired idempotency receipts are removed automatically.

## Local verification

Do not deploy a maintenance change unless the relevant test suites pass.

```powershell
.\scripts\build-android-debug.ps1
.\functions\venv\Scripts\python.exe -m unittest discover -s .\functions\tests -v
npm run test:firestore-rules
npm run test:reservation-concurrency
```

The repository contains unit, response-contract, repository, rules, migration, and real Firestore Emulator concurrency tests. It does not contain a complete automated device-level UI suite, so authentication, manual reservations, AI reservations, cancellation, changes, and notifications still require a short physical-device or emulator smoke test after production-impacting changes.

## Deployment

Functions can be deployed with the service-account helper when Firebase CLI interactive login is unavailable:

```powershell
.\scripts\deploy-functions-with-service-account.ps1 `
  -CredentialPath .\.secrets\your-service-account.json `
  -Project your-firebase-project-id
```

Rules and indexes are deployed separately:

```powershell
firebase deploy --only firestore:rules,firestore:indexes --project your-firebase-project-id
```

The schedule migration is dry-run by default:

```powershell
.\scripts\migrate-reservation-schedule-v2.ps1 `
  -CredentialPath .\.secrets\your-service-account.json `
  -Project your-firebase-project-id
```

Do not use `-Apply` during routine deployment. It is a cutover/rebuild operation and must follow [`RESERVATION_SCHEDULE_CUTOVER.md`](RESERVATION_SCHEDULE_CUTOVER.md).

## Secrets and access

- `.secrets/`, `functions/.env`, `app/google-services.json`, and `local.properties` are intentionally excluded from Git.
- Never commit a Firebase service-account key or Gemini API key.
- Revoke and replace service-account keys that are no longer needed.
- Keep Firestore mutation rules server-only.
- Preserve the `reservation_mutation` Firebase Auth check if its transport or IAM configuration changes.

## Change history reference

[`AI_REFACTORING_SUMMARY.md`](AI_REFACTORING_SUMMARY.md) is an informal working log of the AI
chatbot refactoring and the 2026-06 / 2026-07 review passes. It is kept for historical context
and is not a specification. Where it disagrees with this document, this document is correct.

## Known boundaries

- AI natural-language interpretation depends on the configured Gemini model and may vary for ambiguous input.
- Deterministic intent routing and structured response contracts cover critical reservation flows, but unusual free-form language should be confirmed before mutation.
- Older Android builds that write `Reservations` directly are incompatible with the final server-only Firestore Rules.
- The current UI architecture is Fragment/XML based and should not be broadly rewritten in this frozen repository.
- Production data should be backed up before any schema migration or bulk repair.

## Maintenance policy

For maintenance, prefer the smallest tested change. Avoid new feature work, broad dependency upgrades, architectural rewrites, or a second platform in this repository. Document every production deployment and retain the final release tag as the recovery baseline.
