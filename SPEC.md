# NIGHT WATCH: BUILD SPEC (read fully before writing code)

You are building **Night Watch**, a real-time bank rule-engine API, for the Byte City AI Hackathon (RUET CSE Fest 2K27), Mission 01. It is scored by an automated grader against hidden test nights. **Exactness beats cleverness.** Every graded field is compared to a reference implementation.

Source documents are in `docs/` (the `.txt` files are text extractions of the PDFs; the PDFs are authoritative). Read **both** `docs/Night_Watch_Problem_Statement.txt` and `docs/Night_Watch_Rule_Language.txt` completely, then `docs/Night_Watch_Night_0.json` (a practice night with exact expected responses). This spec summarises them and records design decisions; **if this spec and the docs ever disagree, the docs win**, except where this spec explicitly flags an ambiguity.

`feature_registry.json` is a machine-readable, hand-verified encoding of every `f.*` feature in the keyword table. Implement ONE generic feature evaluator driven by it. Do not hand-code 49 features.

---

## 0. Non-negotiable rules

1. **Single process, single worker, in-memory state.** Run `uvicorn app.main:app --workers 1`. No Redis, no DB, no microservices.
2. **Never return 422.** The grader always expects the plain ACK for SESSION_START and RULES_UPDATE. If a rule cannot be compiled, log it, treat that one rule as "never matches", and still return the ACK.
3. **Do not use Pydantic/FastAPI request models for `/decide`.** FastAPI's automatic validation answers 422, which is always wrong. Read the raw body (`await request.body()`), `json.loads` it yourself, and write a hand validator that returns the exact `{status, error}` codes below. Override FastAPI's default exception handlers so nothing but our JSON ever leaves the service.
4. **Responses are plain dicts** returned via `JSONResponse`. Enum strings are exact (upper case, underscores).
5. **Never add fraud checks of your own.** Enforce the rule text exactly, even when it looks like a mistake.
6. **Never compute a fact the table does not define.** It is `null`/missing.
7. Python 3.12, `fastapi`, `uvicorn`, `httpx`, `pytest`. Keep dependencies minimal.
8. Every `/decide` request must be answered in **< 8 s**, including rule compilation and any waiting for gaps. Target < 5 s worst case.

---

## 1. Endpoints

- `GET /health` -> `200 {"status":"ok"}`
- `POST /decide` -> one event in, one response out (all event types, including SESSION_START/END)

### Status/body contract
| Situation | Reply |
|---|---|
| Valid event | `200` + response body (section 6) |
| Invalid event | `400`/`409` + `{"error": CODE}` (section 3) |
| Anything else | never |

---

## 2. Per-session architecture

State is keyed by `session_id`. Nights are isolated. Many sessions run concurrently; **within one session, events are processed strictly in `seq` order, one at a time.**

```
POST /decide
  -> parse + validate (sync, fast)             # 400s return immediately, change no state
  -> dedupe / stale / mismatch checks          # 200 cached or 409
  -> put in session buffer, await its Future   # resolved when processed in seq order
  -> response
```

### 2.1 Session object
```
next_seq: int = 1               # next seq to process
buffer: dict[int, Pending]      # arrived, not yet processed. Pending = (event, payload_hash, future)
processed: dict[int, Stored]    # seq -> (payload_hash, status, body)   (includes 422s and every 200)
given_up: set[int]              # seqs abandoned after a gap timeout
history: list[Event]            # valid, non-duplicate, PROCESSED events in seq order (feeds the feature engine)
config, ruleset (compiled), ledger, holds, frozen set, fraud_payees set, beneficiary map, hold_usage[hour]
```

### 2.2 Arrival logic (after validation passes)
1. `seq in processed`: same payload hash -> return the **stored** response (even if rules changed since). Different hash -> `409 PAYLOAD_MISMATCH`.
2. `seq in buffer`: same hash -> await the *same* future (never process twice). Different hash -> `409 PAYLOAD_MISMATCH`.
3. `seq in given_up`, or `seq < next_seq` and not processed -> `409 STALE_SEQ`.
4. Otherwise buffer it, call `drain()`, await its future.

