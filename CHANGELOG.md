# What's new in Gateway Studio KH

Newest first. This is the source for **What's New** in the app and web admin.

Each release carries its version and date, the way Studio Hub's notes do, so an entry says *when* it
arrived instead of only what it does. `tests/test_whats_new_page.py` fails if the newest section is
not a `## <version> — <date>` heading matching `VERSION`, so the next release cannot forget. The rows
below the newest group are the history from before this shape existed: their titles are `###` like
every feature title, and they are left as they were written.

---

## 0.2.333 — 2026-12-07

- **Non-ambiguous Flow `error 7` Failover & Same-Machine Stagger:** Requeues definite Google Flow `error 7` (`ogiZ0b`) rejections onto another healthy worker via `fail_and_requeue_on_rejection()` while incrementing the failing worker's circuit breaker without marking its quota exhausted, and enforces a configurable `4.0 s` (`GATEWAY_MACHINE_FLOW_STAGGER_SECONDS`) stagger between Flow job claims from workers sharing a `machine_id`.

## 0.2.332 — 2026-12-06

- **Direct Hub Pull (`Standalone + Fleet`) & Starvation Guard:** Supports direct worker claiming in `claim_pool.py` (with `GET/PUT /admin/api/fleet/claim-pool`, auto-enable on Hub enrollment, and a Fleet Claim Pool toggle), preferring warm `resident_models` while letting jobs waiting `>= 300 s` (`resident_starvation_seconds`) bypass resident affinity so cold-model jobs never starve.
- **One-Paste Hub Join & Ephemeral Port/IP Auto-Rebind:** Accepts Hub Connect Bundles (`POST /admin/api/fleet/controllers`), mints reusable 24 h `gwc_...` Controller Join Codes (`POST/GET/DELETE /admin/api/fleet/controller-join` + `controllers/enroll`), and accepts controller-authenticated `/admin/api/fleet/controllers/{id}/rebind` heartbeats without losing credentials or per-model choices.
- **Unified Hub Alerts, Auto Catalog Sync & Unified Mac Health:** Fires cooldown-deduplicated Discord/Telegram/webhook alerts on `hub_controller_offline`, `hub_controller_recovered`, `hub_node_offline`, and `hub_studio_stuck`, automatically refreshes models on `catalog_revision` changes, and adds `GET /admin/api/fleet/mac-health` + the **Unified Mac Health** panel in the UI.

## 0.2.331 — 2026-12-06

- **Remote Multi-Mac Join Fleet (`gwe_...` / `fleet-enroll`):** Generates reusable 24 h Fleet Join Codes in Gateway's Workers panel so remote Macs enroll worker tokens (`ekw_...`) and a scoped manager token (`ewm_...`) in one step over LAN or Tailscale.
- **Consecutive-Failure Circuit Breaker:** Automatically cools down workers after 5 consecutive non-quota failures (`15m -> 30m -> 60m` backoff, reset on success or via **Reset breaker**), excluding tripped workers from claiming and flagging them in the Fleet Attention banner.
- **Machine Grouping, Search & Push Alerts:** Groups/filters Workers by Mac (`machine_id`/`machine_name` + summary pills + search) and dispatches cooldown-deduplicated Discord, Telegram, or generic webhook alerts on sign-in needed, open breakers, offline Macs, or free-tier exhaustion.

## 0.2.330 — 2026-12-06

- **Loopback Relay manager auto-pair (`POST /admin/api/extension-workers/pair-manager`):** Lets Relay Studio KH mint and refresh its scoped manager token automatically using the local pairing token so newly paired machines connect and report live credits/status with zero manual copy-paste.
- **Auto-enable spending for newly observed accounts (`extension_auto_enable_spending`):** Defaults to on so freshly observed accounts enter rotation immediately without manual Workers clicks (configurable via the Workers toggle or `PUT /admin/api/extension-workers/settings`, while preserving manually disabled accounts).
- **Fleet Attention & Version Audit:** Persists `extensionVersion` reported by workers across restarts and surfaces a compact fleet banner highlighting accounts needing sign-in, workers on outdated extensions, and offline/missing-Flow-tab workers.

