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
| richfieldbloomingtonhonda.com | CONFIRMED (doubtful, see notes) | 3 signals | http_post_ok, thanks_text, form_gone | form POST returned 500; tracker beacons (orb.ee) not counted; lead POST went to a third-party host (p.api.orb.ee) | none | unknown (Team Velocity + Dealer.com) | ~3 s | runs/20261216-223252_richfieldbloomingtonhonda.com |
| rudyluthertoyota.com | BLOCKED | VERIFY: CAPTCHA_REQUIRED | form_gone | form POST returned 404; "There is an error with the reCAPTCHA. Please try again." | "By checking "I Agree", I agree to receive communications, including text messages..." (aria-required, asterisk-or-required-text) | Dealer Inspire | ~4 s | runs/20261216-223409_rudyluthertoyota.com |

## Notes
- Fresh, never tuned on: gybuickgmc and gustmanofkaukauna, both CONFIRMED by a first-party lead POST (200) plus thank-you text.
- Richfield: the counted "lead POST" is `/api/LogConsumer/SaveCosnumerEvents` (202), a first-party consumer-event logging endpoint; the form's own POST returned 500. The verdict follows the rule, but the evidence is weaker than the other POST-based confirmations.
- Hennessy: the lead POST succeeded and the URL changed to a thank-you page, but the site also displayed an error. Kept as UNCONFIRMED by the conflict rule. A lead may exist; the ledger records it as SUBMITTED_UNCONFIRMED.
- Rudy Luther: consent box detected and ticked correctly; the submit was stopped by a reCAPTCHA error (no solver by design). Ledger: BLOCKED.
- Click-to-verdict is from run.log timestamps (click line to FINAL line), to the second.