**Payload hash:** canonical JSON (sorted keys) of the event **excluding `received_at`** (it legitimately differs between copies). Unlisted extra fields are ignored for the hash as well.

### 2.3 drain()
```
while next_seq in buffer: process(buffer.pop(next_seq)); next_seq += 1
if buffer is non-empty (lowest buffered seq > next_seq):
    ensure ONE gap timer is armed: after config.gap_timeout_ms (default 1500 if no config yet)
        timer callback: if still blocked on the same next_seq:
            give up every seq from next_seq up to (lowest buffered seq - 1): add to given_up, next_seq = lowest buffered; drain()
```
- A missing event that arrives before the timer fires cancels/ignores the timer.
- A given-up seq is **not** in history and has no response. If it shows up later (>= 4 s afterwards) answer `409 STALE_SEQ`.
- SESSION_START (seq 1) is always sent alone and first; it creates the session.
- Use `asyncio` (a `Future` per pending event, `loop.call_later` for the timer). Process one event at a time per session (an `asyncio.Lock` around `process()` is enough). Process steps are synchronous except rule compilation (awaited).

### 2.4 process(event)
Dispatch by type; always store `(hash, status, body)` in `processed[seq]` and append to `history` (valid, non-duplicate, processed events, **whatever decision they got**, including 422-equivalent ones that we answered with ACK).

---

## 3. Validation (exact error codes)

Validate **on arrival**, before buffering. Errors never store anything and never consume the seq's turn.

Check order: body is valid JSON **object** -> else `400 MALFORMED_JSON`. Then:

| Code | When |
|---|---|
| `400 MISSING_FIELD` | a required field is absent **or present with value null** |
| `400 INVALID_FIELD` | wrong type / impossible value (see below) |
| `400 UNKNOWN_TYPE` | `type` not one of the 15 event types |
| `400 UNKNOWN_SESSION` | non-SESSION_START event whose `session_id` never had a SESSION_START |
| `400 UNKNOWN_ACCOUNT` | money event `account_id` not in `config.accounts`, or INTERNAL transfer `counterparty.account_id` not in `config.accounts` |
| `409 PAYLOAD_MISMATCH` / `409 STALE_SEQ` | section 2.2 |

Each invalid test event has exactly one problem, so check order between codes is not critical. Do keep MALFORMED_JSON first and UNKNOWN_TYPE before per-type field checks.

**INVALID_FIELD** rules: integers must be real JSON integers (not `true`, not `5.0`, not `"5"`); `amount` must be an int > 0; `seq` int >= 1; strings must be strings; booleans must be `true/false`; enums must match exactly; timestamps must match `^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+06:00$` **and** be a real date/time; `counterparty.first_seen` is `null` or `YYYY-MM-DD`. Remember `bool` is a subclass of `int` in Python: reject it explicitly.

**Required fields** (all required unless marked optional):

- Envelope: `session_id` (str), `seq` (int), `type` (str), `ts` (timestamp). `received_at` is **optional** (validate format only if present; being lenient here is deliberate).
- `customer` block: `id`, `segment` (STUDENT|SALARIED|BUSINESS|ELDERLY|EXPAT_FAMILY|GENERAL), `age_band` (18-25|26-35|36-45|46-59|60+), `account_age_days` (int), `last_active_days` (int), `avg_monthly_out` (int, may be 0), `home_geo` (str).
- `SESSION_START`: `config{night_start, night_end (timestamps), hold_capacity_per_hour (int), gap_timeout_ms (int), accounts[{account_id, customer_id, balance(int)}], rules(ruleset)}`
- `SESSION_END`: nothing extra.
- `RULES_UPDATE`: `rules` (ruleset: `version`, `default{decision,reason}`, `rules[{id,priority,enabled,text}]`).
- `LOGIN`: customer, device_id, geo, success(bool)
- `SIM_SWAP`: customer
- `DEVICE_CHANGE`: customer, old_device_id, new_device_id
- `PASSWORD_RESET`: customer, device_id, method
- `BENEFICIARY_ADD`: customer, beneficiary{account_id, bank, name}
- `TRANSFER`: customer, account_id, amount, rail (NPSB|BEFTN|RTGS|INTERNAL), device_id, geo, counterparty{account_id, bank, name, first_seen (**key required, value may be null**)}, memo (**optional**, may be null)
- `MFS_CASHOUT`: customer, account_id, amount, agent_id, geo, memo (optional)
- `CARD_TXN`: customer, account_id, amount, card_id, merchant{id, category, country}, entry_mode (ONLINE|POS)
- `BILL_PAY`: customer, account_id, amount, biller_category
- `SALARY_CREDIT`: customer, account_id, amount, source
- `REMITTANCE_IN`: customer, account_id, amount, source_country
- `ANALYST_VERDICT`: ref_seq (int), verdict (FRAUD|LEGIT)