## 0.2.329 — 2026-12-06

- **Free browser workers unblocked automatically:** zero-credit holds left by free Flow image (`BELUGA`) `error 7` rejects — including ones from older Gateways — are settled automatically (they risked no credits), no longer mark accounts `needs_reconciliation`, no longer block claims, and an ambiguous 0-credit job no longer flips a worker to Needs review. Paid holds still wait for review.
- **Honest readiness:** a worker whose browser is not reporting (no open Flow tab) now reads "Offline — no open Flow tab is reporting" / "No Flow tab" / "No Flow project" instead of "Ready", and the admin cards say "no live report" rather than repeating the last "ready".
- **Paired version for the extension:** the worker control reply carries the Gateway version so Story Studio Extension 1.2.6 can show it.

## 0.2.328 — 2026-12-06

- **Free workers no longer get stuck in Needs review after a free Flow image fails:** A `0 cr` Flow image (`BELUGA`) rejected with `error 7` left a zero-credit hold that marked the browser worker busy, so it stopped taking work. Zero-credit holds and their unknown-outcome jobs no longer count as busy (they cannot double-spend), while paid holds and running jobs still do.
- **Humanized pacing always on:** Pairs with Story Studio Extension 1.2.5, which raises any zero or too-tight pacing range to a 3–8 s floor so random pauses between generations can no longer be switched off.

## 0.2.327 — 2026-12-05

- **Hub Neural Upscaler routing & `/v1/upscale` API:** Exposes Hub Studio KH Apple Silicon MPS upscalers (`RealESRGAN_x4plus_anime_6B` and `RealESRGAN_x4plus`) across `/v1/models`, `/v1/upscale/models`, and fleet lane scheduling (`image.upscale`), with durable `POST /v1/upscale`, status, download, and cancel routes plus Admin Models grouping.
- **Share `0 cr` Flow images across all workers & enforce pacing/error-7 cooldown:** Allows `Pro (overflow)` workers to quote and immediately share `0 cr` Flow `image` (`BELUGA`) batches alongside free workers while reserving `Free (use first)` for paid video and priced jobs, parses `pacingCooldownUntil` to enforce randomized human pacing and Flow `error 7` backoff on both free images and paid videos, and fixes `extension_account_available` returning a tuple on held reservations.

## 0.2.326 — 2026-12-05

- **Unblock `0 cr` Flow `BELUGA` claims & auto-settle `HOLD_EXPIRED` reservations:** Automatically settles orphaned `held` extension-account reservations whose job already reached `HOLD_EXPIRED` with no recovery hold, settles `0`-credit holds cleanly on `close_recovery_hold` and `expire_hold`, ensures `0 cr` jobs (`BELUGA` free images) are never blocked by `0`-credit holds, and checks account-bound paid holds accurately in `extension_account_worker_busy`.
- **Paid-slot readiness & **Clear hold** UI button:** Excludes `needs_reconciliation` accounts from paid `video` / `audio` `ready_worker_count` scaling capacity, and adds a **Needs review** badge + **Clear hold** button (`POST /admin/api/extension-workers/accounts/reconcile`) on worker and observed-account cards in the admin UI.

---

## 0.2.325 — 2026-12-05

- **Automatic concurrency scaling across all Studio Hub fleet modalities and Chrome extension workers:** Expanded `FLEET_LANES` to cover `chat` and `video` alongside `tts`, `image`, `music`, and `transcription`, scaled `story-studio-image` / `story-studio-video` / `story-studio-audio` automatically from live ready browser workers (`extension_budget`), exempted both Hub fleet lanes and extension workers from the cloud-only `DEFAULT_GLOBAL = 4` ceiling, and published live capacity into `constants.admission()` and `/v1/models` (`provider_submit_concurrency`).
- **Persistent SQLite quota, exhaustion & reset tracker:** Added durable `quota_state`, `quota_cadence` (`daily` / `weekly` / `monthly` / `manual`), `exhausted_at`, `exhausted_reason`, and `recheck_requested_at` tracking to `extension_accounts` & `extension_account_history`. Automatically skips exhausted accounts for paid jobs until reset, balance top-up, or plan upgrade, keeps `0 cr` Flow `BELUGA` image jobs runnable while exhausted, switches exhausted accounts to 12-hour background probing, re-queues failed `limit: true` jobs to healthy workers automatically, and adds quota status, reset cadence controls, and a **Recheck** button to the Workers panel.

