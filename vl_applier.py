#!/usr/bin/env python3
"""Indeed vision applier — a qwen3-vl computer-use loop over Indeed Apply.

The model perceives ONLY screenshots and returns the next action in a 0-1000
normalized coordinate space; Playwright/CDP is just the hands (click/type/scroll).
No DOM selectors are used to decide actions (the one exception is locating a
hidden <input type=file> for resume upload, which a screenshot cannot operate).

Queue + applicant data + relevance filter are reused from the existing
jobspy-hunter / jobapplier projects so nothing is duplicated.
"""
import argparse, base64, io, json, os, random, re, sqlite3, sys, time
from datetime import datetime, timezone
from pathlib import Path
from urllib import request as urlrequest

import yaml
from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout

ROOT = Path(__file__).resolve().parent


# ----------------------------------------------------------------------------- config / profile
def expand(p):
    return Path(os.path.expanduser(str(p)))


def load_config(path):
    cfg = yaml.safe_load(open(path))
    cfg["paths"] = {k: expand(v) for k, v in cfg["paths"].items()}
    cfg["chromium_executable"] = expand(cfg["chromium_executable"])
    return cfg


def load_profile(cfg):
    prof = yaml.safe_load(open(cfg["paths"]["profile_yaml"])) or {}
    # the subset the model needs to fill a form — keep it compact
    keep = ["first_name", "last_name", "full_name", "email", "phone", "city", "state",
            "state_full", "country", "location", "linkedin", "github", "website",
            "work_authorization_us", "requires_sponsorship", "open_to_remote",
            "open_to_relocation", "salary", "headline", "target_titles", "answers"]
    return {k: prof[k] for k in keep if k in prof}


def load_filter(cfg):
    """Relevance gates, mirroring jobapplier's README logic, read from its config."""
    fc = yaml.safe_load(open(cfg["paths"]["filter_config"])) or {}
    s = fc.get("search", {})
    return {
        "category": [k.lower() for k in s.get("category_keywords", [])],
        "seniority": [k.lower() for k in s.get("seniority_keywords", [])],
        "title_black": [k.lower() for k in s.get("title_blacklist", [])],
        "company_black": [k.lower() for k in s.get("company_blacklist", [])],
        "min_salary": s.get("min_salary", 0),
        "keep_unknown_comp": s.get("keep_unknown_comp", True),
    }


def relevant(job, F):
    """job = (id, title, company, url, salary_max). Marketing-in-title + seniority/comp gate."""
    title = (job[1] or "").lower()
    company = (job[2] or "").lower()
    smax = job[4]
    if any(b in title for b in F["title_black"]):
        return False
    if company in F["company_black"]:
        return False
    if not any(k in title for k in F["category"]):       # must be a marketing/growth role
        return False
    senior = any(k in title for k in F["seniority"])
    if smax and smax < F["min_salary"] and not senior:   # known comp below floor, not senior -> drop
        return False
    if not senior and not (smax and smax >= F["min_salary"]) and not F["keep_unknown_comp"]:
        return False
    return True


# ----------------------------------------------------------------------------- logging
def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Log:
    def __init__(self, data_dir):
        self.fp = open(data_dir / "applier.log", "a", buffering=1)

    def __call__(self, *a):
        line = f"[{now_iso()}] " + " ".join(str(x) for x in a)
        print(line, flush=True)
        self.fp.write(line + "\n")


# ----------------------------------------------------------------------------- model I/O
def encode_image(png_bytes, cfg):
    """Optionally downscale for faster inference. Normalized coords => safe to shrink."""
    w = cfg.get("image_max_width") or 0
    if w:
        try:
            from PIL import Image
            im = Image.open(io.BytesIO(png_bytes))
            if im.width > w:
                im = im.resize((w, round(im.height * w / im.width)))
                buf = io.BytesIO()
                im.convert("RGB").save(buf, "JPEG", quality=85)
                png_bytes = buf.getvalue()
        except Exception:
            pass
    return base64.b64encode(png_bytes).decode()