Unlisted extra fields may appear anywhere: ignore them.

---

## 4. Banking mechanics

**Money-in:** `SALARY_CREDIT`, `REMITTANCE_IN`. **Money-out:** `TRANSFER`, `MFS_CASHOUT`, `CARD_TXN`, `BILL_PAY`. "Money events" = both.

Ledger per account: `available` (starts at `config.accounts[].balance`). Available = opening + credits - approved debits - reserved holds.
- APPROVE (money-out): `available -= amount`. HOLD: reserve (`available -= amount`, record an *open hold*). DECLINE: no change.
- Money in is always credited, even to a frozen account.
- Approved INTERNAL transfer: credit `counterparty.account_id` immediately. A held INTERNAL transfer credits the receiver only if an analyst later says LEGIT.

### 4.1 Decision pipeline for a valid, new money event (order matters, first producing step ends it, except 5-7 always follow 4)
1. **Money in:** credit; `APPROVE`, reason `["NONE"]`, matched `[]`, actions `[]`, `balance_after`. No rules, no facts (`{}`).
2. **Frozen:** `account_id` frozen -> `DECLINE`, `["ACCOUNT_FROZEN"]`, matched `[]`, actions `[]`, `facts {}`.
3. **Funds:** `available < amount` -> `DECLINE`, `["INSUFFICIENT_FUNDS"]`, matched `[]`, actions `[]`, `facts {}`.
4. **Rule engine** (section 5) -> decision, reason_codes, matched_rules, facts.
5. **Hold capacity:** if decision is HOLD and this hour's used capacity >= `hold_capacity_per_hour` -> decision becomes `APPROVE`, `reason_codes = ["HOLD_CAPACITY_EXCEEDED"]`; `matched_rules` unchanged. Hour = Dhaka-clock hour of the event's `ts`; bucket per (session, calendar date + hour). **Only final HOLDs consume capacity** (a HOLD converted at step 5 does not). Capacity never returns, even after a verdict.
6. **Freeze:** final decision DECLINE **and** any matched DECLINE rule has `freeze: true` -> `actions=[{"type":"FREEZE","account_id":<account_id>}]`, mark account frozen. Else `actions=[]`.
7. **Apply + store:** apply money effect, set `balance_after` = available balance after this event, store response under its seq.

`balance_after` appears on **every money event response** (including declines: it is the unchanged available balance). Non-money events: omit it.

### 4.2 Analyst verdicts (`ANALYST_VERDICT`, always answered with the plain ACK)
Look up `ref_seq` in your stored results/holds:
- Stored decision for that event was HOLD **and the hold is still open**:
  - `FRAUD`: release: `available += amount`; close the hold.
  - `LEGIT`: capture: reservation becomes a final debit (no balance change); close the hold; if it was an INTERNAL transfer, credit the receiving account.
- Any other case (not a HOLD, already resolved, never processed, given up, in the future, not a money event): **no money effect.**
- **Additionally:** a `FRAUD` verdict on a **TRANSFER** you processed marks its `counterparty.account_id` as a confirmed fraudster (session-wide, regardless of what you decided about that transfer). From then on `counterparty.confirmed_fraud` is `true` for every transfer to that payee. Repeats change nothing more. If `ref_seq` was never processed/given up/future, nothing is learned.