---

## 0.2.324 — 2026-12-05

- **Flow `BELUGA` 16-reference support (`reference_asset_ids`) & 60-minute asset caching.** Enabled `reference_asset_ids` on Flow browser-extension image lanes (`story-studio-image::BELUGA`, `HARBOR_SEAL`) with `supports_reference_images: true`, `min_reference_images: 1`, live-measured `max_reference_images: 16`, `aspect_ratios: ["16:9", "9:16"]`, `operations: ["text-to-image", "image-to-image"]`, and a 60-minute sliding TTL in `POST /v1/images/source-images` for multi-beat production scripts.
- **UI/UX modernization & dark-mode consistency:** Consolidated the sidebar to one **Create** hub (`#create:*` / segmented control) and moved **Run test** under **App**; compact **Observed accounts** spending rows with auto-collapsed readiness checklist; 3-tab **Content Packs**; 2-column **Capacity** grid; collapsible **Models → Discover** secondary filters; unified dark-mode palette, button/input styling, compact **Analytics** bars, fixed **Run test** Mac selector layout, wrapping Settings **Data folder** path, and fixed `start()` wedging when replacing an older gateway build.

---

## 0.2.323 — 2026-12-05

- **Workers UI polish & 1-click Enable spending for all:** Fixed the worker priority selector (`Free (use first)` / `Pro (overflow)`) wrapping onto a separate line from `Test`, `Details`, and `⋯`, added an **Enable spending for all** / **Enable remaining** button to Step 4 of the readiness card, and replaced the multi-paragraph helper text with a concise `1 Chrome profile = 1 worker` guide.

---

## 0.2.322 — 2026-12-05

- **Free-First Priority Routing for Browser Workers.** Each paired browser worker now carries a **Credit priority** setting (`Free (use first)` by default, or `Pro (overflow)` via the Workers tab or `PUT /admin/api/extension-workers/{worker_id}/tier`). Paid/Pro overflow workers automatically wait whenever an enabled Free worker is online and has enough credits (or unknown balance), then take over automatically once the Free accounts run out, hit `ACCOUNT_CREDITS`, pause, or go offline. Zero-cost (`0` credits) jobs still run directly without waiting.

---

## 0.2.321 — 2026-12-05

- **Browser-worker static video fallback parity & live-proven E2E generation.** `extension_video_models.json` and `video_capabilities._extension_records()` now publish `resolutions` (`360p`/`720p`) and `veo_3_1_t2v_lite` matching unified `story-studio-extension` `1.2.1` even before a worker checks in.
- **Clearer Worker Test feedback & stale-doc cleanup.** `Test` on a connected worker now explicitly calls out when dispatch is paused (`Connected (dispatch paused)`), and `AGENTS.md` reflects automatic curated model enabling for browser-extension providers.

---

## 0.2.320 — 2026-12-04

- **Voice Library descriptions, sorting, and multi-filtering across API, Web Admin UI, and macOS menubar app.** Local voices now persist trimmed `description` metadata in `voices.json` and per-voice `metadata.json` (and provider voices support description overrides in `voices_state.json`), with inline Web Console editing and an **Edit Details…** sheet in the native Voices window covering description, gender, language, tags, and transcript.
- **Filter and sort across every Voices surface.** `/admin/api/voices`, the Web Admin UI, and the native `Voices` table now filter by tag, language, gender, enabled state, fleet sharing (`shared`/`private`), and tag/metadata search, and support sorting by name, newest/import date, language, provider/source, enabled state, and sample duration (including clickable column headers in the menubar app).

---

## 0.2.319 — 2026-12-04

