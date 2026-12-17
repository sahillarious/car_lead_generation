# Blockers log

## 1. walsermetropolitanford.com: Cloudflare 403 on homepage (2026-12-15)

Platform: Dealer Inspire (Ford), behind Cloudflare. Symptom: HTTP 403, title
"Attention Required! | Cloudflare", page text "Sorry, you have been blocked".
Tool reported `BLOCKED: CLOUDFLARE` at HOMEPAGE, as designed. No solver was built.

"Real page" check used for every attempt: HTTP 200, title "Walser Metropolitan Ford | Official Site",
and the inventory stage then found `/new-vehicles/` via nav links (score 12).

| # | Change (one variable at a time) | Result | Evidence |
|---|---|---|---|
| 0 | Baseline: headless Chromium, default UA | BLOCKED (403, Cloudflare). Reproduced on a 2nd run | runs/20261215-173029_*, runs_ladder/20261215-174739_* |
| A | `--headed` | **Real homepage**, 200. Inventory found. Passed on 2/2 runs; headless control re-run right after still blocked | runs_ladder/20261215-174722_*, 174744_* |
| B, C, D | Not needed (stopped at first working rung per plan; no stealth tooling added) | - | - |

### Why A worked (diagnostic outside the tool)
Headed vs headless was not the real variable. A 2x2 test (headed/headless x default/normal UA):

| mode | UA | result |
|---|---|---|
| headed | default (`Chrome/160...`) | 200 real page |
| headed | normal UA | 200 real page |
| headless | default (`HeadlessChrome/160...`) | **403 Cloudflare** |
| headless | UA with `HeadlessChrome` replaced by `Chrome` | **200 real page** |

The `HeadlessChrome` token in the default headless user agent is sufficient to trigger the block;
swapping only that string in headless mode passes. (Other fingerprint signals may matter on other
sites; this only shows it is sufficient here.)

Note: a curl 403 was seen earlier but is not used as evidence (different UA/TLS fingerprint).

### Final decision (2026-12-15)
Default is now **headless + a normal Chrome user agent** built from the launched browser's version
(`browser.normal_user_agent`, no hard-coded version) and the 1366x850 viewport. `--headed` and
`--browser-channel chrome` remain optional flags. No automatic retry ladder.

Caveat: the UA change was *sufficient* on Walser, but it is **not proven to be the only signal**
Cloudflare/other WAFs use. Other sites may also key on TLS fingerprint, IP reputation, or
headless-specific JS properties; those would be new blockers and get their own entries here.

Re-verification with the new default: see the Stage 1 re-run (walsermetropolitanford.com, headless, default flags).

## 2. Akamai "Access Denied" on 4 homepages (2026-12-15)

Sites: autonationhondaohare.com, autonationhyundaiohare.com, southwestkia.com, sleepyhollowchevrolet.com.
Symptom: HTTP 403, title "Access Denied", "Reference #18.xxxx", `errors.edgesuite.net` (Akamai), within ~2 s of the
first request, already with the normal-Chrome UA from blocker 1. Reported `BLOCKED: AKAMAI`.

"Real page" check: HTTP 200 + real dealer title (e.g. "Southwest Kia Dallas | New & Used Kia Dealership").

Decision (owner): test from another network (owner will try a phone hotspot and report back), and meanwhile run the
ladder one rung at a time, stopping at the first working rung.

| # | Change | Result | Evidence |
|---|---|---|---|
| 0 | Baseline: bundled headless Chromium + normal UA | 4/4 BLOCKED (403 Akamai) | runs/20261215-1824*_* |
| 1 | `--browser-channel chrome` (installed Google Chrome, still headless, same UA override) | **4/4 real homepage (200)**; all four then continued to inventory/VDP; autonationhyundaiohare reached DRY_RUN_OK | runs_ladder/20261215-1909* to 1911* |
| control | Bundled Chromium re-run right after rung 1, on 2 of the sites (autonationhondaohare, southwestkia) | still BLOCKED (403 Akamai), so the difference is the browser, not time/IP luck | runs_ladder/20261215-19115*, 19118* |
| 2 | patchright | **Not run** (rung 1 worked; stopped per plan, no stealth tooling added) | - |

