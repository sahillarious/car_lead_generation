# Counts and labels (2026-12-18)

The label "untuned 6 of 10" was wrong and is retracted. These are the figures, all from the ledger and the results files.

| Set | Sites | Result |
|---|---|---|
| Dev set, live | lenzen, naperville, legacy, autonationhondaohare, courtesychev (+ edenprairienissan, hung) | 5 confirmed |
| First pass, code frozen, 8 held-out sites | shakopee, richfield, rudyluther, hennessy, sportcity, fairoaks, sands, alm | **4 of 8 confirmed** (shakopee, sportcity, sands, alm); the other 4 stopped before submitting (dry run: richfield at VDP; rudyluther, hennessy, fairoaks at FORM) |
| After generic fixes, the same 8 | same | **6 of 8 confirmed** (+ fairoaks, richfield); hennessy SUBMITTED_UNCONFIRMED, rudyluther BLOCKED |
| Two fresh sites, run only after the generic fixes | gybuickgmc, gustmanofkaukauna | **2 of 2 confirmed** |
| All 10 after the fixes | | **8 of 10 confirmed** |

The fresh sites were unseen, but the code was not frozen when they ran.

## Gustman consent box (factual note)
The live Gustman submission (run 20261216-222957) ticked an optional TCPA / in-person-contact consent box ("...I agree to receive in-person or
automated telemarketing calls and texts ... I understand that my consent is not required for purchase.") because the required-text marker matched
"required" inside "not required". The bug is fixed (negated or optional wording never counts as a required marker). The ledger status stays CONFIRMED.

### Audit of recorded `consent_ticked` entries (all runs in `runs/`, live and dry; 10 entries)
Boxes ticked ONLY on a text marker that the new rule rejects:

| Run | Mode | Status | Required by (recorded) | Label ends |
|---|---|---|---|---|
| 20261216-222957_gustmanofkaukauna.com | live | CONFIRMED | asterisk-or-required-text | "...I understand that my consent is not required for purchase." |
| 20261216-222505_rudyluthertoyota.com | dry | DRY_RUN_OK | asterisk-or-required-text | "...and understand [that no consent to texting is required to purchase a vehicle]" (label truncated at 200 chars in the record) |

All other entries were ticked on `required` / `aria-required` / `:invalid` and are unaffected. Rudy Luther's two live runs also had `aria-required`.
The audit recomputes the rule on the recorded label text; a marker element next to the box is not recorded, so it cannot be re-derived.
