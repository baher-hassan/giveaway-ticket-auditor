# Giveaway & Drop Ticket Audit Guidelines

**Scope:** Donation / hosting support tickets only. Claim, reroll, and giveaway-ban enforcement tickets are excluded from this ruleset.

---

## Important Transcript Reading Rules

1. **Edited Messages (`(edited)`):** Ticket Tool legacy transcripts only display the **final post-edit text** of any edited message (it does not preserve edit history). When a donor edits their giveaway form after a staff member corrects them, always evaluate the **final agreed terms** (the post-edit form + staff's final confirmed giveaway message draft) and **never** mark a contradiction simply because an earlier staff message referred to pre-edit form text.
2. **`?gform2` `Roles:` Line & Transcript Visibility Limits:**
   - The updated `?gform2` bot embed prints a **`Roles:`** line listing the donor's Discord roles (highest `@Level N` role from Level 5 to 100, giveaway-banned status, VIP roles `Staff`/`Ex-Staff`/`Honoured`/`Booster`, `Stocker`/`Senior Stocker`, and Moderator+ roles: `Moderator`, `Senior Moderator`, `Junior Admin`, `Admin`, `Senior Admin`, `Manager`, `Associate Director`, `Server Director`).
   - If `?gform2` was **not** run (legacy transcripts or user pasted form directly) and role metadata does not appear in chat, mark role-dependent rules (`R6` level/ban/VIP-access, `R3` gift card role, `R10` staff role) as `NOT_VISIBLE_IN_TRANSCRIPT` rather than `FAIL` or `UNCLEAR`.
   - **Open-ticket count (`> 2` open tickets)** is manually checked outside transcripts and is **never** a reason to mark `R6` as `NOT_VISIBLE_IN_TRANSCRIPT` or `FAIL`.
3. **Main Staff Attribution:** In `ticket.staff`, list only the **MAIN staff** member(s) who reviewed, drafted, held, or launched the ticket (do not list staff who only made a minor contribution such as pasting a winner's ticket ID days later).
4. **Zero Leniency on Exact Shark Thresholds & Elvebredd Frost Rounding:** Shark value floors are strict (`0.39` Shark is disqualified — never round up to `0.40`; `4.99` Shark is a Drop — never round up to `5.00`). For Frost conversions (`R4`, `R6`, `R9`), `1.0` Frost Value is **`FR` Frost Dragon** (`Frost Dragon`, Normal, `FR`), never `NP`. Match Elvebredd's Frost calculator tab by summing exact Shark values, dividing by `FR` Frost Dragon, and rounding half-up to 2 decimal places (`round_half_up(sum_shark / FR_Frost_Dragon, 2)` — e.g., `32.55 / 335 = 0.0972` displays and evaluates as `0.10` Frost).
5. **Authoritative Discord Channel Map (Guild `1128017896648491068`):**
   - **DROP:** `1171493032902787183` (`https://discord.com/channels/1128017896648491068/1171493032902787183`)
   - **GIVEAWAY:** `1131276440839659580` (`https://discord.com/channels/1128017896648491068/1131276440839659580`)
   - **VIP_GIVEAWAY:** `1270526322434769087` (`https://discord.com/channels/1128017896648491068/1270526322434769087`)
   - **STAFF_GIVEAWAY:** `1169399065637818378` (`https://discord.com/channels/1128017896648491068/1169399065637818378`)
   - **GW_PROOFS (`#gw-proofs` — Regular Drops & Regular Giveaways):** `1131385166238072883` (`https://discord.com/channels/1128017896648491068/1131385166238072883`)
   - **VIP_GW_PROOFS (`#vip-gw-proofs` — VIP Drops & VIP Giveaways):** `1287769842237313054` (`https://discord.com/channels/1128017896648491068/1287769842237313054`)
   - **STAFF_GW_PROOFS (`#staff-gw-proofs` — Staff Drops & Staff Giveaways):** `1256697803925749860` (`https://discord.com/channels/1128017896648491068/1256697803925749860`)

---

### R1 — Complete Giveaway Form
- **Rule ID:** `R1`
- **Title:** Complete Giveaway Form
- **Severity:** `CRITICAL`
- **Applies When:** Every donation / hosting giveaway or drop ticket (unless rejected/cancelled before approval).
- **Pass Criteria:** Before staff approves or launches the giveaway/drop, the donor provides all required details: giveaway type (`Drop`, `Regular`, `VIP`, or `Staff`), duration, claim time, exact donated prize item(s)/pet(s), winner count (and explicit prize split if `> 1` winner), and ownership proof.
- **Fail Criteria:** Staff approves, starts, or closes the ticket as accepted while any required form field or prize split (for multi-winner tickets) is missing or ambiguous.
- **Unclear / Visibility Rules:** If the ticket was cancelled or closed without launching because the donor stopped responding, mark `NOT_APPLICABLE` (or `PASS` if staff properly requested missing info and never launched).
- **Evidence Required:** Verbatim quote of the final giveaway form message (plus any follow-up clarifications) and staff approval/launch message.
- **False Positives to Avoid:** Do not fail if the donor omitted a field in message #1, staff requested it, and the donor provided or edited it in a later message before launch.

### R2 — Ownership Proof Screenshot
- **Rule ID:** `R2`
- **Title:** Ownership Proof Screenshot
- **Severity:** `CRITICAL`
- **Applies When:** Every accepted Adopt Me or House donation ticket (and any item requiring ownership proof).
- **Pass Criteria:** Donor attaches a valid, legible Adopt Me backpack/inventory screenshot (cropped single pet tiles and scribbled/redacted backpack screenshots are allowed for now, as long as the donated pet/item, variant, potions, and quantity are clearly visible) or house screenshot/item count for houses matching the final agreed prize.
- **Fail Criteria:** Staff approves or launches the giveaway/drop with no ownership screenshot provided, or the screenshot shows a different pet/variant/potion/quantity than what was listed and launched without correction.
- **Unclear / Visibility Rules:** If the attached Discord image link has expired or fails to render (`EXPIRED_IMAGE` / `UNREADABLE`), mark `UNCLEAR` — **never** fail solely for CDN expiry and **never** guess pet modifiers from chat text alone.
- **Evidence Required:** Image check entry (`message_ref`, `status`, `observed_items`) matching the prize list.
- **False Positives to Avoid:** Do not fail if the donor initially forgot the screenshot or posted the wrong pet and corrected it via a follow-up screenshot before launch, or if they provided a cropped single pet tile / scribbled backpack where the prize is clearly readable.

### R3 — Eligible Item Types & Exact Value Placement
- **Rule ID:** `R3`
- **Title:** Eligible Item Types & Exact Value Placement
- **Severity:** `CRITICAL`
- **Applies When:** Every donation / hosting ticket.
- **Pass Criteria:**
  1. Prize consists strictly of **Adopt Me**, **Discord Shop / Nitro**, or **Robux** items.
  2. Placement matches exact per-winner / item-type thresholds (zero leniency):
     - **Adopt Me (per-winner Shark value on `elvebredd.com`):**
       - **Regular (default when VIP/Staff not stated):**
         - `< 0.4` Shark: **Disqualified** (cannot be given away).
         - `0.4 <= v < 5.0` Shark: **Drop** (`#drops`).
         - `>= 5.0` Shark: **Giveaway** (`#giveaways`).
       - **VIP (when host requests VIP; `#vip-giveaways`):**
         - `< 3.5` Shark: **Disqualified** for VIP.
         - `3.5 <= v < 5.0` Shark: **VIP Drop** (`#vip-giveaways`, follows Drop duration/winner/claim/bypasser limits).
         - `>= 5.0` Shark: **VIP Giveaway** (`#vip-giveaways`, follows Giveaway limits).
         - Eligible without holding for `Staff`, `Ex-Staff`, `Honoured`, `Booster`; non-VIP hosts are still allowed in `#vip-giveaways` if staff holds the prize first (`R6(g)`).
       - **Staff (explicitly stated by host; `#staff-giveaways`):**
         - `< 0.4` Shark: **Disqualified**.
         - `0.4 <= v < 5.0` Shark: **Staff Drop** (`#staff-giveaways`, follows Drop limits).
         - `>= 5.0` Shark: **Staff Giveaway** (`#staff-giveaways`, follows Giveaway limits).
     - **Robux (per-winner):**
       - Dollar-denominated Gift Cards convert at **`$1 = 100 Robux`** (`$5 = 500`, `$10 = 1,000`, `$25 = 2,500`, `$50 = 5,000`).
       - `< 100` Robux: **Disqualified**.
       - `100 <= r <= 499` Robux: **Drop**.
       - `>= 500` Robux: **Giveaway**.
       - Robux Gift Cards / Robux Passes: allowed **only** for `Stocker`, `Senior Stocker`, or Moderator+ (`Moderator`, `Senior Moderator`, `Junior Admin`, `Admin`, `Senior Admin`, `Manager`, `Associate Director`, `Server Director`).
     - **Houses:**
       - Empty houses: **Disqualified** (cannot be given away).
       - Small + Not So Detailed (`100–2,000` items): **Drop**.
       - Big + Heavily Detailed (`2,000+` items): **Giveaway**.
     - **Discord Nitro / Discord Shop items:** Always placed in **Giveaways** (`#giveaways`, or VIP/Staff channel if requested as VIP/Staff).
  3. On tickets older than 24 hours where today's live Elvebredd value disagrees with staff's placement (or sits near Shark/Frost boundaries), the **Value Updates** history on `elvebredd.com` confirms the prize qualified on the ticket date.
- **Fail Criteria:**
  - Non-eligible item type approved (anything outside Adopt Me / Discord Shop / Robux).
  - Empty house approved.
  - Per-winner value falls below the strict floor (e.g., `0.39` Shark, `3.49` Shark for VIP, or `99` Robux) or is placed in the wrong tier/category on the ticket date.
  - Robux Gift Card / Robux Pass approved for someone confirmed (via `?gform2` `Roles:` or chat) not to hold `Stocker`, `Senior Stocker`, or Moderator+.
- **Unclear / Visibility Rules:**
  - Any item not listed on `elvebredd.com` (and not Robux / House / Discord Shop) → `UNCLEAR`.
  - If a ticket is `> 24h` old and today's value disagrees with staff's placement, check **Value Updates** history on `elvebredd.com`: if history confirms staff was right on the ticket date → `PASS`; if history confirms staff was wrong → `FAIL`; if history is unavailable/ambiguous → `UNCLEAR`. Never use Value Updates to waive an exact threshold (`0.39` is always `FAIL`).
  - For Robux Gift Card / Pass role check, inspect `?gform2` `Roles:` first; if `?gform2` was not run and the host's role isn't visible in chat (and value passes), mark `NOT_VISIBLE_IN_TRANSCRIPT`.
- **Evidence Required:** Per-winner valuation breakdown from `audit_tools.py evaluate-math`, item category, `?gform2` role check (for Robux Gift Cards/Passes), and Value Updates check notes if triggered.
- **False Positives to Avoid:** Do not sum the total prize pool for Adopt Me / Robux category placement — always evaluate **every single winner's** individual payout (`min(winner_payout)`).

### R4 — Duration & Max Winners Limits
- **Rule ID:** `R4`
- **Title:** Duration & Max Winners Limits
- **Severity:** `CRITICAL`
- **Applies When:** Every accepted Drop or Giveaway.
- **Pass Criteria:**
  - **Drops (Regular Drops, VIP Drops `3.5–4.99` Shark, and Staff Drops `0.4–4.99` Shark):** Duration between `10 minutes` and `1 day` (`1440 minutes`); maximum **5** winners.
  - **Giveaways (Regular, VIP `>= 5.0` Shark, Staff `>= 5.0` Shark, Houses `2,000+`, Nitro):** Minimum `30 minutes`; maximum **5 days** (`7200 minutes`) when **total prize pool** `< 0.3` Frost Value (using **`FR` Frost Dragon**), or maximum **7 days** (`10080 minutes`) when total prize pool `>= 0.3` Frost Value; maximum **10** winners.
  - **Robux Giveaways:** Minimum `30 minutes`; maximum **3 days** (`4320 minutes`) when **per-winner** payout `<= 5,000` Robux, or maximum **7 days** (`10080 minutes`) when per-winner payout `> 5,000` Robux; maximum **10** winners.
- **Fail Criteria:** Duration is shorter than the minimum, exceeds the applicable maximum, or winner count exceeds the category cap (`> 5` for Drops/VIP Drops/Staff Drops, `> 10` for Giveaways).
- **Unclear / Visibility Rules:** If duration or winner count cannot be converted cleanly (e.g., mixed category without Frost value), mark `UNCLEAR`.
- **Evidence Required:** Final agreed duration, winner count, total Frost value (`FR` Frost Dragon baseline), and `evaluate-math` result.
- **False Positives to Avoid:** Remember the `0.3` Frost duration cap uses the **total prize pool**, whereas Robux `5,000` uses **per-winner** Robux; VIP Drops (`3.5–4.99`) and Staff Drops (`0.4–4.99`) use Drop limits even though they are posted in `#vip-giveaways` / `#staff-giveaways`.

### R5 — Claim Time Formula
- **Rule ID:** `R5`
- **Title:** Claim Time Formula
- **Severity:** `CRITICAL`
- **Applies When:** Every accepted Drop or Giveaway.
- **Pass Criteria:**
  - **Drops (Regular Drops, VIP Drops, and Staff Drops):** Maximum claim time is `12 hours` (`720 minutes`).
    - If duration is `10–20 minutes`: minimum claim time is `10 minutes`.
    - If duration is `> 20 minutes`: minimum claim time is `duration / 2`.
  - **Giveaways (Regular / VIP / Staff `>= 5.0` Shark / Robux / Nitro):**
    - If duration is `30 minutes – 1 day` (`30–1440 minutes`): claim time must be `>= duration / 2` and `<= 1 day` (`1440 minutes`).
    - If duration is `> 1 day`: claim time must be `>= 12 hours` (`720 minutes`) and `<= 1 day` (`1440 minutes`).
- **Fail Criteria:** Final agreed claim time falls below the minimum formula or exceeds the category maximum (`12h` for Drops/VIP Drops/Staff Drops, `24h` / `1d` for Giveaways).
- **Unclear / Visibility Rules:** None when duration and claim time are stated.
- **Evidence Required:** Final agreed duration, claim time, and `evaluate-math` output.
- **False Positives to Avoid:** Always evaluate the **final agreed** claim time (e.g., after staff corrected a donor's initial invalid claim time in chat/message draft).

### R6 — Always Hold Triggers & Proof
- **Rule ID:** `R6`
- **Title:** Always Hold Triggers & Proof
- **Severity:** `CRITICAL`
- **Applies When:** Every accepted Drop or Giveaway:
  - `(a)` Total prize pool `>= 0.1` Frost Value (using **`FR` Frost Dragon**, Elvebredd 2-decimal rounded) (computable).
  - `(b)` Over `18` items/pets (`19+` total items) (computable).
  - `(c)` Discord Nitro or Discord Profile Effects (must be held via the host sending the links in staff's DMs) (computable).
  - `(d)` Host is **strictly below server Level 10** (`< Level 10`, i.e., no `@Level 10` or higher role in `?gform2` `Roles:` — Level 10 itself does **not** require a hold).
  - `(e)` Host is giveaway-banned (visible via `?gform2` `Roles:` or chat).
  - `(f)` *(Open-ticket count `> 2` is manually checked outside transcripts — do not flag or mark `NOT_VISIBLE_IN_TRANSCRIPT` for this.)*
  - `(g)` Host without VIP/Staff access (`Staff`, `Ex-Staff`, `Honoured`, `Booster` for VIP; `Staff` for Staff giveaways) requests a VIP or Staff giveaway/drop — allowed in `#vip-giveaways` / `#staff-giveaways` **only if staff holds the prize first**.
- **Pass Criteria:**
  - If any computable or confirmed trigger (`(a)–(e)`, `(g)`) applies, staff holds the prize and the transcript contains valid proof: either a completed Adopt Me trade screenshot posted in the ticket (e.g., `"proof of hold"`, visually matched to the donated items) OR explicit chat confirmation of receiving/holding the pet or Nitro/Profile Effect DM links.
  - If `?gform2` `Roles:` is present and confirms `(d)` level `>= 10`, `(e)` not giveaway-banned, and `(g)` access (or Regular giveaway/drop), AND computable triggers `(a)–(c)` do NOT apply → mark **`PASS`**!
- **Fail Criteria:** A computable or transcript/role-confirmed Always Hold trigger applies (`>= 0.1` total Frost, `> 18` items, Nitro/Profile Effects, `< Level 10`, giveaway-banned, or non-VIP/non-Staff hosting VIP/Staff) and staff launches/closes the giveaway without holding the prize or recording hold proof.
- **Unclear / Visibility Rules:**
  - If a hold trade screenshot is attached but expired (`EXPIRED_IMAGE`) and there is no explicit chat confirmation of receipt, mark `UNCLEAR`.
  - Only mark `NOT_VISIBLE_IN_TRANSCRIPT` if triggers `(a)–(c)` do NOT apply AND `?gform2` was **not** run (so level/ban/access roles cannot be observed in the transcript).
- **Evidence Required:** Trigger breakdown (`evaluate-math` + `?gform2` `Roles:` check), hold screenshot check (`TRADE_HOLD`), or chat/DM receipt quote.
- **False Positives to Avoid:** Total Frost `>= 0.1` for Always Hold is evaluated on the **total prize pool** using `FR` Frost Dragon; Level 10 does not trigger `(d)`; open-ticket count `(f)` is manually checked and does not make `R6` invisible.

### R7 — Banned Requirements
- **Rule ID:** `R7`
- **Title:** Banned Requirements
- **Severity:** `CRITICAL`
- **Applies When:** Every accepted Drop or Giveaway that includes user requirements.
- **Pass Criteria:** Final approved requirements contain **none** of the banned categories:
  1. Any form of promoting (including reacting to art images).
  2. Anything remotely NSFW (e.g., `"Call <person> daddy"`).
  3. Anything that spreads negativity.
  4. Voice Chat (VC) or Voice Message requirements.
  5. Text wall / spam requirements (including `"write a paragraph"`).
  6. Counting requirements.
  7. Requirements praising people who break the rules.
  8. Direct Message (DM) requirements.
  9. Requirements in channels that do not allow going off-topic (e.g., `#wfl`, `#am-discussion`, `#trading`).
  10. Appreciation / compliment requirements (e.g., `"Say something nice to/about <person>"`) in general channels (`#chat`/`#general`) — see `R11` for allowed `#appreciations` usage. *(Note: `"Happy birthday"` wishes in `#chat`/`#general` are explicitly allowed.)*
- **Fail Criteria:** Staff approves or launches a giveaway/drop whose final requirements include any banned requirement above.
- **Unclear / Visibility Rules:** If a requirement references an unrecognized channel or ambiguous phrase that could be promoting/NSFW/off-topic-disallowed, mark `UNCLEAR`.
- **Evidence Required:** Exact quote of final approved requirements in the giveaway message draft.
- **False Positives to Avoid:** Do not fail if the donor initially proposed a banned requirement (e.g., in `#am-discussion`) and staff corrected them so the final launched draft complies, and do not fail `"happy birthday"` requirements in `#chat`/`#general`.

### R8 — Same-Day Discord Ping Consent Screenshot
- **Rule ID:** `R8`
- **Title:** Same-Day Discord Ping Consent Screenshot
- **Severity:** `CRITICAL`
- **Applies When:** Any Drop or Giveaway whose final requirements require participants to ping **someone other than the host/donor themselves**.
- **Pass Criteria:** Host provides a **same-day** screenshot **on Discord** (NOT WhatsApp, Roblox, or any other app) showing the person explicitly agreeing to be pinged *for a giveaway* — either:
  - A screenshot of the host's **Discord DMs** with the person agreeing to be pinged, OR
  - A screenshot / forwarded message of the host asking them **in the server** and them agreeing.
  The screenshot must show **`Today`** or today's clock time (consistent with launch day). If there is a multi-day delay before launch, staff must obtain a fresh screenshot from **today**.
- **Fail Criteria:** Staff launches a third-party ping requirement with no Discord consent screenshot, an off-platform screenshot (WhatsApp/Roblox/etc.), a screenshot missing agreement for a giveaway ping, or an outdated consent screenshot showing **`Yesterday`**, **`2 days ago`**, **`a week ago`**, or any prior calendar date without a fresh same-day (`Today`) screenshot before launch.
- **Unclear / Visibility Rules:** If the consent screenshot has expired (`EXPIRED_IMAGE`) or is unreadable, mark `UNCLEAR`. If the ping target is the **host themselves** (self-ping), mark `NOT_APPLICABLE` (or `PASS` — self-pings do not require a consent screenshot).
- **Evidence Required:** `PING_CONSENT` image check with visible consent text, platform (`Discord`), and timestamp check (`Today` / clock time vs prior day).
- **False Positives to Avoid:**
  - Do not fail **self-pings** (host requesting participants ping the host themselves).
  - Do not fail a cropped Discord screenshot showing `"Today at ..."` or today's clock time (e.g. `8:09 PM` with no prior-day label) when clearly sent on launch day.
  - Do not fail if the donor provided an older screenshot first and then provided a fresh `Today` screenshot upon staff request before launch.

### R9 — Drawing Giveaway Rules
- **Rule ID:** `R9`
- **Title:** Drawing Giveaway Rules
- **Severity:** `CRITICAL`
- **Applies When:** Any Drop or Giveaway whose final requirement involves drawing / art.
- **Pass Criteria:** All four conditions hold:
  1. Target channel is `#art` (`#⌞🍹⌝﹒art` / `#⌊🎨⌉art`).
  2. **Per-winner** prize value is **`>= 0.1` Frost Value** (using Elvebredd's 2-decimal rounded Frost value).
  3. Requirement/rules state the winner **must prove the art is theirs** upon claiming.
  4. Requirement/rules explicitly state that **any use of AI or tracing is strictly prohibited**.
- **Fail Criteria:** Staff approves/launches a drawing requirement outside `#art`, with per-winner Elvebredd Frost value `< 0.1`, or without both ownership proof on claim and the AI/tracing prohibition stated.
- **Unclear / Visibility Rules:** If Frost value cannot be computed (e.g., non-Adopt-Me prize without Frost equivalent), mark `UNCLEAR`.
- **Evidence Required:** Final giveaway draft text + `evaluate-math` `min_winner_frost_value` / Elvebredd 2-decimal Frost value.
- **False Positives to Avoid:** Remember drawing eligibility (`>= 0.1` Frost) is **per winner** (unlike Always Hold which is total pool `>= 0.1` Frost).

### R10 — Profile / Status / Acting Requirements
- **Rule ID:** `R10`
- **Title:** Profile / Status / Acting Requirements
- **Severity:** `CRITICAL`
- **Applies When:** Any requirement involving changing Profile, Name, Profile Picture (PFP), Banner, or Status (with or without "acting").
- **Pass Criteria:**
  1. Host / requirement creator is confirmed **STAFF** (since these are STAFF-only requirements; if role is absent from transcript, see Visibility Rules).
  2. Duration of the profile/status change is between **6 hours and 48 hours** — OR between **6 hours and 12 hours** if it includes **"acting"**.
- **Fail Criteria:** Approved for a non-staff host (when confirmed non-staff), duration is `< 6 hours`, `> 48 hours`, or `> 12 hours` when "acting" is included.
- **Unclear / Visibility Rules:** If duration passes and the only missing information is whether the host has a Staff role (not printed in Ticket Tool transcript), mark `NOT_VISIBLE_IN_TRANSCRIPT`.
- **Evidence Required:** Final requirement duration + host role check if visible.
- **False Positives to Avoid:** Do not confuse general giveaway duration with the profile/status requirement duration.

### R11 — Appreciation / Compliment Requirements
- **Rule ID:** `R11`
- **Title:** Appreciation / Compliment Requirements
- **Severity:** `CRITICAL`
- **Applies When:** Any requirement involving appreciating or complimenting someone.
- **Pass Criteria:**
  1. Used only in **`#giveaways`** (never in Drops).
  2. Performed in **`#appreciations`** (which requires Level 15+ access) — **never** in `#chat`/`#general`.
  3. Explicitly includes a **Level 15+** requirement.
  4. Does **not** require the appreciation/compliment to be `"genuine"`.
- **Fail Criteria:** Approved in a Drop, directed to `#chat`/`#general` or any channel other than `#appreciations`, missing the Level 15+ requirement, or requires it to be `"genuine"`.
- **Unclear / Visibility Rules:** If phrasing sits awkwardly between an allowed `#appreciations` prompt and a banned general compliment (`R7`), mark `UNCLEAR`.
- **Evidence Required:** Quote of final giveaway draft requirements and Level/Msg Reqs line.
- **False Positives to Avoid:** Do not reject `"appreciate <person> in #appreciations"` with a Level 15+ requirement — that is explicitly valid (and `"happy birthday"` wishes in `#chat`/`#general` are allowed under `R7`).

### R12 — Channel & Exact-Quote Formatting
- **Rule ID:** `R12`
- **Title:** Channel & Exact-Quote Formatting
- **Severity:** `MINOR`
- **Applies When:** Any accepted Drop or Giveaway that includes user requirements (if requirements are `None`, mark `NOT_APPLICABLE`).
- **Pass Criteria:**
  1. The final giveaway message explicitly states **which channel** each requirement is to be done in (e.g., `"Say (X) in #chat"` / `"draw (Y) in #art"`).
  2. Any exact-match phrase/wording participants must say is clearly enclosed in **matching quotations** (e.g., `say, “MEOWLISA” exactly as shown`).
- **Fail Criteria:** Final launched giveaway requirement omits the target channel or omits/mismatches quotations around an exact-match phrase requirement (e.g., `type "i love cats in #general`). Always treat as a **`MINOR`** mistake (`MINOR_FAIL` verdict, never `CRITICAL` `FAIL`).
- **Unclear / Visibility Rules:** If the launched giveaway message itself is not pasted in the ticket (only linked), check the agreed draft; if neither draft nor text is in-ticket, mark `UNCLEAR`.
- **Evidence Required:** Verbatim quote of the requirements line in staff's final giveaway message.
- **False Positives to Avoid:** Do not fail `R12` when there are no requirements (`None`), or when the donor's unquoted message was properly formatted with quotes and channel name by staff in the final draft.

### R13 — Disproportionate / Ridiculous Requirements
- **Rule ID:** `R13`
- **Title:** Disproportionate / Ridiculous Requirements
- **Severity:** `MINOR`
- **Applies When:** Every accepted Drop or Giveaway with requirements (if `None`, mark `NOT_APPLICABLE`).
- **Pass Criteria:** Requirements are proportionate to the prize value (or staff consulted a senior if borderline).
- **Fail Criteria:** Staff approves an obviously disproportionate requirement for a tiny prize without senior consultation (e.g., Level 100 requirement for a 1 Shark Drop, or 1,000 messages right after message reset).
- **Unclear / Visibility Rules:** If a requirement feels borderline heavy without being clearly extreme, mark `UNCLEAR`.
- **Evidence Required:** Final requirement + prize value + any senior-consultation note.
- **False Positives to Avoid:** Normal server activity requirements (e.g., Level 15+ for `#appreciations` on a high-value giveaway) are valid.

### R14 — Max Bypassers
- **Rule ID:** `R14`
- **Title:** Max Bypassers
- **Severity:** `CRITICAL`
- **Applies When:** Every accepted Drop or Giveaway that lists bypassers (members/roles exempt from requirements).
- **Pass Criteria:** Number of bypassers is **`<= 4`** for Drops (Regular Drops, VIP Drops, and Staff Drops) and **`<= 5`** for Giveaways (Regular / VIP / Staff `>= 5.0` Shark).
- **Fail Criteria:** Final launched giveaway/drop lists `> 4` bypassers for a Drop (including VIP/Staff Drops) or `> 5` bypassers for a Giveaway.
- **Unclear / Visibility Rules:** If bypassers is ambiguous (e.g., a role mention where individual count isn't specified, though `?gform2` lists `Members/Roles`), count each listed member/role entry; mark `UNCLEAR` only if illegible.
- **Evidence Required:** Exact bypassers list from final form/draft + `evaluate-math` count check.
- **False Positives to Avoid:** Do not fail if the donor listed too many bypassers initially and reduced them before staff launched.

### R15 — Giveaway Launch Notice & Correct Channel Link
- **Rule ID:** `R15`
- **Title:** Giveaway Launch Notice & Correct Channel Link
- **Severity:** `CRITICAL`
- **Applies When:** Every accepted/launched Drop or Giveaway ticket.
- **Pass Criteria:** When the giveaway/drop is started, staff informs the host inside the ticket AND posts the live Discord message link (`https://discord.com/channels/1128017896648491068/<channel_id>/<message_id>`), AND `<channel_id>` strictly matches the requested/computed category:
  - **Regular Drop (`0.4–4.99` Shark):** `1171493032902787183` (`#drops`)
  - **Regular Giveaway (`>= 5.0` Shark):** `1131276440839659580` (`#giveaways`)
  - **VIP Drop (`3.5–4.99` Shark) or VIP Giveaway (`>= 5.0` Shark):** `1270526322434769087` (`#vip-giveaways`)
  - **Staff Drop (`0.4–4.99` Shark) or Staff Giveaway (`>= 5.0` Shark):** `1169399065637818378` (`#staff-giveaways`)
- **Fail Criteria:** Staff closes/completes an accepted giveaway ticket without notifying the host and posting the live Discord link, OR the posted link points to the wrong channel — including **launching a requested VIP giveaway/drop in regular `#giveaways` (`1131276440839659580`) or `#drops` (`1171493032902787183`) instead of `#vip-giveaways` (`1270526322434769087`)**, launching a requested Staff giveaway/drop outside `#staff-giveaways` (`1169399065637818378`), or posting a Drop value in `#giveaways`.
- **Unclear / Visibility Rules:** If the ticket was cancelled/closed before launch, mark `NOT_APPLICABLE`.
- **Evidence Required:** Verbatim quote of staff's launch message + extracted `posted_link` and `posted_channel_id` from `evaluate-math`.
- **False Positives to Avoid:** Do not confuse the post-giveaway `#gw-proofs` link (checked under `R16`) with the initial giveaway launch link — check the launch link posted when the giveaway started.

### R16 — Closeout Proofs Link
- **Rule ID:** `R16`
- **Title:** Closeout Proofs Link
- **Severity:** `CRITICAL`
- **Applies When:** Every launched Drop or Giveaway that concluded with a winner claim/payout.
- **Pass Criteria:** Before closing the ticket, staff posts the live Discord message link to the **expected/requested category's** proofs channel (strict end-to-end channel matching) and informs the host (asking if they need anything else):
  - **Regular Drop / Regular Giveaway:** `#gw-proofs` (`1131385166238072883`) — `https://discord.com/channels/1128017896648491068/1131385166238072883/<message_id>`
  - **VIP Drop / VIP Giveaway:** `#vip-gw-proofs` (`1287769842237313054`) — `https://discord.com/channels/1128017896648491068/1287769842237313054/<message_id>`
  - **Staff Drop / Staff Giveaway:** `#staff-gw-proofs` (`1256697803925749860`) — `https://discord.com/channels/1128017896648491068/1256697803925749860/<message_id>`
- **Fail Criteria:** Staff closes a completed/claimed giveaway or drop ticket without posting a proofs message link in chat, OR the proof link points to any channel other than the expected/requested category's proofs channel.
- **Unclear / Visibility Rules:** If the giveaway was cancelled, expired unclaimed with no payout, or closed before launch, mark `NOT_APPLICABLE`.
- **Evidence Required:** Verbatim quote of staff's closeout message with the Discord proofs link.
- **False Positives to Avoid:** The host does **not** need to reply to the closeout proofs message for `R16` to pass.

### R17 — Closeout Wait Window
- **Rule ID:** `R17`
- **Title:** Closeout Wait Window
- **Severity:** `MINOR`
- **Applies When:** Every completed Drop or Giveaway where staff posted the category's closeout proofs link (`R16`).
- **Pass Criteria:**
  - The host replies after the closeout proofs link (e.g., confirming nothing else is needed) before staff closes the ticket, **OR**
  - If the host does not reply, staff waits **`>= 10` hours** (target `12` hours) after posting the closeout proofs link before closing the ticket.
- **Fail Criteria:** Staff closes the ticket **shortly after (`< 10` hours)** posting the closeout proofs link with **no reply from the host**. (Always `MINOR` → `MINOR_FAIL` verdict.)
- **Unclear / Visibility Rules:** If the expected closeout proofs link was never posted (`R16 FAIL`) or the ticket was cancelled without payout (`NOT_APPLICABLE`), mark `NOT_APPLICABLE`. If timestamps are illegible, mark `UNCLEAR`.
- **Evidence Required:** Timestamp of the closeout proofs message, host reply quote (if any), and `closed_at` timestamp.
- **False Positives to Avoid:** Do not fail if the host replied confirming they need nothing else (immediate close is fine), or if staff closed after `>= 10` hours without a reply.

### R18 — Staff Response Timeliness
- **Rule ID:** `R18`
- **Title:** Staff Response Timeliness
- **Severity:** `MINOR`
- **Applies When:** Every ticket after a staff member has claimed/replied for the first time, up through giveaway launch (mid-ticket follow-ups/drafting after host replies, and launching after host approves the draft). Excludes initial ticket pickup wait (before any staff replies) and post-launch giveaway duration / winner claim & payout wait.
- **Pass Criteria:** Every unexcused mid-ticket staff response gap is strictly **`< 24` hours**.
  - **Placeholder Acknowledgment Rule:** Quick placeholder acknowledgments (e.g., `"Sure, I'll come up with something"`, `"I'll start it when I'm home"`) do **not** reset the 24-hour clock. Keep measuring from the host's triggering message until staff delivers the actual next substantive step (draft, substantive follow-up question, or launch link).
  - **Valid Excuses:**
    1. Host explicitly requested a delayed/scheduled start (e.g., `"start it tomorrow"`, `"wait until Friday"`).
    2. Ball was in the host's court (waiting on the host to reply, provide missing info/proof, or join in-game to hand over a held prize).
    3. Staff gave **advance notice** of an absence/delay *before* going silent (e.g., `"I'll be away until tomorrow"`).
- **Fail Criteria:** Any unexcused mid-ticket staff response gap is **`>= 24` hours** (`MINOR` → `MINOR_FAIL`). Polite host remarks like `"no rush"` / `"whenever you're free"` and post-hoc apologies (`"sorry for the delay"`) do **not** excuse a `>= 24h` gap.
- **Unclear / Visibility Rules:** If the ticket was cancelled or closed without launching, mark `NOT_APPLICABLE` **unless** staff stalled mid-ticket for `>= 24` hours (causing the donor to abandon), in which case mark `FAIL`. If mid-ticket timestamps are missing or illegible, mark `UNCLEAR`.
- **Evidence Required:** Start/end timestamps, message refs (`M#`), calculated elapsed hours from `evaluate-math`, and any advance-notice / scheduled-start quote if excused.
- **False Positives to Avoid:** Do not penalize initial pickup wait before any staff member claims the ticket, post-launch winner claim/payout wait, or waits where the ball was in the host's court.
