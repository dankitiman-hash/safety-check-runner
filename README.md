# Safety Check Automation Runner

24/7 scheduled automation runner for the Safety Check PWA backend.

## Workflows
- `.github/workflows/safety-check-loop.yml`: Runs Oplus shift sync (every 15 min), hybrid KING OF TIME clock-in no-show check at shift start (every 5 min), and Web Push notification dispatch (every 5 min).
- `.github/workflows/sync-cybozu-duty.yml`: Syncs daily night-duty assignment at 09:00 and 18:00 JST.

## Required GitHub Actions Secrets
All endpoints, credentials, and cryptographic keys are stored strictly in encrypted GitHub Actions Secrets:
- `GAS_API_URL`
- `API_TOKEN`
- `VAPID_PRIVATE_KEY_PEM`
- `VAPID_SUBJECT`
- `CYBOZU_BASE_URL`
- `CYBOZU_USERNAME`
- `CYBOZU_PASSWORD`
- `CYBOZU_OPLUS_FOLDER_ID`
- `OPLUS_DASHBOARD_ID`
- `OPLUS_BRANCHES_JSON`
- `KOT_API_TOKEN`
- `KOT_LOGIN_ID`
- `KOT_PASSWORD`