- **Live Flow video controls and unified extension readiness.** Video workers report supported resolutions, output counts, and dynamic 3–15s durations cleanly, while unified `kind=all` worker inventories are preserved on claim with autopair dispatch enabled by default.
- **Operator hold reconcile endpoint (`POST /admin/api/extension-workers/accounts/reconcile`).** Clears stuck `ACCOUNT_HELD` / `RECOVERY_UNKNOWN` account holds safely after verifying live Flow credit outcomes.
- **Gateway KH Console and menubar standardization.** Consistent Gateway KH product branding, dynamic BrowserPasswordSettings port handling, and Guests / Run test / Fleet Trash & readiness views.

---

## 0.2.318 — 2026-12-03

- **The browser workers' own model lists are the catalogue now** (row 20261203-3). Each paired video or image worker reports the Flow models it actually captured, and the Gateway serves the union of the online workers' reports — the copied snapshot files are only the fallback while nobody has reported. A model the report does not list is no longer offered, and one a worker no longer reports drops out.
- **Video models carry the worker's own facts.** Mode (text or image), durations and aspect ratios come from the report; resolution stays the worker's own judgement as in 0.2.317, because the video wire does not report it.
- **An image claim uses the reported model ids.** A model id the live report carries is accepted with its reported aspect ratios and reference-image limit; an id the report does not list is refused before it spends anything.
- **The Workers page says what each worker reported**: how many models, and when it observed them, or that the copied list is still in use.
- **What still waits:** the catalogue only becomes live when the installed extension sends the report. The image extension must send it — its discovery still falls back on a label match at `flow-exec.js:198` — and that fix is the Extensions lead's, not this app's. Until then the image catalogue remains the copied list.
- **0.2.317's fixes are in this release too.** A video worker now receives the resolution it was asked for, and switching a browser-extension provider on carries its catalogue with it. Moving from 0.2.317 to this one keeps both.

---

## 0.2.317 — 2026-12-03

- **A browser worker now receives the resolution it was asked for.** The extension video records publish no resolutions, and the adapter refused every value — the deadlock in row 20261203-2. What the record does not publish is left to the worker, whose own captured Flow key is the authority and refuses what it cannot capture in its own words; an empty value is still refused here.
- **Switching a browser-extension provider on serves its curated models with it** (row 20261203-4). An explicit per-model decision still wins in either direction, so nothing already switched on or off changes.
- **What this does not fix, said plainly:** images still wait on the extension. The Gateway offers the models in its copied catalogue (NARWHAL, GEM_PIX_2), while the installed image extension (0.50.36, bundled by Relay 0.3.41) knows only BELUGA and HARBOR_SEAL and does not send its inventory to the Gateway — it is a local storage key, not a heartbeat field. The catalogue becomes live in 0.2.318 once the extension reports its inventory; until then, and until Relay ships that extension, image claims cannot succeed.

---

## 0.2.316 — 2026-12-03

- **Settings has a Browser workers switch.** Turn Chrome-extension workers on inside the app instead of editing a file; it takes effect at once, and the help text names the `GATEWAY_EXTENSION_WORKERS` line it writes. A value set by the environment is shown as such, never overwritten.
- **The Workers page says what it is waiting for.** Switched off, it names the switch and where to turn it on. Pairing says the token stays on the worker's row afterwards — paste it with this address into the extension, whose worker id the extension fills in by itself.
- **Every worker has Test.** One press says which of these is true, in words: connected and claiming work; paired but silent; never contacted this Gateway; token refused; unknown worker id; the Gateway is unreachable; or browser workers are switched off.
- **The token is readable again any time.** It is kept in this Mac's private worker-token file (owner-only permissions), and the row's Details can Show or Copy it. Rotate asks first and says the old token stops working and the extension must be updated.
- **A token the extension never used is its own state.** The row reads "needs the token" with the copy hint and a New token action, instead of reading like an offline worker that broke.
- **Unpaired workers can be removed.** Remove takes the row off the list after a confirmation that says the unpaired token record is deleted and finished jobs stay in Jobs; a live token must be unpaired first. An unpaired worker never seen for a day is tidied on its own with one log line.
- No dispatch, routing or claim-pool change.

