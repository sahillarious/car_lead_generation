# leadbot

Deterministic (no LLM at runtime) CLI that finds a dealership's new-inventory page, opens a vehicle page, fills a
test lead form, **submits it for real by default** (use `--dry-run` to fill without submitting) and reports whether the
site confirmed receipt.

    python -m leadbot https://www.example-dealer.com/            # LIVE: prints "LIVE: submitting to <domain>", then really submits (one per domain, see ledger)
    python -m leadbot https://www.example-dealer.com/ --dry-run  # dry run: fills the form, submits nothing
    python run_batch.py urls.txt --max-live 5                    # live batch, sequential, stops after 5 submit attempts
    python run_batch.py urls.txt --dry-run                       # dry batch, 3 sites in parallel

`--live` is still accepted (it is the default now) so older scripts keep working. Every live submit creates a real lead at a real
dealership: the ledger refuses a second live submit to a domain that may already have a lead, `--allow-resubmit` overrides it.

_Work in progress: Stage 5 will expand this README (sites tested live, blockers, limitations)._

## Structural rules vs. vocabulary

Everything is generic; nothing branches on a domain or brand. Two kinds of rule exist, and fixes are labelled as such:

- **Structural**: how the page is built (visibility, overlap, frames, fixed-position containers, navigation by click).
- **Vocabulary**: word and class-name lists that will need extending as new sites appear: link/button wording
  (`inventory.py` rules, `TRIGGERS` and the stem tier, `NEVER_CLICK`, consent-button patterns, thank-you/error wording in
  `verify.py`), the **vendor-flavoured card-click selectors** (`CARD_SELECTORS` in `vehicle.py`, last-resort fallback only),
  and the platform fingerprints in `dealer.py` (reporting only, they never change behaviour).

The development site list is `examples/dev_sites.txt`.

## Results depend on the browser

The tool uses the browser installed on the machine, in this order: **Google Chrome, then Microsoft Edge, then
Playwright's bundled Chromium**. The browser actually used (and its version and user agent) is written to every
`result.json` under `browser`. `--browser-channel chrome|msedge|chromium` forces one (no silent fallback).

This matters: on 4 of the 13 development sites the bundled Chromium is blocked by Akamai ("Access Denied") on the
homepage while installed Chrome passes (see `BLOCKERS.md`, blocker 2). If Chrome and Edge are both missing the tool
still runs on bundled Chromium, but expect more `BLOCKED` results on sites behind that kind of protection.

## Submission ledger

Every live submit creates a real lead, so `submitted.json` (local, gitignored) records the domain right **before** the
submit click and fills in the outcome afterwards. A later live submit to the same domain is **refused only when an
earlier attempt may have created a lead**: it ended `CONFIRMED` or `SUBMITTED_UNCONFIRMED`, it has no recorded outcome
(the run crashed or was killed after the click), or the click itself errored. The refusal message says which, says the
earlier attempt "may have created a real lead", and names `--allow-resubmit`, the explicit override. Attempts that
provably created none (`BLOCKED`, or `FAILED_SUBMIT` from validation errors) do not block a retry.
A live `run_batch.py` (the default; not `--dry-run`) additionally requires `--max-live N` and stops after N submit attempts.

## Time limits and hangs

- **Per-site budget** (`--budget`, default 120 s): checked between steps. When it runs out the run stops with a
  screenshot and ends as `TIMEOUT`, or `BLOCKED` if a block page was visible. It stops applying once the submit click
  has happened, so a slow site cannot cut verification short.
- **Post-click watchdog** (`--verify-budget`, default 20 s): after the click, a watchdog thread guards the whole
  verification phase and each individual call in it (response-body read, page poll, screenshot). If one stalls it writes
  `verdict.json`, `result.json` and the ledger outcome from what was already collected, then ends the process. The
  verdict is `SUBMITTED_UNCONFIRMED: VERIFY_TIMEOUT` (a stalled call is **not** treated as a failed submit); 2+ signals
  already seen still count as `CONFIRMED`, and a known block as `BLOCKED`.
- **Evidence as it arrives**: each lead-related network event is appended to `network_events.jsonl` (field names only),
  a screenshot is taken ~2 s after the click (`*_post_click_2s.png`), and `result.json` is rewritten after every stage
  (`status: IN_PROGRESS` until the run ends), so a hang still leaves evidence.
- `run_batch.py` runs every site in its own process, so a hard watchdog exit never ends the batch. Dry runs (`--dry-run`) go in
  parallel (`--workers`, default 3); live batches are always strictly one site at a time, whatever `--workers` says.

Speed:
- `result.json` has `timings`: seconds per stage, and per sub-step (`nav.goto`, `nav.click`, `nav.settle`,
  `nav.consent_buttons`, `vdp.scroll`, `form.trigger_wait`, `form.fill`, `screenshot`, ...) with call counts, so a slow
  site shows where its time went. `urls_visited` lists each URL once.