Why rung 1 worked (hypothesis, not proven): Akamai Bot Manager appears to fingerprint the browser build
(TLS/HTTP2 handshake, JS/headless properties) and rejects the bundled Chromium build while accepting stock Chrome.
The UA string alone was not enough here (unlike blocker 1). I did not isolate which signal it was.

Limits: this only works where Google Chrome is installed; the evaluator's machine may not have it. Not proven to be
the only signal Akamai/others use. Owner's hotspot test (different IP) is still pending and would tell us whether IP
reputation also plays a part.

## 3. False "blocked" on mcdonoughhyundai.com: our own consent click (2026-12-15)

Log showed `consent: clicked 'Do Not Sell My Information'`; that link navigates to `/privacy-policy/`, where a Cloudflare
"Performing security verification" interstitial appeared. Cause on our side: the consent matcher included
`do not (sell|share)` patterns. Fix: drop those patterns, click only controls that stay on the same URL, and go back
if a click changed the URL (fixture-tested). Outcome of the re-run: see the Stage 2 re-run table.

## 4. Block status codes were misreported as FAILED_<stage> (2026-12-15)

geraldsubarunaperville.com returned 403 Cloudflare "Sorry, you have been blocked" on every inventory URL; the code
checked `status >= 400` before looking for a block page, so it reported FAILED_INVENTORY. Fix: check for blocks first,
treat 401/403/429 as BLOCKED in every stage, name the kind when the page identifies it, and try the remaining candidates
before concluding (BLOCKED only if none worked).

### Update after the Stage 2 re-run (Chrome channel, dry run)
- Blocker 3 (McDonough): consent fix worked, the homepage now loads. The site then fails at INVENTORY instead, see blocker 5.
- Blocker 4: Gerald now reports `BLOCKED: CLOUDFLARE` at INVENTORY (was FAILED_INVENTORY).

## 5. Cloudflare "blocked" on INVENTORY pages of two Dealer eProcess sites (2026-12-15)

geraldsubarunaperville.com and mcdonoughhyundai.com: the homepage loads (real Chrome channel), but all 6 inventory URLs
tried on each (homepage link `/search/new-<make>/?tp=new` plus 5 common paths) come back as Cloudflare block pages, so the
run reports `BLOCKED: CLOUDFLARE` at INVENTORY. Not yet investigated beyond that: no rung beyond `--browser-channel chrome`
has been tried on these two. Candidates: headed mode, patchright, a different network (owner's hotspot test).

### Ladder for blocker 5 (2026-12-15, installed Chrome 159, dry run, one variable at a time)

| Rung | Change | gerald | mcdonough | Verified by |
|---|---|---|---|---|
| 0 | baseline: headless Chrome channel, normal UA, goto | BLOCKED: CLOUDFLARE | BLOCKED: CLOUDFLARE | `runs/20261215-192*` (Stage 2 re-run) |
| 1 | navigate by CLICKING the found link (Referer kept); goto fallback also sends `Referer` | BLOCKED: CLOUDFLARE | BLOCKED: CLOUDFLARE | `runs/20261215-210729_geraldsubarunaperville.com`, `runs/20261215-210815_mcdonoughhyundai.com` |
| 2 | rung 1 + `--headed` | BLOCKED: CLOUDFLARE | BLOCKED: CLOUDFLARE | `runs/20261215-210946_geraldsubarunaperville.com`, `runs/20261215-211032_mcdonoughhyundai.com` |

What was actually exercised, honestly: on both sites the only homepage link to inventory is the "New Vehicles" dropdown
parent (`a.parent_label`, `/search/new-<make>/?tp=new`). Clicking it toggles a menu and does not navigate (checked: URL
unchanged after the click, no navigation request), so the tool fell back to `goto` WITH a Referer header, and every
later candidate (sitemap/common paths) was a `goto` as well. So rung 1 tested "goto with Referer", not "followed a real
click", on these two sites. Click navigation itself is verified by fixture tests (`tests/test_navigation.py`: Referer sent,
`target=_blank` handled, hidden link falls back).