---

## 0.2.315 — 2026-12-02

- **The Fleet page is one line, the status buttons and the list.** It opens on "33 Macs · 21 working · 12 need attention", a search box, the buttons All / Working / Not working / Offline / Not answering / Behind on version / Lite mode, and one row a Mac — Not working first, one plain word a row. Everything else (view, sort, location, bulk actions, warnings, the flapping threshold, work orders, final rendering) is behind one More button; sites have their own Locations tab.
- **A Mac's own version is read and compared.** The roster may state `app_version`; each row shows it in Details and the page marks a Mac behind when it is older than the version this Gateway targets — using the same comparison the site row already uses. A Mac that answered but reports no version is **Behind on version** with the plain reason "too old to report its version"; a Mac that did not answer is Offline and its version is not judged. Absence is never read as current.
- **Appearance is one popup.** System / Light / Dark in a single control instead of a segmented pill that clipped to two visible options and drew the unselected ones grey.
- **The update message no longer stays after the problem has gone.** A blocked update line re-checks once a minute against the launcher's install marker, and the arrow button becomes **Check again**.

---

## 0.2.314 — 2026-12-02

- **The Fleet page now says one thing a row: Working, or Not working and why.** Offline, Not answering, Behind on version, Problem or Lite mode — one plain word, with the Health word, the cause sentence and the 7-day drops moved into the row's Details so the list can be read at a glance.
- **The counts at the top are those same buckets.** Working, Not working, Offline, Not answering, Behind on version, Lite mode and Not checked, each a button that filters the list to exactly the rows it counted. Pressing it again shows all.
- **Not working comes first.** The list opens on the Macs that need attention, then the rows nobody could check, then the ones that are working.
- **A machine behind on version is visibly different from one that is offline**, and a Mac in Lite Mode is no longer counted as a fault.
- **Nothing was dropped.** Every earlier detail — health, likely cause, drops, last seen, disk, RAM, network, actions — is one click below in Details.

---

## 0.2.313 — 2026-12-02

- **A job waiting in the claim pool now has its own deadline and four ways to end, none of them "wait for ever".** It waits for a Mac to claim it, not for a placement: a free Mac nobody used ends `POOL_NEVER_CLAIMED` naming it; nothing that could take it ends `POOL_NO_CLAIMANT`; a fleet that stays busy ends `POOL_FLEET_BUSY` at the total cap (`wait_max_seconds`, one hour) naming the busy Macs. Below the cap a busy fleet renews the wait, and the row always names the time it ends by. Both settings are yours to change.
- **A claimed job's finished file comes home.** The Mac that claims a job uploads each result to the Gateway under its own claim, and every existing Story route serves it — an image or voice job claimed from the pool is now usable, not just text.
- **A claimed job can no longer report success for a file that never arrived.** An answer that names artefacts is refused unless that many files were actually uploaded, so a success whose links 404 is never recorded.
- **A claiming Mac's credential opens exactly one door.** Its token can claim, beat, answer and upload its own result, and nothing else.
- **The claim pool still ships off by default.** Nothing changes for a Gateway that has not switched it on.

---

## 0.2.312 — 2026-12-02

- **The Gateway can now be the one place a fleet job is claimed from, with one job per lease.** Off by default: turn it on with `fleet-claims.local.json` `{"enabled": true}` and fleet work waits for a controller's claim instead of being pushed. A controller claims on behalf of its fleet and dispatches to its own Macs exactly as before; its nodes claim directly only after the controller's lease has lapsed. A claim prefers the model already resident on the claimant. A lease carries an owner, an expiry and a fencing token; a late answer from a lapsed lease is refused, never adopted.
- **Each Mac gets its own claim token, and it can be revoked on its own.** A controller mints one token per node through the Gateway with its Fleet credential; the token is shown once, stored only as its digest, and may do nothing but claim, beat, release and answer. Minting again rotates it, revoking it stops that Mac alone, and a node token can never act as its controller. The Fleet credential and the Gateway admin key never reach a node.
- **An answered claim no longer puts its job back in the queue.** The lease ends when the fence accepts the answer, and the job stays with that answer until it is settled; returning it to the queue in between would have let the dispatcher send the same job a second time.
- **The Fleet page keeps every removal but draws only the newest fifty.** A fleet with hundreds of retired Macs no longer renders an unbounded list: the backend caps the published `removed` list at 50, newest first, keeps every tombstone in storage, and publishes `removed_older` so the page can say how many older ones it is holding back.

