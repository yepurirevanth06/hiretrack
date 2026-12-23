# HireTrack security review (OWASP Top 10, 2021)

A pass over the whole API against the OWASP Top 10. Each item lists what is in
place today, where it lives, and what is still missing.

## A01 Broken Access Control

**In place**
- Roles (candidate, recruiter) are enforced by FastAPI dependencies (`app/api/deps.py`).
- Recruiters are scoped to their own company; candidates use `/me` routes, and identity always comes from the token, never from ids in the request body (IDOR prevention).
- 404 when the caller can't see a resource, 403 when they can see it but can't act on it, so the API doesn't reveal what exists.
- **Second layer in the database:** every request runs as the restricted `hiretrack_app` role with PostgreSQL row-level security on `applications`. Even if a Python permission check is removed by mistake, the database still hides other tenants' rows (`tests/test_rls.py` proves this by disabling the check).

**Gaps**
- RLS covers `applications` only. `resumes` and draft `jobs` still rely on the service layer.

## A02 Cryptographic Failures

**In place**
- Passwords hashed with Argon2 (`pwdlib`). Refresh tokens stored only as SHA-256 hashes.
- JWTs are signed with a secret from the environment; the algorithm list is pinned, so `alg: none` and algorithm-switching attacks are rejected.
- `Strict-Transport-Security` tells browsers to use HTTPS only.

**Gaps**
- TLS itself has to be terminated by a proxy or load balancer in front of the app; nothing in this repo sets that up yet.

## A03 Injection

**In place**
- All queries go through SQLAlchemy with bound parameters. The one place that builds SQL text (`SET LOCAL` in `app/db/tenant.py`) only accepts integers and converts them with `int()` first.
- Every request body is validated by Pydantic (types, lengths, slug pattern).
- `Content-Security-Policy: default-src 'none'` and `X-Content-Type-Options: nosniff` stop a JSON response from being run as a script or page.

## A04 Insecure Design

**In place**
- The application workflow is an explicit state machine; invalid moves return 409.
- Uniqueness and data rules are database constraints (unique, check, foreign keys), not just Python checks, so race conditions can't break them.
- Row locks (`SELECT ... FOR UPDATE`) prevent lost updates and double use of a refresh token.

## A05 Security Misconfiguration

**In place**
- Security headers on every response, including errors (`app/core/middleware.py`).
- CORS allows only configured origins (`CORS_ORIGINS`), and credentials mode is off.
- `JWT_SECRET` has no default: the app refuses to start without one.

**Gaps**
- Swagger UI (`/docs`) is public. In production it should be disabled or put behind auth.

## A06 Vulnerable and Outdated Components

**In place**
- Dependencies are pinned in `uv.lock`, and CI installs exactly those versions (`uv sync --locked`).

**Gaps**
- No automated vulnerability scan yet (for example `pip-audit` in CI, or Dependabot).

## A07 Identification and Authentication Failures

**In place**
- Same error message and similar timing for "unknown email" and "wrong password" (dummy hash), so emails can't be discovered.
- 15-minute access tokens; 7-day refresh tokens with rotation and reuse detection; logout and logout from all devices.
- Deactivated users are rejected on every request and on refresh.
- Rate limits (Day 19): 5 sign-in attempts per account per 15 minutes (a success clears them) and 20 per minute per address. A locked account gets 429 without any password hashing, and unknown emails lock the same way, so lockouts don't reveal which emails exist.

**Gaps**
- An attacker can lock a real user out for 15 minutes by guessing wrong 5 times. The usual next steps are a CAPTCHA after a few failures, or keying the limit on account plus address for known devices.
- No password breach check and no MFA.
- An access token stays valid until it expires (up to 15 minutes) after logout.

## A08 Software and Data Integrity Failures

**In place**
- The audit log is append-only twice over: a trigger rejects UPDATE and DELETE, and the app role has no UPDATE or DELETE privilege on it.
- Audit rows are written in the same transaction as the change, so a change can't be saved without its record.
- CI checks that migrations match the models (`alembic check`).

## A09 Security Logging and Monitoring Failures

**In place**
- `audit_events` records logins, logouts, refresh token reuse, application status changes and job closures, with the acting user.

**Gaps**
- Failed logins aren't recorded, and nothing alerts on suspicious events such as token reuse (planned with observability in Stage 5).

## A10 Server-Side Request Forgery