SYSTEM_TMPL = """You operate a web browser by looking ONLY at screenshots, to apply to a job on \
Indeed as the applicant below. Each turn you get the current screenshot and must output EXACTLY \
ONE next action as strict JSON. Coordinates are 0-1000 normalized (x: 0=left .. 1000=right; \
y: 0=top .. 1000=bottom).

APPLICANT PROFILE (use this to fill every field; never invent disqualifying facts):
{profile}

ALLOWED ACTIONS (output one JSON object, no prose, no markdown fences):
{{"action":"click","x":<int>,"y":<int>,"what":"<short label>"}}
{{"action":"type","text":"<text>","what":"<field>"}}      // types into the field you just clicked
{{"action":"scroll","dy":<int>}}                          // dy>0 down (e.g. 600), dy<0 up
{{"action":"key","key":"Enter|Tab|Escape"}}
{{"action":"upload_resume"}}                              // when a resume attach/upload control is shown
{{"action":"done","status":"submitted|already_applied"}}
{{"action":"blocked","reason":"captcha|login_required|external_site|unclear"}}

RULES:
- Goal: get THIS application SUBMITTED. Click the green "Apply now" button, then complete each step
  (contact info, screening questions, resume, review) and click the final Submit/"Apply"/"Submit
  application" button on the review step.
- Click a text field before typing into it. After typing a field correctly, move on; do not retype it.
- For dropdowns/listboxes, click to open then click the matching option.
- Screening questions: answer as a strongly-qualified senior candidate. "Authorized to work in the
  US" = yes. "Require sponsorship" = no. Years-of-experience = a high but plausible number (10+).
  Salary expectation = the profile salary. Never select an option that disqualifies the candidate.
- NEVER click "Continue with Google/Apple/Facebook" or any third-party sign-in button. If you see a
  "Create an account or sign in" wall, a login/password form, or "verify it's you" -> output
  blocked:login_required (do NOT try to log in).
- If you see a CAPTCHA or "verify you are human" -> blocked:captcha.
- If the page is NOT on indeed.com -> blocked:external_site.
- On a confirmation/"application submitted" screen -> done:submitted. If it says you already applied
  -> done:already_applied.
- Output ONLY the JSON object for the single best next action."""


def build_system(profile):
    return SYSTEM_TMPL.format(profile=json.dumps(profile, ensure_ascii=False))


def extract_action(text):
    if not text:
        return None
    text = re.sub(r"```[a-zA-Z]*", "", text).replace("```", "").strip()
    start = text.find("{")
    if start < 0:
        return None
    depth = 0
    for i in range(start, len(text)):
        if text[i] == "{":
            depth += 1
        elif text[i] == "}":
            depth -= 1
            if depth == 0:
                blob = text[start:i + 1]
                for candidate in (blob, blob.replace("'", '"')):
                    try:
                        return json.loads(candidate)
                    except Exception:
                        continue
                return None
    return None


def vl_decide(png_bytes, system, history, step, host, hint, cfg):
    W, H = cfg["viewport"]
    user = (f"Step {step}/{cfg['max_steps']}. Current URL host: {host}. "
            f"Recent actions: {history[-8:] or 'none'}. {hint}"
            f"The screenshot is {W}x{H} px. Output the next single action as JSON.")
    payload = json.dumps({
        "model": cfg["model"], "system": system, "prompt": user,
        "images": [encode_image(png_bytes, cfg)],
        "stream": False, "options": {"temperature": 0},
    }).encode()
    req = urlrequest.Request(cfg["ollama_url"].rstrip("/") + "/api/generate",
                             data=payload, headers={"Content-Type": "application/json"})
    raw = json.loads(urlrequest.urlopen(req, timeout=300).read())["response"]
    return extract_action(raw), raw.strip()[:200]


# ----------------------------------------------------------------------------- action executor
def do_action(action, page, cfg):
    """Execute one model action on the page. Returns a short label for history."""
    W, H = cfg["viewport"]
    a = action.get("action")
    if a == "click":
        x, y = action["x"] / 1000 * W, action["y"] / 1000 * H
        page.mouse.click(x, y)
        return f"click({action.get('what','')})"
    if a == "type":
        page.keyboard.type(str(action.get("text", "")), delay=25)
        return f"type({action.get('what','')})"
    if a == "scroll":
        page.mouse.wheel(0, int(action.get("dy", 600)))
        return f"scroll({action.get('dy',600)})"
    if a == "key":
        page.keyboard.press(action.get("key", "Enter"))
        return f"key({action.get('key')})"
    if a == "upload_resume":
        inp = page.query_selector('input[type="file"]')
        if inp:
            inp.set_input_files(str(cfg["paths"]["resume_pdf"]))
            return "upload_resume(ok)"
        return "upload_resume(no_input)"
    return f"noop({a})"


def is_submit_label(action):
    what = (action.get("what") or "").lower()
    return action.get("action") == "click" and re.search(
        r"submit|send application|apply now|continue to submit|review.*submit", what)