---

## 0.2.311 — 2026-12-02

- **The Gateway can now be the one place a fleet job is claimed from, with one job per lease.** Off by default: turn it on with `fleet-claims.local.json` `{"enabled": true}` and fleet work waits for a controller's claim instead of being pushed. A controller claims on behalf of its fleet and dispatches to its own Macs exactly as before; its nodes claim directly only after the controller's lease has lapsed. A claim prefers the model already resident on the claimant. A lease carries an owner, an expiry and a fencing token; a late answer from a lapsed lease is refused, never adopted.
- **An answered claim no longer puts its job back in the queue.** The lease ends when the fence accepts the answer, and the job stays with that answer until it is settled; returning it to the queue in between would have let the dispatcher send the same job a second time.
- **The Fleet page keeps every removal but draws only the newest fifty.** A fleet with hundreds of retired Macs no longer renders an unbounded list: the backend caps the published `removed` list at 50, newest first, keeps every tombstone in storage, and publishes `removed_older` so the page can say how many older ones it is holding back.

---

## 0.2.310 — 2026-12-02

- **The Gateway can now be the one place a fleet job is claimed from, with one job per lease.** Off by default: turn it on with `fleet-claims.local.json` `{"enabled": true}` and fleet work waits for a controller's claim instead of being pushed. A controller claims on behalf of its fleet and dispatches to its own Macs exactly as before; its nodes claim directly only after the controller's lease has lapsed. A claim prefers the model already resident on the claimant. A lease carries an owner, an expiry and a fencing token; a late answer from a lapsed lease is refused, never adopted. The next four lines of this file's history say what else shipped — the removed-Macs list below is the other change in this version.
- **The Fleet page keeps every removal but draws only the newest fifty.** A fleet with hundreds of retired Macs no longer renders an unbounded list: the backend caps the published `removed` list at 50, newest first, keeps every tombstone in storage, and publishes `removed_older` so the page can say how many older ones it is holding back.

---

## 0.2.309 — 2026-11-27

- **A site that has not answered for a model is no longer offered for it.** Routing and admission now require a live, complete per-model reading. A missing, stale or incomplete `model_supply`, or Macs that do not hold the model, keep the job off that site; it moves elsewhere or waits with a sentence that says which. "We cannot tell" and "this site cannot run it" still read differently.
- **A Mac with no live reading no longer counts as capacity.** `_eligible_macs` requires the site to list the machine and its heartbeat to be inside the 15-minute window, so a Mac that has gone quiet stops inflating the offered figure.

---

## 0.2.308 — 2026-11-25

- **API keys now rotate with a 24-hour overlap instead of cutting off sleeping Macs.** Settings now offers **Rotate** in place of Regenerate: pressing it writes a new key and restarts the Gateway so the new key works immediately, while the previous key keeps working across `/v1`, `/v1/content`, and admin routes until the expiry time shown in Settings (24 hours from the press). Unrelated `.env` entries are preserved, and a key inherited from the launch environment is refused plainly instead of pretending to rotate.
- **Hidden background launches stay windowless across relaunch.** The menu-bar app now honours `GATEWAY_BACKGROUND=1` alongside `--background` so background and self-update verification launches stay windowless and Dock-less.

---

## 0.2.307 — 2026-11-24

- **Every place a job was passed over now says why, where the job waits.** The Jobs view lists each site the Gateway tried and the reason it declined — busy, no such model, drained — instead of only naming the machine that failed.
- **The first look at a sleeping Mac is no longer mistaken for an outage.** After a quiet spell a site gets the full 20-second window instead of ten, so a Mac that was asleep stops reading as unreachable and the fleet count stops collapsing to whichever sites happened to be awake.