### 4.3 Freeze
Lasts for the rest of the night; later money-out events from that account hit step 2. Incoming money is unaffected.

---

## 5. Rule engine

### 5.1 Compiled form
```
rule = {id, priority, enabled, when: condition, then: {decision, reason, freeze}, stop}
condition = {"fact","op","value"} | {"all":[...]} | {"any":[...]} | {"not": cond}
```
Rulesets: `{version, default:{decision,reason}, rules:[{id, priority, enabled, text}]}`. The ruleset in force for an event is the one from SESSION_START or the latest RULES_UPDATE processed before it (RULES_UPDATE replaces everything). Skip `enabled:false` rules entirely (do not even compile them).

Evaluation order: sort by `(priority asc, id asc by code point)`. For each: if condition true -> append `id` to `matched_rules`; if `stop` -> end. A non-matching stop rule has no effect.

### 5.2 Operators (strict)
- `eq`/`neq`: same JSON type required; **bool is not a number** (`true` != `1`); strings exact, case-sensitive.
- `gt gte lt lte`: fact must be a number (int, not bool) and value an integer.
- `in`/`not_in`: element-wise type-strict equality; empty array: `in` false, `not_in` true.
- `contains_any`: fact must be a string; NFC-normalize **both sides** and `.lower()` them; true if the fact contains any element as a substring; an empty-string element matches any present string; an empty list is false.
- `is_missing`: true iff the fact is missing/null. `value` ignored.
- **For every operator except `is_missing`, the leaf is false if the fact is missing/null or of a type the operator/value does not accept**, including `neq` and `not_in`. A surrounding `not` then turns that false into true. This is intended.
- `all []` = true, `any []` = false. Everything is exactly true/false; nothing raises.
- Numbers may exceed 32 bits (Python ints are fine).

### 5.3 Facts
A leaf's `fact` is one of:
1. **`event.<path>`**: any field of the current event by dotted path (`event.amount`, `event.customer.segment`, `event.counterparty.first_seen`, `event.type` ...). Absent or null -> missing. `""` is present. No array indexing.
2. **Built-ins** (money-out events only unless noted; otherwise missing):
   - `account.balance`: available balance of `account_id` **just before** this event.
   - `txn.hour`: Dhaka-clock hour 0-23 of `ts`.
   - `txn.geo_is_home` (bool): `event.geo == customer.home_geo`; exists only on money-out events that carry `geo` (TRANSFER, MFS_CASHOUT); missing on CARD_TXN/BILL_PAY.
   - `txn.amount_pct_of_monthly_avg`: `amount * 100 // max(1, customer.avg_monthly_out)`.
   - `counterparty.is_new` (bool): TRANSFER only; `first_seen is null`.
   - `counterparty.first_seen_days`: TRANSFER only; calendar days (Dhaka dates) between the event's `ts` date and `first_seen`; missing if `first_seen` null.
   - `counterparty.confirmed_fraud` (bool): TRANSFER only; payee in session `fraud_payees` (section 4.2).
   - `counterparty.mins_since_beneficiary_add`: TRANSFER only; whole minutes (floor) from the **latest** BENEFICIARY_ADD **by this customer** with `beneficiary.account_id == counterparty.account_id` to this event's `ts`; missing if never.
3. **Features `f.*`**: from `feature_registry.json` (section 5.4). Anything not in the table is missing.

Anything not defined (a risk score, a window not in the table, a feature with a bad N) -> **missing**. A rule that uses it just never matches (unless wrapped in `not` / `is_missing`).

### 5.4 Feature engine (generic, driven by `feature_registry.json`)
**History** = every valid, non-duplicate event already processed in this night, in seq order, whatever decision it got. Lost/invalid/duplicate/given-up events are **not** in history. History includes events from **before** the RULES_UPDATE whose rule first reads the feature (features always see the whole night so far).