# ----------------------------------------------------------------------------- per-job apply
def active_page(context):
    """Indeed Apply may open a new tab; always act on the newest page."""
    pages = [p for p in context.pages if not p.is_closed()]
    return pages[-1] if pages else None


def apply_to_job(context, job, profile, cfg, log, dry):
    job_id, title, company, url, _ = job
    shots = cfg["paths"]["data_dir"] / "screenshots" / str(job_id)
    shots.mkdir(parents=True, exist_ok=True)
    system = build_system(profile)
    history, recent_raw = [], []

    page = active_page(context) or context.new_page()
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=cfg["nav_timeout_ms"])
    except PWTimeout:
        return "error", "nav_timeout", history
    page.wait_for_timeout(cfg["action_settle_ms"])

    for step in range(1, cfg["max_steps"] + 1):
        page = active_page(context)
        if page is None:
            return "error", "no_page", history
        try:
            page.bring_to_front()
        except Exception:
            pass
        host = (page.url.split("/")[2] if "://" in page.url else "")
        if host and "indeed.com" not in host:
            return "external_site", f"left indeed -> {host}", history

        try:
            png = page.screenshot(timeout=15000)
        except Exception as e:
            return "error", f"screenshot:{e}", history
        (shots / f"step-{step:02d}.png").write_bytes(png)

        hint = ""
        if len(recent_raw) >= 3 and len(set(recent_raw[-3:])) == 1:
            hint = "Your last actions did not change anything; try a DIFFERENT element or scroll. "
        action, raw = vl_decide(png, system, history, step, host, hint, cfg)
        log(f"  job {job_id} step {step}: {raw}")
        if not action:
            recent_raw.append(raw)
            continue

        kind = action.get("action")
        if kind == "done":
            return action.get("status", "submitted"), "model_done", history
        if kind == "blocked":
            return "blocked_" + action.get("reason", "unclear"), "model_blocked", history
        if dry and is_submit_label(action):
            log(f"  job {job_id}: DRY-RUN — would click final submit; stopping.")
            (shots / "would-submit.png").write_bytes(png)
            return "dry_ready", "dry_submit_skipped", history

        label = do_action(action, page, cfg)
        history.append(label)
        recent_raw.append(json.dumps(action, sort_keys=True))
        active_page(context).wait_for_timeout(cfg["action_settle_ms"]) if active_page(context) else None

        if len(recent_raw) >= 5 and len(set(recent_raw[-5:])) == 1:
            return "stuck", "no_progress", history

    return "max_steps", "exhausted", history


# ----------------------------------------------------------------------------- queue (jobs.db)
def db_connect(cfg):
    con = sqlite3.connect(cfg["paths"]["jobs_db"], timeout=30)
    con.execute("PRAGMA busy_timeout=30000")
    return con


def next_job(con, F, cfg):
    applied_companies = set()
    if cfg["one_per_company"]:
        applied_companies = {r[0].lower() for r in con.execute(
            "SELECT DISTINCT company FROM jobs WHERE status='applied' AND company IS NOT NULL")}
    rows = con.execute(
        "SELECT id,title,company,url,salary_max FROM jobs "
        "WHERE site LIKE '%indeed%' AND status='new' ORDER BY scraped_at DESC").fetchall()
    for job in rows:
        if not relevant(job, F):
            con.execute("UPDATE jobs SET status='skipped_nonmatch' WHERE id=?", (job[0],))
            continue
        if cfg["one_per_company"] and (job[2] or "").lower() in applied_companies:
            con.execute("UPDATE jobs SET status='skipped_dup_company' WHERE id=?", (job[0],))
            continue
        con.execute("UPDATE jobs SET status='in_progress' WHERE id=?", (job[0],))
        con.commit()
        return job
    con.commit()
    return None


# status mapping: what the loop returns -> jobs.db status
def final_status(outcome):
    return {"submitted": "applied", "already_applied": "applied",
            "dry_ready": "dry_ready"}.get(outcome, outcome)


def record(con, job_id, outcome, note):
    st = final_status(outcome)
    con.execute("UPDATE jobs SET status=?, applied_at=?, notes=? WHERE id=?",
                (st, now_iso() if st == "applied" else None, f"{outcome}: {note}"[:300], job_id))
    con.commit()