---

## 0.2.306 — 2026-11-23

- **Updates can hold your work again, and stop borrowing the shared token file.** Gateway now keeps its own hold token in its own folder, copying the shared one across once the first time it starts; the old shared file is never read again. When the token cannot be read, the app says so on screen in plain words instead of quietly refusing every update.

---

## 0.2.305 — 2026-11-23

- **Gateway can now update itself, and it holds your work first.** The app checks a signed feed in the background and installs a new version without a window, a prompt or a click. Before it fetches anything it puts its own work on hold through the same maintenance hold an install already uses, so no running job is cut off; if the hold cannot be taken, the update is refused instead of forced. Work resumes by itself when the check finishes.
- **Gateway now requires macOS 12 or later.** The updater's library is built for it.

---

## 0.2.304 — 2026-11-22

- **The Launcher card now says what Gateway is.** Gateway's row carries its category and its one-line description, so the app list describes what the app does instead of leaving it blank. No change in how Gateway works.

---

## 0.2.303 — 2026-11-22

- **One Mac's site can be asked again without waiting for the whole fleet.** "Refresh" on the Fleet page waits for every location to answer, so re-checking one amber row meant holding a full fan-out. Each location row and site card now has **Ask now**: it asks just that site, inside that site's own time limit, and says plainly whether the answer is current or carried from its last read — a silent site shows its Macs as "Not checked in since HH:MM" instead of as a fresh fault. Nothing is written by the question: it is an answer, not a refresh pass.
- **Every attention sentence now says when it was measured.** A row's cause carries "Measured at HH:MM" and a carried row says when it was last seen, so a stale figure can be shown without reading as current.

---

## 0.2.302 — 2026-11-22

- **No change in how Gateway works: this release is the one that proves the app's new home.** The project moved to its own folder, and 0.2.302 is the first version gated, built and published from there. The code is the same as 0.2.301; the version number and these notes are the only difference.

---

## 0.2.301 — 2026-11-21

- **Admission no longer counts capacity from a fleet read routing would refuse.** Routing has stopped choosing from a fleet snapshot older than 120 s since 0.2.289, but the two places that decide how much can run — the per-provider budget and the published live capacity — still summed whatever the cache held. A Gateway that lost contact with its sites could keep admitting work against a figure an hour old. Admission now reuses that same 120 s bound: past it, the per-provider budget falls back to the stated or cloud limit and says so — *"fleet read is 300 s old, past the 120 s routing bound; no live budget, so using the stated/cloud one: …"* — instead of presenting an old sum as live.
- **A displayed capacity figure now carries the time it was measured.** The live capacity publishes `generated_at`, `age_seconds` and `stale`, and its source line says *"the last fleet read, summed over reachable locations (fleet read is 300 s old, past the 120 s routing bound); not current"* when the read is old. A stale number may be shown; it may not read as current. Rows handed in by the caller's own fan-out are stamped as just measured, so the display never re-enters the fan-out to look fresher than it is.

---

## 0.2.300 — 2026-11-20

- **The app no longer stops itself when it clears an old login item.** Found the hard way on the publisher: 0.2.299 was installed, the app was started through its own launch job, and it quit **0.14 s later** — `launchservicesd` recorded `QUITTING: pid=13878` right after the one-time cleanup that removes an old `SMAppService` registration. Clearing that label stops the process wearing it, and the process wearing it was the job that had just started the app. The updater saw a process appear and never become healthy, rolled back, and the Mac was left with **no job and nothing running** for 17 minutes.
- **The cleanup now follows the rule the rest of the login-item code already follows:** the copy launchd started never touches its own job. A launch that is not the job still clears the row — that is the case the cleanup was written for, and a Mac in that state cannot be running under the job at all, because the job could not be imported while the label was taken. Both directions are tested natively.
- **A skipped cleanup is said out loud**, with its reason, so a Mac that legitimately still carries the row is visible in the log rather than silently doing nothing.

---

Older entries are in [docs/CHANGELOG-ARCHIVE.md](docs/CHANGELOG-ARCHIVE.md).
