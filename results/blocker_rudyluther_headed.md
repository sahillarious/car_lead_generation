# Rudy Luther Toyota: one headed live diagnostic (2026-12-16)

Run: `python -m leadbot https://www.rudyluthertoyota.com/ --live --headed --browser-channel chrome` (installed Chrome 159, visible window,
otherwise identical to the headless run). One run, no retry, no code change during it. Artifacts: `runs/20261216-230821_rudyluthertoyota.com`.
Ledger before: BLOCKED (headless run). Ledger after: a second BLOCKED attempt.

## Result: BLOCKED, `VERIFY: HTTP_403`. The reCAPTCHA error did not persist; a different block appeared.

| | Headless (pass 3) | Headed (this run) |
|---|---|---|
| Form fill | all fields ok, consent box ticked | same, ticked at the fill stage (aria-required + asterisk) |
| The form's own POST (multipart to the vehicle page) | **404** | **403**, body: "Dealer Website Enable JavaScript and cookies to continue" (Cloudflare-style JS/cookie challenge page, 246 KB html) |
| Page after the click | "There is an error with the reCAPTCHA. Please try again." | modal still open and unchanged (screenshot `05_submit_result.png`): no error text, no thank-you, no visible challenge |
| Signals | form_gone | none |
| Verdict | BLOCKED: CAPTCHA_REQUIRED | BLOCKED: HTTP_403 |

What the network showed after the click (headed): reCAPTCHA Enterprise `reload` 200 (so the token was requested), then the form POST 403,
then `recaptcha/enterprise/clr` and a request to `/cdn-cgi/challenge-platform/...` (Cloudflare's challenge script) 200. No visible challenge widget
appeared at any point (`challenge_widget` empty), so there was nothing to stop for and nothing was solved or attempted.

## Reading
- Headed vs headless changes what the site does with the POST (404 vs 403), but neither lead was accepted. The site's bot defence (Cloudflare in front of
  the dealer platform, plus reCAPTCHA Enterprise on the form) rejects the automated submit in both modes. This is the same family as blockers 1, 2 and 5 in `BLOCKERS.md`.
- The consent box handling is not the cause: the box was found, judged required, and ticked in both runs.
- Not attempted (by design or instruction): solving any challenge, changing the browser fingerprint, or retrying. Status for the assessment: Rudy Luther stays BLOCKED.
