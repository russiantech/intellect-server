# Changes in this release

## Deploy checklist
1. `alembic upgrade head` — three additive, nullable/defaulted migrations (no data loss, safe to roll back):
   `a7c1e0b9f2d4` schedules.recording_url · `b8d2f1c3a5e6` partnerships public profile · `c3e5a7b9d1f2` creator plans, in-app live rooms, creator paths, certificate issuer.
2. Set `FRONTEND_URL` to the public site URL (used for sitemap + canonical URLs).
3. Optional: `LIVE_JITSI_DOMAIN` (default `meet.jit.si`; self-host Jitsi/8x8 for production embedding).
4. Frontend host: proxies `/sitemap.xml`, `/robots.txt` and bot traffic to `https://intellect-api.salesnet.ng` (see client/vercel.json).
5. To enable premium features for a creator: `PUT /api/v1/admin/users/{id}/creator-plan {"plan":"pro"|"organisation","expires_at":null}`.
6. Run tests: `pip install pytest httpx && pytest tests`.

## Fixes
- Performance middleware was dead code (assigning `app.__call__`) → now registered with `add_middleware`; cache is anonymous-only (no cross-user leaks).
- Single `/static` (app/static); removed duplicate dir + stray email-service copy; DB URI no longer logged.
- `categories.py` was an unmounted duplicate of admin routes (incl. duplicated tutor-assignment blocks) → emptied; `admin.py` is the live implementation.
- Duplicate `ix_users_username` / `ix_users_email` index declarations removed (matches migrated DB; no schema change).
- AI endpoints used blocking SDK calls inside async handlers (froze the worker) → async clients, timeouts, history sanitising, rate limit, staff-only essay grading.
- `/attendance/course/{id}/schedules` leaked meeting/recording links to any logged-in user → redacted unless enrolled/staff.
- Schedule links normalised (`meet.google.com/x` → https) and unsafe schemes rejected.
- Client JSON-LD no longer reports enrolment count as `ratingCount`.


## Paths: revenue split, approval, collaboration (latest)
Migrations (run `alembic upgrade head`): `d4f6b8a0c2e3` (learning_paths.creator_pct/platform_pct, nullable) and
`e5a7c9b1d3f4` (learning_paths.is_approved, server default TRUE so every existing path is unchanged; new table path_collab_requests).

* Path sales split exactly like courses: `app/services/revenue.get_revenue_split` (path override -> BrandConfig default 70/30).
  Only admins set a path's `creator_pct` (existing admin `PUT /paths/{id}`); creators cannot.
* Creator earnings/analytics now include owned-path payments (`Payment.path` relationship added, no schema change).
* Creator paths start unapproved + inactive. Admin: `POST /creator/paths/{id}/approval {approved}`. Owner enables/disables via
  `PUT /creator/paths/{id} {is_active}` (403 until approved). Revoking approval force-disables.
* Collaboration: owners add their own courses directly; another owner's course needs `POST /creator/paths/{id}/collab`,
  approved by that course's owner or an admin via `POST /creator/collab/{id}/decision`. `GET /creator/collab` lists both sides.
* NOT changed: revenue for a collab course sold inside a path follows the path's split; there is no payout system (ledger only).

## Frontend
* ProtectedRoute sends non-creators from /creator* to /become-creator (was `/`); footer link now /become-creator.
* Auth pages: logo in a white circle, linking to `/`.

## Sessions, attendance, payouts, community (latest)
Migrations (in order, then `alembic upgrade head`): `f6b8d0a2c4e5` (schedules: path_id, created_by_id, audience, recording_visible; schedule_invitees),
`a7c9e1b3d5f6` (payout_accounts, payouts, refund_window_days on courses/learning_paths/payments), `b8d0f2a4c6e7` (course_likes). All additive; existing rows keep current behaviour.

* **Attendance fix**: the page called an admin-only route that read non-existent columns (`student_id`, `present`), so every save failed. It now uses
  `GET /attendance/schedule/{id}/roster` + `POST /attendance/schedule/{id}/mark` (tutor, creator, path owner, admin). The legacy admin route was also repaired.
* **Sessions** can belong to a course, a path, or neither. `audience`: enrolled | all | selected (invite by username). `recording_visible` lets the scheduler
  hide recordings from attendees. Audience members get an in-app notification. History + recordings: `GET /attendance/sessions/mine` (client: /sessions).
  Admins see and can manage everything. Schedule detail previously leaked join links to any signed-in user; now access-checked.
* **Payouts** (`/payouts/*`, client /creator/payouts, /admin/payouts): verified bank account (Paystack resolve + recipient), balance = cleared - committed,
  creator-set refund period per course (snapshotted on each payment at purchase, default `PAYOUT_DEFAULT_REFUND_DAYS`=7, 0 = no refunds), minimum `PAYOUT_MIN_AMOUNT`=5000,
  48h bank-change cooldown, one in-flight payout at a time, auto holds for admin review (refund rate > 3% over 90d with >=5 sales; new account asking > `PAYOUT_NEW_CREATOR_LIMIT`),
  admin approve/reject/freeze, opt-in auto-payout (`AUTO_PAYOUTS_ENABLED=true`, every `AUTO_PAYOUTS_INTERVAL_MINUTES`=360, or admin "Run now").
  Paystack `transfer.success/failed/reversed` webhooks finalise payouts. NOTE: Paystack transfers need Transfers enabled on the account. Run a single instance for the auto loop.
  There is no refund endpoint yet: a sale only stops counting once its Payment.tx_status is set to `refunded`.
* **Community**: `/community/courses/{id}` (public counts), like (enrolled only), reviews (enrolled only, published immediately, edit-in-place, author/admin delete),
  `/recommendations/courses` (content + collaborative + popularity, with a real reason per pick; `similar_to=<course id>`).
