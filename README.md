# ULEAM enrollment client

This is a small command-line client that authenticates with the ULEAM portal
and submits enrollment requests. The current implementation uses `requests`
and HTML/JSON parsing; it does not use Playwright at runtime.

## Configuration

Copy `.env.example` to `.env` and set your own credentials. The `.env` file is
ignored by Git and must never be committed.

```powershell
Copy-Item .env.example .env
uv run python main.py
```

The client deliberately uses one active enrollment request at a time. The
portal is already heavily loaded during enrollment windows, so replaying POSTs
or opening multiple simultaneous login flows can make the outage worse.

## Operational behavior

- Authentication uses one SAML flow per attempt with bounded backoff.
- Course-list loading matches the portal UI (`start=0`, `limit=200`) and waits
  up to three minutes for its long-running AJAX query. It does not retry that
  query while the first server-side operation may still be running.
- If the portal still times out, the client retries the completed read-only
  query with 10/20/40/60-second exponential backoff until
  `COURSE_LOAD_DEADLINE_SECONDS` (15 minutes by default). The backoff is
  configurable so enrollment-day traffic does not become a retry storm.
- Enrollment POSTs are not blindly retried after a timeout because the server
  may have committed the enrollment even when the response was lost.
- An uncertain enrollment is reconciled against a fresh course list before any
  retry is considered safe.