For event `E` (time `t = E.ts`) and a registry entry `F`:
- **Key:** `F.key` is an event path (`account_id`, `customer.id`, `card_id`, `device_id`, `counterparty.account_id`). Let `k = E[F.key]`. **If `k` is absent/null -> feature value is missing (null).** A past event with no value at the key never counts.
- **Candidates:** past events with `type in F.types`, `P[F.key] == k`, passing `F.filter` (if any), and `ts` in `[t - window_min*60s, t]` (**both ends inclusive**; no window if `window_min` is null). Compare keys with type-strict equality.
- `include_current: true` -> `E` itself also counts if it also qualifies (its type is in `F.types`, it passes the filter, and it has the needed `field`). Otherwise it never counts.
- **Kinds:**
  - `count`: number of candidates, `empty` (0) if none.
  - `sum`: sum of `field` over candidates, **skipping events that lack the field**; 0 if none.
  - `max`: max of `field` (skip events lacking it); **missing if none**.
  - `distinct`: number of distinct values of `field` among candidates (type-sensitive: `1` and `true` and `"1"` differ; use `(type(v).__name__, v)` as the set element); skip candidates lacking the field; 0 if none.
  - `last_value`: value of `field` on the **latest** past event among types with the same key (no window). **Missing if there is no such event OR if that latest event lacks the field** (do not fall back to an older event).
  - `mins_since`: `floor((t - latest_matching_past.ts) / 60s)`; missing if none (honour `F.filter`, e.g. only failed logins).
- Compute features **only for events that reach the rule engine** (pipeline step 4), and only for the names the live ruleset's enabled rules read (needed for `facts` anyway).
- Filter ops used in the registry: `eq` (success true/false), `gte`/`lte` (amount), `is_missing` (first_seen null/absent).
- Timestamps are `+06:00`; parse once to aware `datetime`s; compare as epoch seconds.
- Nights are small: **scan the history list** each time. No incremental indexes (bugs > speed).

### 5.5 Combining matched rules into the response (**ASSUMPTION, isolate in one function `combine()`**)
The docs do not say how multiple matched rules combine. Implement exactly this, in ONE function with unit tests, so it is a one-line change later:
- no rule matched -> `decision = default.decision`, `reason_codes = [default.reason]` (`["NONE"]` when NONE), `matched_rules = []`.
- otherwise `decision` = the **most severe** matched decision (`DECLINE > HOLD > APPROVE`); `reason_codes` = the matched rules' reasons in evaluation order, de-duplicated, with `NONE` dropped unless nothing else remains (then `["NONE"]`).
- `freeze` (pipeline step 6) = any matched rule with `decision == DECLINE` and `freeze == true`, when the final decision is DECLINE.
**Ask the organisers to confirm this** (email csefest@cse.ruet.ac.bd / Facebook page) and read the Participant Guidelines document, which is referenced but not in the zip. Night 0 only has single-match cases and cannot disambiguate.

### 5.6 Response `facts`
Every response that reached the rule engine carries `facts`: the value (or `null`) of **every built-in fact and every `f.*` feature read by any enabled rule of the live ruleset**, computed for this event, including rules that were not evaluated because of an earlier `stop`. **Do not** include `event.*` facts, facts of disabled rules, or features no rule reads. Names outside the table: `null` or omit. Pipeline steps 1-3 may send `{}`.

---

## 6. Response shapes

- Non-money events (all types incl. SESSION_START/END, ANALYST_VERDICT, RULES_UPDATE): `{"decision":"ACK","reason_codes":["NONE"],"matched_rules":[],"actions":[]}`
- Money-in: `{"decision":"APPROVE","reason_codes":["NONE"],"matched_rules":[],"actions":[],"balance_after":N,"facts":{},"explanation":"..."}`
- Money-out: `{"decision","reason_codes","matched_rules","actions","balance_after","facts","explanation"}`; `explanation` is a short human string (not scored).

Night 0, seq 6 is the model example (see `docs/Night_Watch_Night_0.json`): `HOLD`, `["ACCOUNT_TAKEOVER"]`, matched `["R-ATO-03"]`, `balance_after 65000` (80000 - 15000 reserved), facts `{f.mins_since_sim_swap:15, counterparty.is_new:true, f.out_count_10m:0, f.failed_logins_45m:2}`.

---

## 7. The rule compiler (English -> compiled rule)  *(biggest score risk: 32 marks depend on it)*

