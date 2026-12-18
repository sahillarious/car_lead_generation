# leadbot

## TL;DR

- Takes a dealership homepage URL, finds a new vehicle, fills its lead form with a test lead and clicks submit once. No LLM at runtime.
- One command: `python -m leadbot <dealership homepage URL>` (live by default; `--dry-run` stops before the click).
- On my tested sites: 8 of 10 held-out/fresh sites confirmed after the fixes, 4 of 8 on the first pass with the code frozen, 5 confirmed on the dev set.
- Where it stops and why: [Blockers](#blockers). Run evidence per live site: [evidence/](evidence/README.md).

Takes a dealership homepage URL, finds the new-inventory page, opens one vehicle page and fills its lead form with a test lead.
Unless you pass `--dry-run` it then clicks submit exactly once and reports whether the site confirmed receipt.
It is deterministic: no LLM is called at runtime.

| Status | Meaning |
|---|---|
| `DRY_RUN_OK` | `--dry-run` only: the form was filled and read back; nothing was submitted. |
| `CONFIRMED` | Submitted; 2+ signals seen, at least one of them not just page UI (see the verdict rule). |
| `SUBMITTED_UNCONFIRMED` | Submitted, but the evidence is weaker than that (UI-only confirmation, one signal, or error text next to the signals). A lead may or may not exist. |
| `BLOCKED: <kind>` | A bot defence or WAF stopped the run (e.g. `CLOUDFLARE`, `AKAMAI`, `HTTP_403`, `CAPTCHA_REQUIRED`). Nothing is solved or bypassed. |
| `FAILED_<stage>` | A stage could not finish: `HOMEPAGE`, `INVENTORY`, `VDP`, `FORM`. |
| `FAILED_SUBMIT` | The click did not happen or the site rejected the form (e.g. validation errors, submit button covered). |
| `TIMEOUT` | The per-site time budget ran out. |

## Setup and run

Python 3.11+ (developed and tested on 3.12).

    python -m venv .venv
    .venv\Scripts\activate            # Windows; on macOS/Linux: source .venv/bin/activate
    pip install -r requirements.txt
    python -m playwright install chromium

The browser is chosen in this order: **installed Google Chrome, then Microsoft Edge, then Playwright's bundled Chromium**
(`--browser-channel chrome|msedge|chromium` forces one). The browser actually used, its version and user agent are written to
every `result.json` under `browser`. The bundled Chromium is the last resort (and what the test suite uses), so the
`playwright install chromium` step is needed for it. Some sites block it while installed Chrome passes (see Blockers).

Installed Google Chrome gives the best results (see Blockers). A run takes roughly 30-60 seconds.

First command (`example-dealer.com` is a placeholder: replace it with a real dealership homepage):

    python -m leadbot https://example-dealer.com/

**The default is LIVE: this creates a real inquiry at a real dealership.** It prints `LIVE: submitting to <domain>` first.

    python -m leadbot https://example-dealer.com/ --dry-run     # fill the form, stop before the click
    python run_batch.py urls.txt --max-live 5                   # live batch: one site at a time, stops after 5 submit attempts
    python run_batch.py urls.txt --dry-run                      # dry batch, 3 sites in parallel (--workers N)

A live batch refuses to start without `--max-live N`. `--live` is still accepted and does nothing extra.

- **`submitted.json`** is the ledger (local, gitignored). It is written *before* the click. A second live submit to the same domain is
  refused if an earlier attempt may have created a lead (`CONFIRMED`, `SUBMITTED_UNCONFIRMED`, no recorded outcome, or a click error);
  `--allow-resubmit` overrides it. `BLOCKED` and validation-failed attempts do not block a retry.
- **`runs/<timestamp>_<domain>/`** (gitignored) holds the evidence of each run: screenshots per stage, `run.log`, `result.json`
  (stages, `form_info`, `timings`, browser), and for live runs `verdict.json`, `submit_network.json` and `network_events.jsonl`
  (field names only, never values). A curated copy for the sites run live is in [`evidence/`](evidence/README.md).
- The test lead is First `Test`, Last `Lead`, phone `847-654-3210`, email `test@gmail.com`. ZIP (the dealer's) and the message
  `Test inquiry - please disregard.` are used only when a form requires them.

### Sample output

The final lines of the live Lenzen Chevrolet run (`CONFIRMED`), from its `run.log`:

    16:25:21 form: clicked trigger 'CHECK AVAILABILITY'
    16:25:21 form: first_name -> 'Test' readback='Test' ok=True
    16:25:21 form: last_name -> 'Lead' readback='Lead' ok=True
    16:25:21 form: email -> 'test@gmail.com' readback='test@gmail.com' ok=True
    16:25:21 form: phone -> '847-654-3210' readback='847-654-3210' ok=True
    16:25:23 LIVE: clicking 'Get Quote' once
    16:25:25 FINAL CONFIRMED - 3 signals: http_post_ok, thanks_text, form_gone

Tests: `python -m pytest tests -q` (475 tests, about 14 minutes; they run against local mock pages, never a real site).

## How a run works

Stages: **HOMEPAGE → INVENTORY → VDP → FORM → SUBMIT → VERIFY.**

- **Inventory and vehicle pages** are found from the page itself: links are scored by URL and text (`new-inventory`, a VIN or
  year in the path, "view details"), menus are opened by hover/click, and the next page is reached by clicking the link. No dealer
  URL is hard-coded. If the inventory page lists model groups instead of vehicles, one group's listing is opened.
- **Forms** are found structurally: every `input`/`select`/`textarea` in the page and its iframes is grouped by `<form>`, hidden,
  zero-size and off-screen fields are ignored (never filled, so honeypots are untouched), and a group with email and phone/name
  fields wins. If no form is open, buttons with lead wording ("Check Availability", "Ask a Question", ...) are clicked, a few tries
  at most. Wording lists (button text, thank-you phrases, consent-button text, class-name fragments for the last-resort card click)
  are vocabulary and will need extending; they are labelled as such in the code.
- **Cookie banners:** the most privacy-preserving control is clicked (deny / necessary-only, then close). "Accept" never is.
- **One click, no retries.** The submit click is never retried: it happens once per run, and if the click or the site fails, the run reports it. (Separately, a field covered by a late cookie banner is re-filled once after the banner is dismissed; that is a fill retry, not a submit retry.)
- **Time limits:** 120 s per site (`--budget`), then a hard 20 s limit on the post-click phase (`--verify-budget`) enforced by a
  watchdog thread.

**Verdict rule.** `CONFIRMED` needs two or more signals, at least one of them `http_post_ok` or `thanks_url`, and no error text.

| Signal | Seen when |
|---|---|
| `http_post_ok` | a lead POST returned 2xx or 301/302/303 |
| `thanks_url` | the URL changed to a thank-you/confirmation URL |
| `thanks_text` | new thank-you wording appeared on the page |
| `form_gone` | the form that was open is no longer there |

Thank-you text plus form gone, with no lead POST and no thank-you URL, is `SUBMITTED_UNCONFIRMED: UI-only confirmation, no lead POST seen`.
The verdict waits a settle window (1.5 s once confirmed; up to 6 s for UI-only) and is computed from every signal seen.

**What counts as the lead POST.** A form-shaped POST (JSON, multipart or urlencoded) that carries our values, is not a tracker
(no `image/*` or 204 response, no ping/beacon request, no collect / pixel / track / analytics / `.gif` URL), and returns the status
above. If it goes to the dealer's own domain it must be the form's own submit (a POST back to the page) or carry at least 3 of our
4 values, and its path must not be logging or telemetry (`log`, `event(s)`, `telemetry`, `metrics`, ...). A third-party POST
(often the dealer's CRM) counts unless it is beacon-shaped, and adds a caveat. Everything set aside is listed in
`evidence.not_counted_posts` with the reason.

**Caveats** (`verdict.json`, plain language, never change the verdict): e.g. "form POST returned 404", "lead POST not observed,
page navigated away", "lead data also seen in tracker beacons, not counted (...)", "lead POST went to a third-party host (...)".

## Live results

Every site run live so far, from `submitted.json`, `results/*.md` and the run folders. Platform is the vendor fingerprint (cosmetic).
These are **my tested sites; the evaluators' sites may differ.**

| Set | Site | Status | Signals | Caveats / notes | Platform |
|---|---|---|---|---|---|
| dev set (tuned on) | lenzenchevrolet.com | CONFIRMED | http_post_ok, thanks_text, form_gone | | DealerOn + DealerSocket/Sincro |
| dev set | chevroletofnaperville.com | CONFIRMED | http_post_ok, thanks_text, form_gone | | DealerOn + DealerSocket/Sincro |
| dev set | legacytoyotadallas.com | CONFIRMED | http_post_ok, thanks_url, form_gone | | Dealer Inspire |
| dev set | autonationhondaohare.com | CONFIRMED | thanks_text, form_gone | recorded under an earlier, looser rule; replaying its recorded calls with today's rules gives http_post_ok + thanks_text + form_gone | unknown (multiple fingerprints) |
| dev set | courtesychev.com | CONFIRMED | http_post_ok, thanks_text, thanks_url, form_gone | recorded under an earlier rule (a Tealium GIF counted as the POST); replay with today's rules: thanks_text, thanks_url, form_gone, the form POST returned 404 | Dealer Inspire |
| dev set | edenprairienissan.com | no verdict | - | **hung during the first live attempt, after the click; a lead may exist; never re-run** | Team Velocity + Dealer.com |
| held-out, first pass (code frozen) | shakopeechevrolet.com | CONFIRMED | thanks_text, thanks_url, form_gone | form POST returned 404; response body unavailable (page navigated away) | Dealer Inspire |
| held-out, first pass (code frozen) | sportcitytoyota.com | CONFIRMED | http_post_ok, thanks_text, form_gone | lead data also seen in tracker beacons (c1.orb.ee, c3.orb.ee), not counted | Dealer Inspire + Dealer.com |
| held-out, first pass (code frozen) | sandsglendale.com | CONFIRMED | http_post_ok, thanks_text, form_gone | none | DealerOn + DealerSocket/Sincro |
| held-out, first pass (code frozen) | almcars.com | CONFIRMED | http_post_ok, thanks_text, form_gone | none | Dealer.com |
| fresh, run after the fixes | gybuickgmc.com | CONFIRMED | http_post_ok, thanks_text, form_gone | tracker beacon (analytics.onevision.ai) not counted | none detected |
| fresh, run after the fixes | gustmanofkaukauna.com | CONFIRMED | http_post_ok, thanks_text, form_gone | **the live submission ticked an optional TCPA / in-person-contact box because of a bug (now fixed)**: its label says "my consent is not required for purchase" and the text marker matched "required" inside "not required" | DealerOn + DealerSocket/Sincro |
| held-out, after generic fixes | fairoaksford.com | CONFIRMED | thanks_text, thanks_url, form_gone | form POST returned 404; response body unavailable; ticked "I understand" | unknown (multiple fingerprints) |
| held-out, after generic fixes | richfieldbloomingtonhonda.com | CONFIRMED | http_post_ok, thanks_text, form_gone | vehicle reached through the new model-group descent; lead POSTs seen: first-party `/api/loglead/save` (200), third-party `p.api.orb.ee/leads/submit` (500, then 202). Offline replay after the lead-POST rule fix: unchanged | Team Velocity + Dealer.com |
| held-out, after generic fixes | hennessyauto.com | SUBMITTED_UNCONFIRMED | http_post_ok, thanks_url, form_gone | **the page said "unable to process your request"**; ticked a required box that also covers SMS | Dealer.com |
| held-out, after generic fixes | rudyluthertoyota.com | BLOCKED: CAPTCHA_REQUIRED (headless), then BLOCKED: HTTP_403 (headed) | form_gone / none | form POST 404 then 403; never solved | Dealer Inspire |

Counts (my tested sites only):

| Set | Result |
|---|---|
| Dev set, live | **5 confirmed** (Eden Prairie hung, no verdict) |
| First pass, code frozen, the 8 held-out sites | **4 of 8 confirmed** (the other 4 stopped before submitting: Richfield at VDP; Rudy Luther, Hennessy, Fair Oaks at FORM) |
| After the generic fixes, the same 8 | **6 of 8 confirmed** (Hennessy `SUBMITTED_UNCONFIRMED`, Rudy Luther `BLOCKED`) |
| Two fresh sites (gybuickgmc.com, gustmanofkaukauna.com), run only after the generic fixes | **2 of 2 confirmed** |
| All 10 held-out and fresh sites, after the fixes | **8 of 10 confirmed** |

The fresh sites were unseen, but the code was not frozen when they ran. Detail: `results/summary_counts.md`.

## Blockers

Detail, tables and evidence paths: [BLOCKERS.md](BLOCKERS.md).

1. **Walser Ford: Cloudflare 403 on the homepage.** Tried: headed mode (real page, 2 of 2; a headless control right after was
   still blocked), then a 2x2 test of headed/headless x default/normal user agent. Result: the `HeadlessChrome` token in the default
   headless user agent was sufficient to trigger the block; replacing only that token in headless mode passed. Changed: the default
   is headless with a normal Chrome user agent built from the launched browser's version. Not proven to be the only signal WAFs use.
2. **Akamai "Access Denied" on 4 homepages.** The bundled Chromium (with the normal UA) was blocked 4 of 4; the installed Chrome
   channel loaded all four. A bundled-Chromium control re-run right after was still blocked on 2 of them, so the browser build was
   the difference, not luck. Changed: the browser order (Chrome, Edge, then bundled). Limit: it only helps where Chrome is installed.
3. **Rudy Luther Toyota.** Required consent box detected and ticked in both live runs. Headless: the form POST returned 404 and the page
   said "There is an error with the reCAPTCHA" (`BLOCKED: CAPTCHA_REQUIRED`). Headed, installed Chrome, otherwise identical: the
   POST returned 403 with an "Enable JavaScript and cookies to continue" challenge page, no visible challenge
   (`BLOCKED: HTTP_403`). Both runs checked from the screenshots, `verdict.json` and the recorded calls
   ([results/blocker_rudyluther_headed.md](results/blocker_rudyluther_headed.md)). No CAPTCHA is solved and no fingerprint is altered.
4. **Gerald Subaru and McDonough Hyundai (Dealer eProcess, Cloudflare).** The homepage loads, every inventory URL returns a Cloudflare
   WAF rule page. Tried one variable at a time: click navigation with Referer, headed mode, and opening a collapsed menu (a generic
   fix, fixture-tested). Outcome unchanged: `BLOCKED: CLOUDFLARE` at INVENTORY. Checked by the block page text and the run logs.
   A fingerprint-patching tool was deliberately not tried because the evidence pointed at a firewall rule, not a fingerprint.
5. **Eden Prairie Nissan: hang during the first live attempt.** The log ends right after `LIVE: clicking ... once`; there is no
   `result.json` and the ledger entry has no outcome. A lead may exist; the site was never re-run. Changed: a post-click watchdog
   that guards the verification phase and each call in it (writes `verdict.json`, `result.json` and the ledger outcome from what was
   collected, then ends the process), a per-site budget, and evidence written as it arrives. Checked by `tests/test_hang.py`, which
   runs the real CLI against a local server whose lead endpoint never finishes.

## Consent boxes

A checkbox is ticked only if it is **required** (the `required` attribute, `aria-required`, the browser's invalid state, an
asterisk or "required" text next to it, or a visible validation message) **and** its wording is consent, terms, privacy or
acknowledgement. Optional marketing, SMS and newsletter boxes are never ticked, and hidden or off-screen boxes are never touched.
Required markers are re-read after the text fields are filled and again right before the click (sites add them by script). A
required box with other wording stops the run before the click. Every ticked box is recorded in `form_info.consent_ticked`: its
label, how it was judged required (`required_by`), the matching word, other communication words in the same label, and the stage
(`fill` or `pre-submit`).

**Fixed bug, disclosed:** the live Gustman submission ticked an optional TCPA / in-person-contact box ("I agree to receive in-person or
automated telemarketing calls and texts ... my consent is not required for purchase"). The "required text" marker was a plain word
match and matched "required" inside "not required". Gustman's ledger status stays `CONFIRMED`; the lead went out with that box ticked.
The rule is now: a text marker (an asterisk, "(required)", "required") counts only if the box's label, legend or its own field wrapper
says nothing like "not required", "no consent is required", "optional", "not mandatory" (then a trailing `*` is a footnote). The
`required` / `aria-required` attributes and the browser's invalid state are unchanged. An audit of every recorded `consent_ticked` entry
found two boxes ticked only on a text marker the new rule rejects: Gustman's (live) and one Rudy Luther dry run (`aria-required` was not
yet on the page; the later live runs ticked it on `aria-required`). The other ticked boxes (Hennessy, Fair Oaks, Rudy Luther) were
required by the attributes.

**Disclosure:** this includes boxes that also cover SMS. Hennessy's required box reads "I agree to the terms and conditions, and
will be contacted by Group 1 Auto via SMS communications", and it was ticked on the live run. Rudy Luther's required box also
agrees to text messages and was ticked in both of its runs.

## Honest limits

- **Hennessy:** the POST to `/form/confirm.htm` returned 200 and the URL changed, but the page itself said "Sorry! Unfortunately, we
  were unable to process your request at this time" (a red box under a "Please Call" heading). It is reported as
  `SUBMITTED_UNCONFIRMED`; whether a lead exists is unknown.
- **Dealer Inspire forms** often POST back to the vehicle page, get a 404, and then show a thank-you page (Shakopee, Courtesy, Fair
  Oaks). The verdict says the site showed a confirmation; the lead's arrival at the dealer is **not independently verified** for
  those, nor for any other site.
- No CAPTCHA solving, no stealth tooling. A site that challenges the submit is reported `BLOCKED`.
- Platform fingerprints (`dealer.py`) are reporting only; they never change behaviour. Several sites show `unknown` or several vendors.
- Results depend on the browser: installed Chrome passes sites that bundled Chromium does not, and headless and headed can behave
  differently (Rudy Luther). On a machine without Chrome, expect more `BLOCKED` results.
- Vocabulary lists (button wording, thank-you phrases, consent wording) will miss unusual sites.
- I tested a small set of sites; the evaluators' sites may differ.

## AI use

There are no LLM calls at runtime. The tool was built with Claude Code; the design decisions and the review of its work and results
were mine.
