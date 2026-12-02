# Auto-deploy

Every change saved to the `main` branch on GitHub is built and deployed to
Cloud Run automatically (about 3-5 minutes). No terminal needed.

- Build steps: `cloudbuild.yaml`
- Watch a deploy: https://console.cloud.google.com/cloud-build/builds?project=wilmington-half-marathon
- Live app: https://wilmington-training-126906269448.us-east1.run.app/

Strava keys and other settings live on the Cloud Run service itself, so
deploys keep them.

## Seasons
Logged workouts are stored per season in Firestore (`WORKOUTS_COLLECTION`,
default `workouts_2027`). Last season's logs are in the `workouts` collection.
For a new season: update `TRAINING_PLAN` in `app.py`, the header and paces in
`templates/index.html`, and change the default collection name.

The manual `deploy.sh` in Cloud Shell still works as a backup.

## Strava Private Notes
On page load (and when you switch back to the tab) the app pulls Private Notes
from your last 7 days of Strava activities and shows them on each day. Strava is
the source of truth: edit or clear a note in Strava and the app follows.
Write "Feel 1-5" anywhere in a note (e.g. "Feel 3, legs heavy") to tag the day.
Notes are stored in Firestore collection `strava_notes_2027`.

## Passcode lock
Every page and API call requires a passcode. It's stored hashed in Firestore
(`app_config/auth`), never in this repo. Each device stays unlocked for a year.
To reset a forgotten passcode: in Firestore, delete the `passcode_hash` field of
`app_config/auth`; the next visit asks you to create a new one. `/logout` locks
the current device. 10 wrong tries locks login for 15 minutes.

## Coach access (Claude)
`/api/coach/notes?key=...` gives Claude a read-only view of Strava Private Notes
(synced fresh) and app logs. Approved by Dov on 2026-12-02. Only a hash of the key
is in this repo. To revoke, set COACH_KEY_SHA256 on Cloud Run to any other value.
Nothing else in the app is reachable with this key.