Input: a rule `text`. Output: `{when, then:{decision,reason,freeze}, stop}`. Read **Rule Language 1.7 ("How the desk speaks")** carefully: it is the contract that makes every text mean exactly one rule. Key conventions: numbers are digits; open-text values in double quotes; `neq` = "is not equal to"/"is something other than"; lists = "is one of"/"is none of"; `contains_any` = "contains any of these, ignoring case"; boundaries: gte "X or more"/"at least X", lte "X or less"/"no more than X", gt "more than X", lt "less than X"; `not` = "it is not the case that ...", said once over the whole group; groups: "both ... and ...", "either ... or ...", "all of these: ...", "any one of these: ...", "three things: ..."; outcome words: approve it / hold it (for the analysts) / decline it; reason: "as an account takeover | mule activity | a social engineering scam | card testing | a dormant reactivation | with no fraud reason"; freeze: "and freeze the account" (absent = false); stop: "and don't check any further rules" (true) / "and keep checking the rest" (false); "stop", "block", "reject", "flag", "allow", "unless", "over", "under", "within", "between" are never used.

### 7.1 Two compilers, one validator, one cache
1. **Deterministic parser** (`app/compiler/parser.py`): lexicon-driven recursive descent built from the keyword table's *meaning* text and the conventions above. **Fail-closed:** return `None` unless every word of the text was understood. Never guess.
2. **LLM compiler** (`app/compiler/llm.py`): provider-agnostic REST via `httpx`, configured by env `LLM_PROVIDER` (`gemini|anthropic|openai`), `LLM_API_KEY`, `LLM_MODEL`. Temperature 0, JSON-only output, strict schema. System prompt contains: the full keyword table (build `keyword_table.py` from Rule Language section 2 + `feature_registry.json`), the section 7 conventions above, the output JSON schema, the three worked examples from Rule Language 1.7 (text -> compiled), and the rule: *a concept the table does not define must be compiled as a leaf on a fact named `unknown.<slug>` (it evaluates as missing)*. Hard timeout 4 s, 1 retry on 429/5xx.
3. **Validator** (`app/compiler/validate.py`): accepts a compiled rule only if: fact names are in the table (or `unknown.*`), operators valid, `value` types sane for the operator (`in`/`not_in`/`contains_any` need arrays; numeric ops need ints), `decision` in APPROVE/HOLD/DECLINE, `reason` in the six reasons or NONE, `freeze` only true when decision is DECLINE, nesting <= 5.
4. **Cache** by `sha256(text)` (in memory, optionally persisted to a JSON file on disk so restarts keep it).

### 7.2 compile_rule(text) algorithm
```
cached? -> return
det = parser(text)                     # instant, may be None
llm = await llm_compile(text)          # skipped if no API key; may be None; validated
if det and llm: equal? -> accept ; else -> ask the LLM once more as a VERIFIER: show text + both candidates (A/B),
                  choose the one that matches the text exactly or return a corrected rule; validate; fallback = det
elif det: accept det        elif llm: accept llm        else: None  (rule treated as never-matching; log loudly)
```
Compile all rules of a ruleset **concurrently** (`asyncio.gather`) with a global semaphore (~8) and an overall deadline of ~5 s per ruleset; whatever is unfinished at the deadline falls back to the deterministic result or "never-matching". **Never** return 422.

### 7.3 Compiler tests (do these, they are worth the time)
- Gold: the two Night 0 rulesets (R-1, R-2) must compile to exactly the JSON shown in Rule Language 1.7.
- Write a **renderer** (`tests/render.py`) that turns random valid ASTs into English using the section 7 conventions with several paraphrase templates per construct (outcome first/last, "three things come together", nested either/or, "it is not the case that ...", boundary synonyms). Round-trip: parse(render(ast)) == ast. Use failures to extend the parser's lexicon; anything the parser still rejects is the LLM's job.
- A mini-corpus of 15-20 hand-written paraphrases covering every operator, `not` over groups, `in`/`not_in` lists, `contains_any` with Bangla/Banglish strings, types ("the number 1", "the string \"7000\""), missing-value wording ("is missing or null"), every reason, freeze true/false, stop true/false.

