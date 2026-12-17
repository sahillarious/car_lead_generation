# First untuned pass: held-out sites, LIVE

- Date: 2026-12-16. Code: commit 2862057 (no code changes before or during the pass).
- Command: `python run_batch.py results/pass1_live_urls.txt --live --max-live 4 --out runs` (strictly sequential, one
  submit click per site, no retries, existing ledger `submitted.json`).
- Sites: the four held-out sites that passed the untuned dry run, exact URLs from `examples/heldout_sites.txt`.
- Batch wall clock: 160 s.

| Site | Status | Reason | Signals (first seen, s after click) | Caveats | Platform | Click to verdict | Artifacts |
|---|---|---|---|---|---|---|---|
| https://www.shakopeechevrolet.com/ | CONFIRMED | 3 signals: thanks_text, thanks_url, form_gone | thanks_url 0.0, form_gone 0.0, thanks_text 4.0 | form POST returned 404; lead POST response body unavailable (page navigated away) | Dealer Inspire | ~6 s | runs/20261216-210633_shakopeechevrolet.com |
| https://www.sportcitytoyota.com/ | CONFIRMED | 3 signals: http_post_ok, thanks_text, form_gone | all 0.0 | lead data also seen in tracker beacons, not counted (c1.orb.ee, c3.orb.ee) | unknown (Dealer Inspire + Dealer.com fingerprints) | ~5 s | runs/20261216-210730_sportcitytoyota.com |
| https://www.sandsglendale.com/ | CONFIRMED | 3 signals: http_post_ok, thanks_text, form_gone | http_post_ok 0.0, thanks_text 0.5, form_gone 0.5 | none | unknown (DealerOn + DealerSocket/Sincro fingerprints) | ~4 s | runs/20261216-210809_sandsglendale.com |
| https://www.almcars.com/ | CONFIRMED | 3 signals: http_post_ok, thanks_text, form_gone | all 8.8 | none | Dealer.com | ~12 s | runs/20261216-210838_almcars.com |

Lead POST (evidence):
- Shakopee: first-party multipart POST to the vehicle page, **404** (the verdict rests on the thank-you URL
  `/thank-you-for-submitting-your-pricing-request/`, a non-UI signal; same Dealer Inspire pattern as Courtesy Chevrolet).
- Sport City Toyota: first-party urlencoded `/form/confirm.htm`, 200, body looks like success.
- Sands Chevrolet: first-party JSON `/api/lead/save/...`, 200, body looks like success.
- ALM: first-party JSON `/api/gateway/dealers/214/crm/forms`, 200 (arrived 8.8 s after the click).

Click to verdict: from run.log (the "LIVE: clicking" line to the FINAL line, 1-second resolution).