# ----------------------------------------------------------------------------- browser
def load_cookies(context, cfg, log):
    path = cfg["paths"]["cookies_json"]
    if not path.exists():
        log(f"no cookies at {path} — running unauthenticated (expect blocked_login_required)")
        return 0
    raw = json.load(open(path))
    items = raw.get("cookies", raw) if isinstance(raw, dict) else raw
    same = {"no_restriction": "None", "lax": "Lax", "strict": "Strict",
            "none": "None", "unspecified": "Lax"}
    out = []
    for c in items:
        ck = {"name": c["name"], "value": c["value"],
              "domain": c.get("domain", ".indeed.com"), "path": c.get("path", "/")}
        exp = c.get("expires", c.get("expirationDate"))
        if exp and exp > 0:
            ck["expires"] = float(exp)
        ck["httpOnly"] = bool(c.get("httpOnly", False))
        ck["secure"] = bool(c.get("secure", True))
        ss = str(c.get("sameSite", "")).lower()
        if ss in same:
            ck["sameSite"] = same[ss]
        out.append(ck)
    context.add_cookies(out)
    log(f"loaded {len(out)} cookies from {path.name}")
    return len(out)


def launch(pw, cfg, log):
    W, H = cfg["viewport"]
    ctx = pw.chromium.launch_persistent_context(
        user_data_dir=str(cfg["paths"]["user_data_dir"]),
        executable_path=str(cfg["chromium_executable"]),
        headless=True,
        viewport={"width": W, "height": H},
        device_scale_factor=1,
        user_agent=cfg["user_agent"],
        args=["--no-sandbox", "--disable-dev-shm-usage",
              "--disable-blink-features=AutomationControlled"],
    )
    ctx.add_init_script(
        "Object.defineProperty(navigator,'webdriver',{get:()=>undefined});")
    ctx.set_default_timeout(cfg["nav_timeout_ms"])
    load_cookies(ctx, cfg, log)
    return ctx


# ----------------------------------------------------------------------------- main loop
def run(cfg, dry, once, only_id):
    cfg["paths"]["data_dir"].mkdir(parents=True, exist_ok=True)
    log = Log(cfg["paths"]["data_dir"])
    profile, F = load_profile(cfg), load_filter(cfg)
    con = db_connect(cfg)
    # reset any jobs left 'in_progress' by a previous crash
    con.execute("UPDATE jobs SET status='new' WHERE status='in_progress'")
    con.commit()
    log(f"start: dry={dry} once={once} model={cfg['model']} viewport={cfg['viewport']}")

    consecutive_blocks = 0
    with sync_playwright() as pw:
        ctx = launch(pw, cfg, log)
        try:
            while True:
                if only_id:
                    r = con.execute("SELECT id,title,company,url,salary_max FROM jobs WHERE id=?",
                                    (only_id,)).fetchone()
                    job = r
                    con.execute("UPDATE jobs SET status='in_progress' WHERE id=?", (only_id,))
                    con.commit()
                else:
                    job = next_job(con, F, cfg)
                if not job:
                    if once:
                        log("no matching jobs; exiting (--once)")
                        break
                    log(f"queue empty; sleeping {cfg['empty_queue_sleep']}s")
                    time.sleep(cfg["empty_queue_sleep"])
                    continue

                log(f"APPLY job {job[0]} | {job[1]} @ {job[2]}")
                try:
                    outcome, note, hist = apply_to_job(ctx, job, profile, cfg, log, dry)
                except Exception as e:
                    outcome, note, hist = "error", f"{type(e).__name__}:{e}", []
                record(con, job[0], outcome, note)
                log(f"DONE job {job[0]} -> {outcome} ({note}) [{len(hist)} steps]")

                # close extra tabs opened during the application
                for p in ctx.pages[1:]:
                    try:
                        p.close()
                    except Exception:
                        pass

                if outcome.startswith("blocked_captcha") or outcome == "blocked_login_required":
                    consecutive_blocks += 1
                    mins = cfg["captcha_backoff_minutes"]
                    wait = mins[min(consecutive_blocks - 1, len(mins) - 1)] * 60
                    log(f"block #{consecutive_blocks}; backing off {wait//60} min")
                    time.sleep(wait)
                else:
                    consecutive_blocks = 0

                if once or only_id:
                    break
                lo, hi = cfg["pacing_seconds"]
                time.sleep(random.uniform(lo, hi))
        finally:
            ctx.close()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=str(ROOT / "config.yaml"))
    ap.add_argument("--dry", action="store_true", help="fill but never click final submit")
    ap.add_argument("--once", action="store_true", help="process one job then exit")
    ap.add_argument("--job", type=int, default=0, help="process a specific job id (implies --once)")
    args = ap.parse_args()
    cfg = load_config(args.config)
    dry = args.dry or cfg.get("dry_run", False)
    run(cfg, dry=dry, once=args.once or bool(args.job), only_id=args.job or None)


if __name__ == "__main__":
    main()