---

## 8. Project layout
```
app/
  main.py          # FastAPI app, /health, /decide, exception handler overrides
  validate.py      # hand validator (section 3)
  session.py       # Session, arrival logic, drain(), gap timer (section 2)
  engine.py        # process(): dispatch, pipeline, ledger, holds, freeze, verdicts (section 4)
  rules.py         # ruleset objects, evaluation, operators, combine() (section 5)
  facts.py         # built-ins + generic feature evaluator driven by feature_registry.json
  compiler/{parser.py, llm.py, validate.py, keyword_table.py, cache.py}
tests/             # pytest: unit + replay + scenario tests
tools/replay.py    # Night 0 replay client
feature_registry.json
docs/ ...
Dockerfile, requirements.txt, README.md, .env.example
```

---

## 9. Phases (commit after each; run the tests after each)

**Phase 0 (first ~15 min):** repo, `/health`, `/decide` skeleton that validates and returns the plain ACK for every valid event. **Deploy this immediately** (section 10) so a valid submission exists. Write `tools/replay.py`:
- Loads `docs/Night_Watch_Night_0.json`. `deliveries[]` each have `wave` (`"seq"` = send alone and wait, `"ooo"` = part of an out-of-order wave), `event`, expected `status` and `body`. For consecutive `ooo` deliveries, send them **concurrently** in the order given by the matching entry in `waves[].order` (staggered <= 100 ms) and collect all responses.
- Compare `status`, and for 200s: `decision, reason_codes, matched_rules, actions, balance_after`, and every key inside `facts` (ignore `explanation`). Print a diff per mismatch. Exit non-zero on any mismatch.

**Phase 1:** hand validator + all error codes + tests for each code.
**Phase 2:** session processor: ordering, gap timer, duplicates, mismatch, stale. Tests: ooo pair; a dropped seq (later events wait ~gap_timeout then proceed; the late copy gets 409 STALE_SEQ); duplicate returns the identical first response even after a RULES_UPDATE; a duplicate arriving while the original is still waiting.
**Phase 3:** ledger + pipeline + holds + freeze + verdicts + capacity. Tests: funds, frozen, capacity per Dhaka hour, verdict FRAUD/LEGIT on HOLD (also INTERNAL), `confirmed_fraud`, 30 simultaneous withdrawals on one account never overspend.
**Phase 4:** operators + facts + generic feature engine (+ unit tests per registry entry using hand-built histories, especially include_current vs not, window edges at exactly `t-W` and `t`, missing key, `last_value` with absent field, distinct type-sensitivity).
**Phase 5:** compiler (parser + LLM + validator + cache). In parallel with phase 4 if the agent can.
**Phase 6:** Night 0 replay green (including `facts`). Stress test: 20 sessions x 30 concurrent events on a shared account; latency < 8 s.
**Phase 7:** README (setup, stack, **AI tools used: Antigravity and the models used, plus the runtime LLM provider**), `.env.example`, final deploy, verify `/health` over public HTTPS, pin the commit hash.

---

## 10. Deployment (single always-on instance)
- `uvicorn app.main:app --host 0.0.0.0 --port $PORT --workers 1`. Never scale out (state is in memory).
- Choose a host that does **not** sleep/restart mid-evaluation (the service must stay up unchanged until **12 Dec 10:00 PM BST**; a restart mid-night loses that night's state). Prefer a small always-on VPS/VM or a PaaS with min instances = 1. If a free tier that sleeps is the only option, add an external pinger hitting `/health` every ~5 minutes.
- Secrets via env (`LLM_PROVIDER`, `LLM_API_KEY`, `LLM_MODEL`), never in the repo. The service must still work (parser only) with no key.
- Public HTTPS base URL; `GET /health` returns 200.
- **No code or deployment changes after 10:00 PM on 10 Dec.**

## 11. Final submission checklist
Base URL (public HTTPS) · GitHub repo (public or shared with organisers) + commit hash · README with setup/stack/AI tools · short explanation video (tie-break only) · keep the service online until 12 Dec 10 PM.
