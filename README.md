# Indeed vision applier (qwen3-vl computer-use)

Applies to Indeed jobs by **looking at screenshots**, not by scraping the DOM.
A local `qwen3-vl:30b-a3b-instruct` (Ollama on spark) is shown the current
browser screenshot and returns the next action — `click / type / scroll / key /
upload_resume / done / blocked` — in a **0–1000 normalized** coordinate space.
Playwright is only the hands: it executes the click/keystroke at
`x/1000·viewport_w, y/1000·viewport_h`. No cloud, no API key.

```
queue (jobspy-hunter/jobs.db)
   └─ filter (jobapplier marketing/$200k gates)
        └─ open job → screenshot → qwen3-vl → act → repeat → submit
             └─ record status + per-step screenshots
```

Reuses, never duplicates:
- **Queue** — `~/jobspy-hunter/jobs.db` (`status`/`applied_at`/`notes` columns).
- **Applicant data** — `~/jobapplier/profile.yaml`.
- **Relevance filter** — keyword lists from `~/jobapplier/config.yaml`.
- **Résumé** — `~/jobapplier/profile/resume.pdf`.

## One thing you must provide: Indeed cookies

Indeed Apply needs you logged in. Export your Indeed session and drop it here:

1. Log into indeed.com in your normal browser.
2. Install the **Cookie-Editor** extension → open it on an indeed.com tab →
   **Export → Export as JSON** (copies to clipboard).
3. Save it on spark as `~/indeed-vl/cookies.json`.

Accepted shapes: a JSON array of `{name,value,domain,...}` (Cookie-Editor),
or `{"cookies":[...]}`. `expirationDate` and `sameSite` are normalized
automatically. The persistent profile (`profile/`) keeps the session between
restarts, so you only re-drop cookies when the session expires.

## Run

```bash
./run.sh --once --dry          # one job, fill everything, never submit (review data/screenshots/<id>/)
./run.sh --job 17470 --dry     # a specific job id, dry
./run.sh                       # LIVE 24/7 loop (config dry_run:false)
```

24/7 as a service:
```bash
mkdir -p ~/.config/systemd/user && cp indeed-vl.service ~/.config/systemd/user/
loginctl enable-linger "$USER"            # survive logout
systemctl --user daemon-reload
systemctl --user enable --now indeed-vl
journalctl --user -u indeed-vl -f         # live log
```

## Config (`config.yaml`)

`dry_run` (live submit off/on), `max_steps`, `viewport`, `image_max_width`
(downscale sent to model for speed — coords are normalized so accuracy is
unaffected), `one_per_company`, `pacing_seconds`, `captcha_backoff_minutes`.

## Outcomes written to `jobs.db.status`

`applied` · `dry_ready` · `external_site` (Apply left Indeed for a company ATS —
`jobapplier` handles those) · `blocked_captcha` · `blocked_login_required` ·
`stuck` · `max_steps` · `error` · `skipped_nonmatch` · `skipped_dup_company`.

Per-application audit trail: `data/screenshots/<job_id>/step-NN.png`,
decisions in `data/applier.log`.

## Notes / limits

- **Vision-only perception.** The sole DOM touch is locating a hidden
  `input[type=file]` for résumé upload (a screenshot can't drive an OS file picker).
- **CAPTCHA → bail, then back off.** It never tries to solve challenges; on
  repeated blocks it cools down (`captcha_backoff_minutes`) instead of burning the
  account — backing off preserves throughput.
- **External ATS** (Apply opens a company site) is marked `external_site` and left
  for the existing `jobapplier` pipeline rather than fought through with vision.
- Indeed bot-detection is real; this paces lightly and screenshots every step so
  you can see exactly what it did.