- Actions without an explicit timeout give up after 5 s (navigations keep 15-30 s).
- Condition waits instead of fixed sleeps: after a navigation, wait until links/buttons/inputs stop changing (at most the
  old 4 s; dealer pages keep adding lead-form triggers 2-4 s after load, so the quiet window is deliberately not short);
  a click that has not started a navigation within 2.5 s only opened a menu (was a fixed 6 s), while a slow page that did
  start loading gets its full timeout instead of being loaded twice; after a trigger click, poll for the new form (used
  no sooner than 2 s, which input masks need); after a consent-banner click, wait until the banner no longer covers the
  target; the results-page scroll waits for the link count to settle; the consent-button search skips its 12 role
  queries when one JS pass finds no matching control.

Verdict rule (a tightening): `CONFIRMED` needs 2+ signals **and at least one that is not just page UI**: a lead-carrying POST
(our email or phone in it) with 2xx or a 301/302/303, or a thank-you URL. Thank-you text + form gone with no lead POST is
`SUBMITTED_UNCONFIRMED: UI-only confirmation, no lead POST seen`. The verdict is never finalized on the first poll: it waits a
settle window (1.5 s once CONFIRMED shows; up to 6 s for a UI-only result to see whether the POST arrives), still inside the
poll budget and watchdog, and is computed from every signal seen, so `verdict.json` agrees with itself.

What counts as the lead POST: analytics tags often echo the form's values, so "carries our email/phone" is not enough.
The POST must also be form-shaped (urlencoded, multipart or JSON) and not look like a tracker (an `image/*` response, a
204, a GIF body, a ping/beacon request, or a collect / beacon / pixel / ping / track / analytics / `.gif` URL). It may go
to the dealer's own domain or to a **third-party host** (often the dealer's CRM or lead vendor); on a third-party host it
must also not be a beacon-style endpoint (a one- or two-letter last path segment such as `/v1/t`, or event(s) / identify
/ batch / capture / metrics / log / pageview / conversion in the path), and a counted third-party POST adds the caveat
"lead POST went to a third-party host (...)". A **first-party** POST counts only if it is the form's own submit (a POST back to
the page the form is on) or it carries at least 3 of our 4 distinct values (first name, last name, email, phone; measured
from the request body, `lead_values`), and its path is not logging or telemetry (a path word `log`, `event(s)`, `telemetry`,
`metrics`, `tracking`..., including camelCase such as `/api/LogConsumer/SaveCosnumerEvents`; `/api/loglead/save` is not
one). Excluded POSTs are listed in `evidence.not_counted_posts` with the reason. It still counts only with 2xx or 301/302/303, and `CONFIRMED` still needs
two or more signals, one of them not page UI. `evidence.lead_post` names that POST and its status even when it
failed (a 404 is recorded, not hidden); `evidence.not_counted_posts` lists the lead-carrying POSTs that were set aside
and why. `verdict.json` also carries `caveats`: plain-language notes such as "form POST returned 404" or "lead POST not
observed, page navigated away". Caveats are evidence only and never change the verdict.

Required checkboxes: a visible checkbox is ticked only if it is **required** (the `required` attribute,
`aria-required="true"`, or named in a visible validation message linked to or next to it) **and** its wording is consent,
terms, privacy or acknowledgement (agree / consent / terms / conditions / privacy / acknowledge / understand / have read /
accept). Optional boxes (marketing, SMS, newsletters) are never ticked; a required box with other wording is not ticked
and the run stops at FORM; a hidden or off-screen box is never touched. Every ticked box is recorded in `form_info` and the
FORM stage detail as `consent_ticked`: its label, legend, `required_by` (how it was judged required), the consent word
matched, and `also_mentions` (communications / SMS / marketing words in the same label, so a consent that also covers
texts is visible). Required markers are re-read after the text fields are filled (sites add them by script), and once more
right before the submit click (`consent_ticked[].stage` is `fill` or `pre-submit`); a required box that cannot or must not be
ticked at that point stops the run before the click (`FAILED_FORM: REQUIRED_CHECKBOX`, no ledger entry). Before the click the
box must still be ticked, like the filled values.

Inventory index pages: some sites' new-inventory page lists model groups ("72 2027 Honda CR-V ...") rather than vehicles;
those tiles are filter links, so the page has no vehicle link. When that happens the VDP stage opens one group (a body link
to a deeper path under the inventory path, or the same path with filter parameters; tiles with the largest vehicle count
first, at most 2 tries) and picks the vehicle there. Attempts are recorded with `source: sub-listing`, and the chosen
vehicle's heuristics include `via-sub-listing`.

Final statuses: `CONFIRMED`, `SUBMITTED_UNCONFIRMED`, `BLOCKED`, `FAILED_<stage>`, `TIMEOUT`, `DRY_RUN_OK`.