* Terms updated: refunds only as the creator states; creator payout terms.

## Round 3
Migration: `c9e1a3b5d7f8` (platform_settings). Single head: c9e1a3b5d7f8.
* **Payout rules are admin-editable** (Admin > Payouts > "Rules & auto-payout"; `GET/PUT /payouts/admin/settings`): refund days, minimum, cooldown, refund-rate
  threshold, new-account limit, auto-payout on/off + interval. DB values override env defaults. The auto-payout loop now always ticks (10 min) and obeys those settings.
* **Refunds** (Admin > Payouts > Refunds; `POST /payouts/admin/payments/{id}/refund {reason, gateway_refund, force}`): marks the sale refunded (leaves creator earnings),
  ends access (enrolment -> dropped) unless another paid sale still covers it, optionally refunds through Paystack first (nothing changes if Paystack refuses),
  honours the creator's refund period unless `force`. If the creator was already paid, the balance shows `owed_back` and is recovered from future earnings.
* **Certificates**: `GET /certificates/{id}/pdf` (holder, issuer, course creator, path owner, admin; streams the PDF using the existing generator),
  public `GET /certificates/verify/{number}` + client page `/verify/:number`. Download/Share buttons on learner, creator and admin certificate screens.
  The pre-existing /download, /revoke, /reinstate routes are untouched.
* **Course page**: reviews now sit under the course content, "You may also like" below the whole page; category chips link to /explore?category=<slug|id>
  (one shared `categoryKey` used by Home, Explore and Course page; Explore follows the URL when it changes).
* **Media**: `MEDIA_FALLBACK_URL` (optional). If a /uploads file isn't on this machine the request is redirected to that host (never to itself). Startup now warns when the uploads folder is empty.
* Community/recommendation endpoints are cached (60s / 5min) to cut round-trips against a remote database.

## Round 4
Migration: `d0f2a4c6e8a9` (users.signature_b64, idempotent). Single head: d0f2a4c6e8a9. Run `python -m alembic upgrade head`.
* **Courses list is cached for everyone** (5 min, per filter combination); `is_enrolled`/`progress_pct` are overlaid per signed-in user afterwards.
  Also fixed a pre-existing leak: a non-published `status` filter is honoured only for admins and for a creator's own courses.
* **Full media URLs**: a response middleware rewrites `/uploads/...`, localhost URLs and bare image filenames in `/api/*` JSON to absolute URLs on
  `MEDIA_BASE_URL` (default: the configured API URL). External storage URLs are untouched.
* **Sessions**: Join no longer lands on `/api/v1/users/profile` (invalid stored links are hidden; staff see a `link_invalid` flag). Sessions show the course
  title (or path title / "Standalone"). New page `/sessions/:id`: details for attendees, edit form for staff.
* **Premium plans can be bought**: `/creator/plan` page (Pro / Organisation, monthly / yearly). `POST /creator/plan/checkout` -> Paystack -> `POST /creator/plan/verify`
  (also activated by the `charge.success` webhook; idempotent; the paid amount must equal the price). Renewing stacks time; switching plans starts from now.
  Plan payments have `creator_amount = NULL`, so they never enter creator earnings. Prices are admin-editable (Admin > Payouts > Rules; env `PLAN_*`); 0 = not on sale.
* **Searchable bank picker** on the payout page. **Earnings merged into Payouts** (`/creator/payouts`, "Sales" tab); `/creator/earnings` redirects there.
* **Certificates**: new light, brand-coloured layout with logo, watermark, verification link and two signature blocks (instructor + platform).
  Signatures are uploaded from the dashboard (creator: Certificates page; admin: Admin > Certificates), cleaned to a transparent PNG and stored in `users.signature_b64`.
  The first admin to upload becomes the platform signatory; the title is editable. Previously cached certificate PDFs (`cert_url`) keep the old design.

## Round 5
No new migration (head stays d0f2a4c6e8a9).
* **Plan payment 409 fixed**: Paystack can add its fee on top of the price; we now accept any paid amount >= price (never less) and check the currency.
  A paid-but-unconfirmed plan payment is also reconciled automatically when the plan page loads. Admins always have every feature (tested); only other creators are gated.
* **Plan prices in NGN and USD** (admin-editable, 0 = not offered); checkout takes `currency`. Courses now expose `currency`; the client formats prices with Intl (`utils/money.ts`).
* **Error shape**: HTTP errors now also carry `detail` (string or structured) next to `message`, so clients show the real reason instead of a generic toast.
* **Signature upload fixed** (multipart header was overridden by the JSON default).
* **Sessions**: editing keeps the end time valid when the start moves; clear error messages. Invitations: open to anyone, enrolled, or a searchable multi-select with
  Select all / Clear (`GET /attendance/invitable`, staff only; staff also get `invitees` on session detail). Time comparison is timezone-safe.
* **Team access**: an approved request can be disabled (role and creator flags are removed, nothing created is deleted; staff roles are never touched) and approved again.
* **Certificates**: file name is `Certificate - <title>.pdf`; PDF metadata carries the title. Learning-path certificates are issued when every course in a path is completed
  (path progress is updated too) and render as "completed the learning path" with the path owner as curator. Lists show path titles.
* **Performance**: creator dashboard reads (analytics, earnings, my-courses) cached 30 s per user; course view counts are written in batches instead of one commit per view;
  the client keeps public reads (courses, paths, instructors, community, recommendations) in memory for 45 s, de-duplicates in-flight requests, and clears on any write.
* Brand tabs/pills/outline buttons now use the Intellect purple globally.
