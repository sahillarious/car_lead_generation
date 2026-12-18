# Third pass: LIVE, after the generic fixes (2026-12-16)

Code: commit dec20ba (late required-marker re-check) on top of 8596a5d. Run: `run_batch.py results/pass3_live_urls.txt --live --max-live 6`,
strictly sequential, one submit click per site, no retries, no code changes during the pass. Wall clock 352.9 s.
Part 2 dry runs first: Rudy Luther ticked its box (asterisk marker); Fair Oaks 3 runs: phone read back `(847) 654-3210` every time, box ticked in 2 of 3 (run 2 did not detect it as required).

| Site | Status | Reason | Signals | Caveats | consent_ticked | Platform | Click to verdict | Artifacts |
|---|---|---|---|---|---|---|---|---|
| gybuickgmc.com | CONFIRMED | 3 signals | http_post_ok, thanks_text, form_gone | lead data also seen in a tracker beacon (analytics.onevision.ai), not counted | none | unknown | ~3 s | runs/20261216-222926_gybuickgmc.com |
| gustmanofkaukauna.com | CONFIRMED | 3 signals | http_post_ok, thanks_text, form_gone | none | "By clicking this box, I agree to receive in-person..." (asterisk/required text) | unknown (DealerOn + DealerSocket/Sincro) | ~11 s | runs/20261216-222957_gustmanofkaukauna.com |
| hennessyauto.com | SUBMITTED_UNCONFIRMED | conflicting: error text visible with signals | http_post_ok, thanks_url, form_gone (+ error text) | page showed "Sorry! Unfortunately, we were unable to process your request..." although `/form/confirm.htm` returned 200 and the URL moved to a thank-you page | "I agree to the terms and conditions, and will be contacted by Group 1 Auto via SMS communications." (required-attribute, aria-required, invalid-state) | Dealer.com | ~16 s | runs/20261216-223048_hennessyauto.com |
| fairoaksford.com | CONFIRMED | 3 signals | thanks_text, thanks_url, form_gone | form POST returned 404; lead POST response body unavailable (page navigated away) | "I understand" (aria-required) | unknown | ~7 s | runs/20261216-223137_fairoaksford.com |
| richfieldbloomingtonhonda.com | CONFIRMED (replayed: unchanged, see notes) | 3 signals | http_post_ok, thanks_text, form_gone | form POST returned 500; tracker beacons (orb.ee) not counted; lead POST went to a third-party host (p.api.orb.ee) | none | unknown (Team Velocity + Dealer.com) | ~3 s | runs/20261216-223252_richfieldbloomingtonhonda.com |
| rudyluthertoyota.com | BLOCKED | VERIFY: CAPTCHA_REQUIRED | form_gone | form POST returned 404; "There is an error with the reCAPTCHA. Please try again." | "By checking "I Agree", I agree to receive communications, including text messages..." (aria-required, asterisk-or-required-text) | Dealer Inspire | ~4 s | runs/20261216-223409_rudyluthertoyota.com |

## Notes
- Fresh, never tuned on: gybuickgmc and gustmanofkaukauna, both CONFIRMED by a first-party lead POST (200) plus thank-you text.
- Richfield (first reading, **corrected below**): the picked "lead POST" was `/api/LogConsumer/SaveCosnumerEvents` (202), a first-party consumer-event logging endpoint, and I wrongly called the form POST a 500 (that 500 was one of two attempts at the third-party `p.api.orb.ee/leads/submit`, the second returned 202).
- Hennessy: the lead POST succeeded and the URL changed to a thank-you page, but the site also displayed an error. Kept as UNCONFIRMED by the conflict rule. A lead may exist; the ledger records it as SUBMITTED_UNCONFIRMED.
- Rudy Luther: consent box detected and ticked correctly; the submit was stopped by a reCAPTCHA error (no solver by design). Ledger: BLOCKED.
- Click-to-verdict is from run.log timestamps (click line to FINAL line), to the second.

## Reclassified by offline replay after the lead-POST rule fix (2026-12-16)
Rule: a first-party POST counts only if it is the form's own submit POST or carries >= 3 of our 4 values, and its path is not logging/telemetry.
`python replay_runs.py runs` re-evaluated all 15 recorded live runs with the current rules (no browser, no network). No verdict changed.

| Run | Before | After | Why |
|---|---|---|---|
| richfieldbloomingtonhonda.com | CONFIRMED (http_post_ok, thanks_text, form_gone) | **CONFIRMED, same signals** | `/api/LogConsumer/SaveCosnumerEvents` (202) is now excluded ("logging/telemetry path"), **but the run also holds the real lead POST**: first-party `/api/loglead/save`, 200, 4 of 4 values, response body a lead id; plus third-party `p.api.orb.ee/leads/submit` 202. Evidence `lead_post` now names `/api/loglead/save`. |

The expected "Richfield becomes SUBMITTED_UNCONFIRMED" does not happen: the earlier doubt came from reading only the picked POST, not the whole call list. So the Richfield ledger entry stays CONFIRMED; nothing was run live.
The replay also differed for two older runs (AutoNation Honda, Courtesy) only because their stored verdicts were written under older evidence rules (Courtesy counted a Tealium GIF as http_post_ok; AutoNation recorded 2 signals before the settle window), not because of this rule; both remain CONFIRMED.

## Correction found 2026-12-17 (delivery check): Gustman's ticked box was optional
Gustman's `consent_ticked` entry was judged required by `asterisk-or-required-text`. The label reads "...I understand that my consent is not
required for purchase": the text rule matched "required" inside "not required". The box is an optional telemarketing/texting consent, so
it should not have been ticked (the lead was still CONFIRMED by http_post_ok + thanks_text + form_gone). The same rule would tick Naperville's
identical TCPA box in a dry run today. Not fixed yet (no code changes in the delivery stage); proposed fix: ignore "required" when negated
("not required", "no ... required") and treat only an asterisk or a "(required)"-style marker as a text marker.