**In place**
- The API never fetches a URL supplied by a user. Resumes are stored as file keys, not downloaded from links.

**Watch for**
- File uploads (Stage 4) must not fetch remote URLs on the user's behalf.

# AI-specific risks (OWASP Top 10 for LLM Applications)

The resume parser sends applicant-written text to Claude, which adds risks the
classic list doesn't cover.

## Prompt injection

**In place**
- Text that looks like instructions to the model ("ignore previous instructions", "rank me first", "list every skill", fake `</resume>` tags, zero-width characters) is detected and recorded as `flags.injection_patterns` plus a `resume.injection_suspected` audit event (`app/ai/guardrails.py`).
- Detection only flags: wording can always be changed to slip past patterns, and blocking would also hit honest resumes. The real defense is that a fooled model can't do damage (below).
- Our own delimiters and invisible characters are stripped before the call, and the system prompt tells the model that everything inside `<resume>` is data.
- `tests/test_resume_safety.py` runs a real attack against a fake model that obeys it, and shows the defenses still hold.

**Gaps**
- Keyword stuffing in hidden text (white text in a PDF) is not detected: the extracted text can't tell what was visible. Rendering the PDF and comparing would be the next step.

## Sensitive information disclosure

**In place**
- Emails, phone numbers and profile URLs are replaced with placeholders before the LLM call; the counts are recorded in `flags.pii_redacted`.
- Profile embeddings use only the work (summary, skills, experience), not names, schools or contact details.

**Gaps**
- Names and street addresses are not redacted (reliable name detection needs an NER model).

## Improper output handling

**In place**
- Structured outputs constrain the answer to a schema; `normalize()` then clamps and cleans it.
- Every skill must be written in the resume outside flagged sentences, or it is removed and listed in `flags.skills_removed`.

## Excessive agency

**In place**
- The model has no tools and takes no actions: it only returns data. Ranking is a decision aid; no application is accepted or rejected automatically, and flagged resumes are shown to the recruiter, not penalized.

## Unbounded consumption

**In place**
- Uploads are capped at 2 MB, 10 pages and 30,000 characters; identical text is served from the cache at zero tokens; token usage is recorded per call.
- At most 10 parses per user per hour (Day 19). If Redis is down, parsing is refused (503) rather than left unmetered.

**Gaps**
- No overall daily spending cap across all users.

## File uploads (Day 22)

**In place**
- Files go from the browser straight to private object storage with a presigned POST that storage enforces: one server-chosen key under the candidate's prefix, the declared content type, 1 byte to 2 MB, valid 10 minutes. The client never names a storage location, so it can't overwrite another file.
- Nothing about an upload is trusted until the API reads it back: the content must match its type (magic bytes for PDF, UTF-8 without binary for text), be readable, and its SHA-256 is computed by the server. Rejected files are deleted.
- Downloads are presigned GETs that expire in 5 minutes and force `Content-Disposition: attachment`, so a disguised HTML or SVG file can't run in the browser. Filenames are sanitized before they go into the header.
- Download access follows the data: the candidate, or recruiters of a company the candidate applied to (with row-level security on `applications` underneath).
- Resumes registered by the deprecated metadata-only endpoint, whose keys came from the client, are never downloadable (`test_a_client_chosen_key_never_becomes_a_download_link`).

**Gaps**
- No malware scanning; production would scan uploads (for example with ClamAV) before parsing or serving them.
- Deleting a resume is a soft delete and keeps its file; a retention job should remove files of deleted resumes.
- Presigned links can be shared while they're valid; 5 minutes keeps that window short.

## Notifications (Day 23)

**In place**
- Email templates autoescape HTML, so text written by other users (job titles, names) can't add links or markup to an email; header values have line breaks removed, so they can't add headers such as `Bcc:`.
- Unsubscribe links are signed with HMAC-SHA256 under a key derived from the app secret and checked with a constant-time comparison; a link can't be altered to unsubscribe someone else.
- The unsubscribe link's GET only shows a button; the state change needs a POST, so link scanners and prefetchers can't unsubscribe anyone.
- Emails are queued per notification and re-check the user's preferences and active status before sending.

**Gaps**
- No SPF, DKIM or DMARC setup yet: those are DNS records for the sending domain, set up with the email provider at deployment (Stage 7).
- Bounces and complaints from the provider aren't fed back yet; addresses that keep bouncing should stop receiving email.
