# Atomic reservation schedule cutover

Reservation writes now run through the authenticated `reservation_mutation`
Function. Room and user conflicts are serialized by KST day schedule documents
in `ReservationMutexes`; Android clients can no longer write `Reservations`
directly after the new Firestore rules are deployed.

## Preflight

Run the migration in dry-run mode and repair every reported active reservation
before changing production:

```powershell
.\scripts\migrate-reservation-schedule-v2.ps1 `
  -CredentialPath .\.secrets\your-service-account.json `
  -Project your-firebase-project-id
```

The dry run never writes Firestore data.

Before deploying the server-only rules, confirm every supported app build uses
`reservation_mutation`. If an older build has been distributed, require an app
update or announce a maintenance window first; that build's direct writes will
be rejected after step 2.

## Cutover order

Use a short maintenance window and keep this order. It prevents either an old
Android client or the previous AI Function from writing a reservation between
the authoritative scan and activation.

1. Deploy the new Functions. Reservation mutations remain unavailable until
   the schedule migration marks version 2 ready.
2. Deploy `firestore.rules` and `firestore.indexes.json`, making client-side
   reservation writes server-only.
3. Run the verified migration:

   ```powershell
   .\scripts\migrate-reservation-schedule-v2.ps1 `
     -CredentialPath .\.secrets\your-service-account.json `
     -Project your-firebase-project-id `
     -Apply
   ```

4. Confirm `ReservationMetadata/scheduleV2` has `ready: true` and
   `schemaVersion: 2`.
5. Test manual and AI create/change/cancel flows with the updated app.

If validation or read-back verification fails, the script leaves `ready` false
and commands remain safely blocked. Fix the reported data and rerun the dry run
before applying again.

After cutover, enable a Firestore TTL policy for
`ReservationOperations.expiresAt`. Commands write a 30-day expiry timestamp;
the TTL policy removes old idempotency receipts without affecting reservations.

## Local concurrency verification

With the Functions virtual environment active:

```powershell
npm run test:reservation-concurrency
```

The emulator suite verifies same-room and same-user races, adjacency, and
idempotent retries without accessing production Firebase data.
