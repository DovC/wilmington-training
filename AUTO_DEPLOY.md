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
