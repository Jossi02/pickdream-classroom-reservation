# PickDream setup with your own Firebase project

This repository contains no usable API keys or personal Firebase project ID. Every developer must supply their own Firebase, Google Maps, Gemini, and optional service-account credentials.

## 1. Prerequisites

- Android Studio with its bundled JDK
- Python 3.12
- Node.js and npm
- Firebase CLI
- A Firebase project on the Blaze plan when deploying Gen2 Functions

Install local dependencies after cloning:

```powershell
python -m venv .\functions\venv
.\functions\venv\Scripts\python.exe -m pip install -r .\functions\requirements.txt
npm install
```

## 2. Configure Firebase and local keys

1. In Firebase Console, enable Email/Password Authentication and create a Firestore database.
2. Register an Android app with package name `com.example.pick_dream`.
3. Download its `google-services.json` to `app/google-services.json`.
4. Copy `.firebaserc.example` to `.firebaserc` and replace `your-firebase-project-id`.
5. Copy `env.example` to `env` and add a Google Maps Android API key.
6. Copy `functions/.env.example` to `functions/.env` and add a Gemini API key.

```powershell
Copy-Item .\.firebaserc.example .\.firebaserc
Copy-Item .\env.example .\env
Copy-Item .\functions\.env.example .\functions\.env
```

Restrict the Maps key to the Android package/signing certificate and restrict the Gemini key to the required API. These generated local files are ignored by Git.

## 3. Create a test user

The login screen converts a student number to `<student-number>@example.com`. Create an Email/Password Firebase Authentication user with that email. Then create `User/{firebase-auth-uid}` in Firestore:

```json
{
  "studentId": "20201234",
  "name": "Test User",
  "email": "20201234@example.com",
  "major": "Test Major",
  "phone": "",
  "favoriteRooms": []
}
```

Use `20201234` and the Authentication password on the Android login screen. The Firestore document ID must be the Firebase Authentication UID, not the student number.

## 4. Add at least one room

Create a canonical four-digit room document such as `rooms/7202`:

```json
{
  "roomID": "7202",
  "name": "Test Room 7202",
  "buildingName": "Test Building",
  "buildingDetail": "7 Building",
  "location": "2F",
  "capacity": 30,
  "equipment": ["Projector", "Microphone"],
  "chairType": "Desk chair",
  "isProjectorAvailable": true,
  "isBlackboardAvailable": true,
  "isAvailable": true
}
```

Additional `Notices` documents are optional. Reservation documents should never be inserted directly by the Android client.

## 5. Deploy the backend

Deploy Functions, Rules, and indexes to your project:

```powershell
firebase login
firebase deploy --only functions --project your-firebase-project-id
firebase deploy --only firestore:rules,firestore:indexes --project your-firebase-project-id
```

The Android AI endpoint is derived from the project ID embedded in `google-services.json`, so no personal Cloud Run URL is stored in source code.

For reservation commands to become available, initialize the schedule-v2 metadata. Create a service-account key for your own project, store it under the ignored `.secrets` directory, and run the verified empty-project migration:

```powershell
.\scripts\migrate-reservation-schedule-v2.ps1 `
  -CredentialPath .\.secrets\your-service-account.json `
  -Project your-firebase-project-id

.\scripts\migrate-reservation-schedule-v2.ps1 `
  -CredentialPath .\.secrets\your-service-account.json `
  -Project your-firebase-project-id `
  -Apply
```

Review the dry-run result before using `-Apply`. Revoke the downloaded service-account key when it is no longer needed.

## 6. Build and verify

```powershell
.\scripts\build-android-debug.ps1
.\functions\venv\Scripts\python.exe -m unittest discover -s .\functions\tests -v
npm run test:firestore-rules
npm run test:reservation-concurrency
```

Install `app/build/outputs/apk/debug/app-debug.apk`, sign in with the test student number, and verify room search, manual reservation, AI reservation, change, cancellation, and notification flows.

## Security boundary

- Never commit `.firebaserc`, `env`, `functions/.env`, `app/google-services.json`, `.secrets`, or `local.properties`.
- The public Function transport still requires Firebase Authentication inside the reservation handler.
- Firestore Rules intentionally reject direct client writes to reservation schedule collections.
- Use only credentials belonging to your own Firebase/Google Cloud project.