The block page (screenshot `02_inventory.png` of the headed Gerald run) reads "Sorry, you have been blocked. You are
unable to access dealereprocess.org ... The action you just performed triggered the security solution", i.e. a Cloudflare
WAF rule page, not a JS/Turnstile challenge. A rule block is not something headed mode, Referer or UA changes. I did
not try patchright (the next rung): a stealth patch changes browser fingerprints, and the evidence points to a firewall
rule on the request, not a fingerprint check. Owner's hotspot test (different IP) is still pending and is the remaining
informative experiment. Decision: keep `BLOCKED: CLOUDFLARE` for these sites.

### Rung 3 for blocker 5: collapsed-menu navigation (2026-12-15, installed Chrome, headless, dry run)

New generic behaviour: if the inventory link is hidden in a collapsed menu, open the parent (hover, then click; go back if
the toggle was a real link that navigated), and if clicking the link only toggles a menu, click the best newly revealed link.
Fixture-tested (`tests/test_navigation.py`: toggle-only parent, hover menu, click-toggle menu, navigating toggle undone,
full `find_inventory` on a dropdown-only homepage).

| Site | Result | Evidence |
|---|---|---|
| geraldsubarunaperville.com | `BLOCKED: CLOUDFLARE` at INVENTORY | `runs/20261215-215353_geraldsubarunaperville.com` |
| mcdonoughhyundai.com | `BLOCKED: CLOUDFLARE` at INVENTORY | `runs/20261215-215434_mcdonoughhyundai.com` |

Log line on both: `navigate: click did not navigate and revealed no usable link`. Checked directly on Gerald: hovering the
"New Vehicles" label reveals nothing; clicking it opens a mega menu whose newly visible links are only "Subaru
Incentives", "Research New Subaru Model" and "Brochures". There is no inventory link in the menu other than the parent's own
href, so the tool fell back to `goto` of the same URL, which the WAF rule blocks. The menu fix is correct but does not
change the outcome. Decision (as instructed): keep `BLOCKED: CLOUDFLARE`.

_Note: the `runs/` and `runs_ladder/` evidence folders are gitignored and the ladder folder was deleted locally after
the results were recorded above, so the evidence paths in blockers 1 and 2 no longer exist on disk._

## 6. richfieldbloomingtonhonda.com: zero vehicle links on /inventory/new (2026-12-16, held-out dry run)

Untuned held-out dry run: `FAILED_VDP: NO_VEHICLE_FOUND`, 0 candidates. Read-only investigation: no lazy load to wait for,
no shadow DOM, no iframe (the only iframe is `about:blank`). The page is an **index of model groups**, not vehicles
("Results: 304 Vehicles"; tiles such as "72 2027 Honda CR-V Finance starting at $498/Month", no VINs or sticker prices).
Each tile is an `<a class="vehicle-box">` to `/inventory/new/honda/cr-v?paymenttype=finance&years=2027&instock=true`,
which the scorer correctly rejects as a filter link, and `CARD_SELECTORS` does not match `vehicle-box`, so the card
fallback did nothing. One level down, the group's listing has normal VIN links (`/viewdetails/new/<vin>/2027-honda-cr-v-suv`).

Cause: **generic** (an inventory page of model groups, with the vehicles one level down). Generic fix, not site-specific:
when the inventory page yields no vehicle link, open a sub-listing (a body link to a deeper path under the inventory path,
or the same path with filter parameters, largest vehicle count first, at most 2 tries) and pick the vehicle there.
Tests: `tests/test_generic_fixes.py` (pure ranking, end-to-end descent, give-up after 2 empty groups, no descent on a
normal results page). Result in the second pass: see `results/pass2_after_generic_fixes.md`.
