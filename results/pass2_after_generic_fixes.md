# Second pass (after generic fixes): DRY RUN

Date: 2026-12-16. Code: commit 8596a5d (required-consent checkboxes, third-party lead POSTs, model-group inventory pages).
Mode: **dry run** (`run_batch.py results/pass2_dry_urls.txt`, 3 workers). Nothing was submitted, so there are no signals,
caveats or click-to-verdict times; the seconds are the whole dry run (homepage to filled form). Wall clock: 84.1 s for 6 sites.

| Site | Status | Reason | Signals | Caveats | Platform | Seconds | Artifacts |
|---|---|---|---|---|---|---|---|
| rudyluthertoyota.com | DRY_RUN_OK | form filled and read back; nothing submitted | n/a (dry) | **consent box NOT ticked, not seen as required this time (see below)** | Dealer Inspire | 43.3 | runs/20261216-213823_rudyluthertoyota.com |
| hennessyauto.com | DRY_RUN_OK | form filled and read back; nothing submitted | n/a (dry) | ticked a required consent box that also covers SMS | Dealer.com | 30.6 | runs/20261216-213823_hennessyauto.com |
| fairoaksford.com | DRY_RUN_OK | form filled and read back; nothing submitted | n/a (dry) | ticked required "I understand" | unknown (DealerOn + Dealer Inspire + Team Velocity + Dealer.com + Jazel) | 44.3 | runs/20261216-213823_fairoaksford.com |
| richfieldbloomingtonhonda.com | DRY_RUN_OK | form filled and read back; nothing submitted | n/a (dry) | vehicle found via a sub-listing (CR-V group, 72 vehicles) | unknown (Team Velocity + Dealer.com) | 50.3 | runs/20261216-213856_richfieldbloomingtonhonda.com |
| gybuickgmc.com | DRY_RUN_OK | form filled and read back; nothing submitted | n/a (dry) | contact-preference radio preselected by the site (Phone Call), left as is | unknown (no fingerprint) | 24.1 | runs/20261216-213908_gybuickgmc.com |
| gustmanofkaukauna.com | DRY_RUN_OK | form filled and read back; nothing submitted | n/a (dry) | optional TCPA box left unticked (correct) | unknown (DealerOn + DealerSocket/Sincro) | 31.2 | runs/20261216-213909_gustmanofkaukauna.com |

## Before and after, same sites (untuned held-out dry run, then this pass)

| Site | Untuned dry run | After generic fixes |
|---|---|---|
| rudyluthertoyota.com | FAILED_FORM: required checkbox | DRY_RUN_OK, but **not because of the fix** (see below) |
| hennessyauto.com | FAILED_FORM: required checkbox | DRY_RUN_OK, required consent box ticked |
| fairoaksford.com | FAILED_FORM: checkbox + phone readback '' | DRY_RUN_OK, "I understand" ticked; phone read back `(847) 654-3210` this time |
| richfieldbloomingtonhonda.com | FAILED_VDP: NO_VEHICLE_FOUND | DRY_RUN_OK via sub-listing |
| gybuickgmc.com | (not run before) | DRY_RUN_OK |
| gustmanofkaukauna.com | (not run before) | DRY_RUN_OK |

## Ticked boxes (from `form_info.consent_ticked`)

| Site | Label | Judged required by | Consent word | Also mentions |
|---|---|---|---|---|
| hennessyauto.com | "I agree to the terms and conditions, and will be contacted by Group 1 Auto via SMS communications." | required-attribute, aria-required | agree | communications, contacted, sms |
| fairoaksford.com | "I understand" (legend "Disclaimer:*") | aria-required | understand | (none) |

## Open issue: Rudy Luther's required-ness detection depends on timing

Same form ("Ask a Question" via "Ask Us a Question"), same vehicle, same box (`input_10001.1`, "By checking "I Agree", I
agree to receive communications, including text messages, ..."). In the untuned run the scan saw it as (loosely)
required; in this run it saw no `required`, `aria-required` or asterisk at all, so the box was neither ticked nor
blocking. An earlier read-only probe saw `aria-required="true"`. The site most likely adds its required markers with a
script after the form renders (Fair Oaks does the same; its first probe also missed them). So this DRY_RUN_OK does **not**
show that the fix works on Rudy Luther. A live run could leave the box unticked and be refused by the site's validation
(FAILED_SUBMIT, no lead). Not fixed: reported for a decision.
