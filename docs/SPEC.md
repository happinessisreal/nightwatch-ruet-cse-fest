# Night Watch — Recovered Specification

Extracted verbatim from `problem_set/Night_Watch_Problem_Statement.pdf` and
`problem_set/Night_Watch_Rule_Language.pdf` via `tools/extract_pdf.py` (PyMuPDF).
The full extracted text is preserved in `docs/SPEC_problem_statement.txt` and
`docs/SPEC_rule_language.txt`. This file is the condensed, implementation-facing
restatement of those two documents.

## 1. Deliverable

- One deployed **HTTPS service** with exactly two endpoints.
- `GET /health` → `{"status":"ok"}`, HTTP 200. Grader waits up to 90 s before the first night.
- `POST /decide` → one event in, one response out. Synchronous, ≤ 8 s per request.
- Submission = base URL + GitHub repo + video. Grading is automated against hidden nights.

### HTTP behaviour (Problem Statement §5.1)

| Reply | Grader treatment |
|---|---|
| 200 + valid body | compared field by field |
| 400/409 + error body | correct only if that error was expected, same code |
| 422 `COMPILATION_FAILED` | allowed only on `SESSION_START` / `RULES_UPDATE`; night continues |
| any other status / non-JSON body | every check on that event fails |
| no response within 8 s | timeout; every check fails; event has no money effect |

### Load

- Several nights concurrently; bursts of up to ~30 requests.
- Health readiness up to 90 s; per-request timeout 8 s.
- `gap_timeout_ms` = 1500 ms in every night. Stagger inside an out-of-order wave ≤ 100 ms.
- A late copy of a dropped event arrives ≥ 4 s after its slot was given up.

## 2. Request schema (Problem Statement §7)

Envelope on every event: `session_id`, `seq`, `type`, `ts`, `received_at`.

- `ts` — when the event happened. **Strictly increasing with seq**: a higher seq always happened later.
- `received_at` — when the server received it. Never earlier than `ts`, but has no order.
  **No rule and no pipeline step uses it.**
- Timestamps always `YYYY-MM-DDTHH:MM:SS+06:00` (whole seconds, Bangladesh time).
- Fields not listed in the document may appear on any event. **Ignore them.**
- Fields may be absent or null → `MISSING_FIELD` error (§8.4).

### Event types and their extra fields (§7.3)

| type | Fields besides the envelope |
|---|---|
| `ANALYST_VERDICT` | `ref_seq`, `verdict` |
| `BENEFICIARY_ADD` | `customer`, `beneficiary` |
| `BILL_PAY` | `customer`, `account_id`, `amount`, `biller_category` |
| `CARD_TXN` | `customer`, `account_id`, `amount`, `card_id`, `merchant`, `entry_mode` |
| `DEVICE_CHANGE` | `customer`, `old_device_id`, `new_device_id` |
| `LOGIN` | `customer`, `device_id`, `geo`, `success` |
| `MFS_CASHOUT` | `customer`, `account_id`, `amount`, `agent_id`, `geo`, `memo` (optional) |
| `PASSWORD_RESET` | `customer`, `device_id`, `method` |
| `REMITTANCE_IN` | `customer`, `account_id`, `amount`, `source_country` |
| `RULES_UPDATE` | `rules` (complete new ruleset, in English) |
| `SALARY_CREDIT` | `customer`, `account_id`, `amount`, `source` |
| `SESSION_END` | – |
| `SESSION_START` | `config` |
| `SIM_SWAP` | `customer` |
| `TRANSFER` | `customer`, `account_id`, `amount`, `rail`, `device_id`, `geo`, `counterparty`, `memo` (optional) |

Every listed field is required, except `memo`, which may be absent or null.

### Field enums (§7.4)

- `rail`: `NPSB`, `BEFTN`, `RTGS`, `INTERNAL`. On `INTERNAL`, `counterparty.account_id` is another `A-` account of the night.
- `entry_mode`: `ONLINE`, `POS`.
- `verdict`: `FRAUD`, `LEGIT`.
- `customer.segment`: `STUDENT`, `SALARIED`, `BUSINESS`, `ELDERLY`, `EXPAT_FAMILY`, `GENERAL`.
- `customer.age_band`: `18-25`, `26-35`, `36-45`, `46-59`, `60+`.
- `amount`: positive whole Taka. `account_id` always one of `config.accounts` and always the event customer's account.

### Counterparty / beneficiary / merchant (§7.6)

- `counterparty.account_id` — `A-…` (this bank) or `X-…` (other bank).
- `counterparty.first_seen` — date `YYYY-MM-DD` this customer first paid the payee, or `null`. **The key itself is required.**
- `beneficiary.account_id`, `beneficiary.bank`, `beneficiary.name`.
- `merchant.id`, `merchant.category`, `merchant.country`.

### Session configuration (§7.7)

`night_start`, `night_end`, `hold_capacity_per_hour`, `gap_timeout_ms`,
`accounts` (array of `{account_id, customer_id, balance}`), `rules` (ruleset).

## 3. Response schema (Problem Statement §8)

Every valid event gets HTTP 200 and one JSON object:

```json
{
  "decision": "APPROVE" | "HOLD" | "DECLINE" | "ACK",
  "reason_codes": ["CODE"],
  "matched_rules": ["R-ID"],
  "actions": [{"type": "FREEZE", "account_id": "A-113"}],
  "balance_after": 65000,
  "facts": {"fact.name": value},
  "explanation": "..."
}
```

- `decision` — APPROVE/HOLD/DECLINE for money-out events; APPROVE for money coming in; ACK for everything else.
- `reason_codes` — from the matched rules, or one system code. **Order matters.** `["NONE"]` when nothing to report.
- `matched_rules` — rule ids in evaluation order. `[]` if no rule matched or rules were not evaluated.
- `actions` — `[]`, or one FREEZE action.
- `balance_after` — available balance of `account_id` after this event. Money events only; omit or `null` otherwise.
- `facts` — **every response that reached the rule engine carries the value of every feature and every
  built-in fact that an enabled rule of the live ruleset reads, computed for this event, with `null` for a
  missing value.** Do not echo `event.*` fields, disabled rules' facts, or features no rule reads.
  Names not in the keyword table are not graded: echo as `null` or leave out. Each value graded separately.
- `explanation` — required on every money event; human-readable; **not scored**.

For every non-money event the correct response is exactly:

```json
{"decision":"ACK","reason_codes":["NONE"],"matched_rules":[],"actions":[]}
```

### Reason codes (§8.3)

Fraud families (used by rules): `ACCOUNT_TAKEOVER`, `MULE_ACTIVITY`, `SOCIAL_ENGINEERING_SCAM`,
`CARD_TESTING`, `DORMANT_REACTIVATION`, `NONE`.

System codes (set by the pipeline, never by rules): `ACCOUNT_FROZEN`, `INSUFFICIENT_FUNDS`,
`HOLD_CAPACITY_EXCEEDED`.

### Error responses (§8.4)

Body `{"error":"<CODE>"}`. Status and code are both graded.

| Status | error | When |
|---|---|---|
| 400 | `MALFORMED_JSON` | body not valid JSON, or not a JSON object |
| 400 | `MISSING_FIELD` | a required field is absent, or present with value `null` |
| 400 | `INVALID_FIELD` | wrong type or impossible value: non-integer or non-positive amount, unknown rail, malformed timestamp, and so on |
| 400 | `UNKNOWN_TYPE` | `type` is not one of the event types |
| 400 | `UNKNOWN_SESSION` | the `session_id` has had no `SESSION_START` |
| 400 | `UNKNOWN_ACCOUNT` | a money event's `account_id`, or the `counterparty.account_id` of an INTERNAL transfer, is not in `config.accounts` |
| 409 | `PAYLOAD_MISMATCH` | a seq already held arrives with a different payload |
| 409 | `STALE_SEQ` | an event arrives after the night has already moved past its seq without it |
| 422 | `COMPILATION_FAILED` | could not turn the English of a valid SESSION_START/RULES_UPDATE into rules. **Never the expected answer.** |

> An invalid event (400) changes no state, is not stored, and **does not take its seq's turn**: the grader
> later sends a valid event with that seq, or never does. A 422 **is different**: it does take its seq's turn.

## 4. How a night is run (Problem Statement §6)

- Every night has its own `session_id`; nights are fully isolated.
- Within a night, events are numbered `seq = 1 … N`. `seq = 1` is always `SESSION_START`, `seq = N` is `SESSION_END`.
- The grader sends `SESSION_START` **alone** and waits for the ACK before sending anything else in that night.
- Events may not reach you in the order they happened.
- The same event may reach you more than once (same seq, same payload). **Answer a duplicate with exactly the response
  you gave that seq the first time, even if the rules have changed since.**

## 5. Bank mechanics (Problem Statement §10)

### 10.1 Money in, money out

- Money in: only `SALARY_CREDIT` and `REMITTANCE_IN`.
- Every other event type carrying an amount takes money out → **money-out events**.
- Each `A-` account starts the night with its `config.accounts` balance.
- The **available balance** is what is left after every approved debit, every reserved hold and every credit so far.
- `APPROVE` on a money-out event debits the amount. `HOLD` **reserves** it, lowering the available balance until an
  analyst decides. `DECLINE` changes nothing.
- Money coming in is always credited, **even into a frozen account**.
- An approved `INTERNAL` transfer credits the receiving `A-` account immediately. A held one credits it only if an
  analyst later says `LEGIT`.

### 10.2 The decision pipeline

Every valid, new money event goes through these steps **in this order**. The first step that produces a response ends
the pipeline, **except that steps 5–7 always follow step 4**.

1. **Money coming in.** Credit the amount; respond `APPROVE` with `["NONE"]`. No rules.
2. **Frozen account.** `account_id` is frozen → `DECLINE` with `["ACCOUNT_FROZEN"]`.
3. **Funds.** Available balance lower than amount → `DECLINE` with `["INSUFFICIENT_FUNDS"]`.
4. **Rule engine.** Evaluate the live ruleset.
5. **Hold capacity.** The decision is HOLD and this hour's capacity is used up → the decision becomes `APPROVE` and
   `reason_codes` becomes `["HOLD_CAPACITY_EXCEEDED"]`. `matched_rules` does not change.
6. **Freeze.** The final decision is DECLINE and any matched DECLINE rule has `freeze: true` →
   `actions = [{"type":"FREEZE","account_id":<account_id>}]` and the account is frozen. Otherwise `actions = []`.
7. **Apply and store.** Apply the money effect, set `balance_after`, and store the response under its seq.

Responses from steps 2 and 3 have `matched_rules: []` and `actions: []` and are stored like any other response.
Non-money events skip all of these steps.

### 10.3 HOLD and analyst capacity

- At most `hold_capacity_per_hour` holds per hour **by the Dhaka clock, in which the held events happened**.
- Only **final** HOLDs use capacity; a HOLD turned into APPROVE at step 5 does not.
- Capacity never comes back during that hour, not even when an analyst resolves a hold.

### 10.4 Analyst verdicts

- An `ANALYST_VERDICT` names an earlier event by `ref_seq`.
- If the stored decision for that event was HOLD and the hold is still open:
  - `FRAUD` returns the reserved amount to the sender (released).
  - `LEGIT` turns the reservation into a final debit (captured), and on an INTERNAL transfer credits the receiving account.
- In every other case the verdict has **no money effect**: the event was not a HOLD, was already resolved, was never
  processed, was given up, is still in the future, or is not a money event.
- A `FRAUD` verdict on a TRANSFER also marks its payee (`counterparty.account_id`) as a fraudster. From then on
  `counterparty.confirmed_fraud` is true for every transfer to that payee. A repeated verdict changes nothing more.

### 10.5 FREEZE

- Every later money-out event from a frozen account is declined at step 2. Money coming in is not affected.
- A freeze lasts for the rest of the night and cannot be undone.

## 6. Scoring (Problem Statement §11)

100 marks over nine dimensions:

| Dimension | Marks |
|---|---|
| Facts & features | 18 |
| Rule engine | 14 |
| Concurrency | 12 |
| Out-of-order handling | 12 |
| Consequences (Taka) | 12 |
| Ledger | 10 |
| Idempotency | 9 |
| Validation | 7 |
| Isolation | 6 |

Graded fields per response: HTTP status/error code, `decision`, `reason_codes`, `matched_rules`, `actions`,
`balance_after`, and every value inside `facts`.

### 11.1 Taka saved

`Saved = Taka of fraud you held or declined − 1.5 × Taka of legitimate payments you held or declined`

Night Taka score = `Saved_you / Saved_correct`, clamped to [0, 1]. Consequence marks = average over fraud nights × 12.
**Declining everything scores 0. Applying the official rules exactly scores 1**, even on nights where those rules
miss some fraud or stop an honest customer.

> This is the decisive scoring fact: **over-blocking is punished**. Do not add fraud checks of your own.

### 11.2 Ranking

1. Total score. 2. Total Taka saved. 3. Explanation video.

### Grading behaviour (§12)

- Graded against your own night: after a wrong answer your night goes a different way, and every later answer is
  compared with what a **correct service would answer given your earlier answers**. One mistake is not counted again
  on every later event.
- A duplicate must repeat **your own** first answer.
- Rules are graded by their effect. There is no separate mark for translating the English.

## 7. The rule language (Rule Language §1)

### 1.1 Structure

Received:

```json
{"version": "...", "default": {"decision": "...", "reason": "..."},
 "rules": [{"id": "...", "priority": 0, "enabled": true, "text": "English"}]}
```

Compiled meaning:

```json
{"id": "...", "when": <condition>,
 "then": {"decision": "...", "reason": "...", "freeze": false},
 "stop": true}
```

Condition forms:

```json
{"fact": "<keyword>", "op": "<operator>", "value": <value>}
{"all": [<condition>, ...]}
{"any": [<condition>, ...]}
{"not": <condition>}
```

- Empty `all` is **true**; empty `any` is **false**.
- Every condition is exactly true or false. **There is no third value and nothing ever raises an error.**
- There are no feature declarations: every feature is a keyword of the table.
- Rulesets from the grader are always well-formed (exactly these fields, valid values, ≤ 5 levels of nesting).
  **You never need to validate a ruleset.** A rule may intentionally mention something the keyword table does not define.

### 1.2 Ruleset and rule fields

- `version` — name, for logs only.
- `default` — `{decision, reason}` used when no rule matches.
- `id` — unique in the ruleset; echoed in `matched_rules`; **never mentioned in a text**.
- `priority` — **lower is evaluated first. Ties are broken by id in ascending code-point order.**
- `enabled` — `false` ⇒ the rule is skipped completely.
- `text` — the whole rule in words.

Compiled rule parts: `when` (condition), `then.decision` (APPROVE|HOLD|DECLINE), `then.reason` (fraud family or NONE),
`then.freeze` (only on DECLINE rules; not said ⇒ false), `stop` (always said).

### 1.4 Operators

| Operator | value type | True when |
|---|---|---|
| `eq`, `neq` | same JSON type as the fact | Equal / not equal. Strings compared exactly: case-sensitive, no trimming. |
| `gt`, `gte`, `lt`, `lte` | integer | Numeric comparison. The fact must be a number. |
| `in`, `not_in` | array | The fact equals one / none of the elements. Empty array: `in` false, `not_in` true. |
| `contains_any` | array of strings | After Unicode NFC normalization and lower-casing of both sides, the fact contains at least one element as a substring. Empty array is false. |
| `is_missing` | ignored | The fact is missing or null. |

**Missing facts and type mismings.** For every operator except `is_missing`, the leaf is **false** if the fact is
missing, null, or of a type the operator or value does not accept. This includes `neq` and `not_in`. A surrounding
`not` then turns that false into true, and that is intended. Anything the keyword table does not define counts as
missing. A fact that does not apply to the event (e.g. merchant category on a TRANSFER) is missing.

Types are strict: JSON has strings, numbers and booleans, and **booleans are not numbers**. So
`{"fact":"counterparty.is_new","op":"eq","value":1}` never matches. In `in`/`not_in`, an element of a different type
never equals the fact. `contains_any` on a non-string fact is false, and an empty-string element matches any present
string. Every number in a ruleset and every numeric fact is a whole number and **may exceed 32 bits**.

### 1.5 Facts — three kinds

**(1) Event fields: `event.<path>`** — any field of the current event by dotted path. A path absent in this event, or
whose value is null, is missing. An empty string `""` is present. Array elements cannot be addressed.

**(2) Built-in facts**

| Fact | Type | Value |
|---|---|---|
| `account.balance` | integer | What the customer could still spend from `account_id` just before this event. Money-out events only. |
| `txn.hour` | integer | The hour a clock in Dhaka showed when the event happened, 0–23. Money-out events only. |
| `txn.geo_is_home` | boolean | `geo` is exactly `customer.home_geo`. Money-out events that carry a `geo`; missing on the others. |
| `txn.amount_pct_of_monthly_avg` | integer | `floor(amount × 100 / max(1, avg_monthly_out))`. Money-out events only. |
| `counterparty.is_new` | boolean | `first_seen` is null. TRANSFER only. |
| `counterparty.first_seen_days` | integer | How many days ago, on a calendar in Dhaka, the customer first paid this payee. Missing if `first_seen` is null. TRANSFER only. |
| `counterparty.confirmed_fraud` | boolean | The analysts have confirmed this payee as a fraudster. TRANSFER only. |
| `counterparty.mins_since_beneficiary_add` | integer | Full minutes since this customer last added this payee as a beneficiary. Missing if never. TRANSFER only. |

**(3) Features: `f.<name>`** — computed from the night's history.

### 1.6 How a feature is computed

1. History is every **valid, non-duplicate event already processed in this night, in seq order**, whatever decision it
   got. Events never processed (lost, invalid, duplicates) are not in it.
2. A feature sees everything that already happened tonight, including events from **before** the `RULES_UPDATE` whose
   rule first reads it, and whatever ruleset was live when they arrived. Decisions already made never change.
3. A past event counts only if it has the same value as the current event at the feature's **key** (the same account,
   customer, card, device or payee account). If the current event has no value there, the feature is missing. A past
   event with no value there never counts.
4. **"In the W minutes before this event (both ends of the window included)" means its `ts` lies in [t−W, t]**, where
   `t` is this event's `ts`. Minutes "since" are whole minutes, **rounded down**.
5. A rule that mentions something the table does not define reads a **missing** fact. Never compute it yourself.
6. **Features are only computed for events that reach the rule engine** (step 4 of the pipeline).

### 1.7 How the desk speaks

Wording is free and changes from rule to rule and ruleset to ruleset: the same rule may be said differently after an
update, outcome first or last, in one sentence or two. Only the meaning is fixed. The desk always keeps these
conventions:

| What | How it is said |
|---|---|
| **Names** | Never a code name (no fact, feature, field or event-type keyword, no rule id). Everything named by its meaning, with enough detail that exactly one keyword fits. Outgoing payments are **always** said with their four kinds (transfers, MFS cash-outs, card payments or bill payments). |
| **Numbers** | In digits, exactly as in the rule: `50000`, `60`, `-5`. Never spelled out, rounded, abbreviated (50k, "an hour") or with separators. "Taka" or "minutes" may follow. |
| **Open text values** | Memo words, names, places, merchant and biller categories, reset methods: in **double quotes**, exactly, with case, spacing and Bangla kept: `"Cash"`, `"GROCERY"`. |
| **Published enum values** | Rails, segments, age bands, entry modes, verdicts may be said in plain words that fit exactly one value: "sent by RTGS", "elderly customers", "aged 60 or more" for `"60+"`. |
| **Types** | Booleans are true / false; null is null. When a value's type differs from what the fact holds, the type is named: "the number 1", "the string \"7000\"". |
| **Boundaries** | `gte`: "X or more", "at least X". `lte`: "X or less", "no more than X". `gt`: "more than X". `lt`: "less than X". **Never** "over", "under", "above", "below", "up to", "within", "between", "around", "about", or anything vague. |
| **Not and missing** | `neq`: "is not equal to", "is something other than". `not`: "it is not the case that …", said **once** over the whole group it covers. `is_missing`: "is missing or null". "Unless" is never used. |
| **Lists** | Every element, in order: "is one of", "is none of", also for a list of one element. `neq` is only ever `neq`. `contains_any`: "contains any of these, ignoring case: …". An empty list or group is said as one, with what it gives. |
| **Grouping** | Never a bare "A and B or C". Nested `all`/`any` are said as "both … and …", "either … or …", "all of these: …", "any one of these: …", or a spoken list ("three things: …"). |
| **Nothing extra** | Every part of the condition is said, and nothing else: no purpose, no extra condition. |

**Outcome words** — the outcome is always said completely, once, with these words (the form may vary, never the word):

| Part | Words |
|---|---|
| Decision | "approve it" · "hold it (for the analysts)" · "decline it". Said even when it equals the default. |
| Reason | "as an account takeover", "as mule activity", "as a social engineering scam", "as card testing", "as a dormant reactivation"; NONE: "with no fraud reason". |
| Freeze | true: "and freeze the account". Otherwise nothing is said. |
| Stop | true: "and don't check any further rules". false: "and keep checking the rest". **Always said.** |

The words "stop", "block", "reject", "flag" and "allow" are **never** used for an outcome.

**Street tip:** the reason codes and memos may suggest what a rule is for. That is context; **the text decides**. Where
the two seem to differ, enforce the text exactly, even when it looks like a mistake. Adding fraud checks of your own,
however sensible, makes your answers wrong.

### 1.8 When a ruleset cannot be compiled: 422

- **Success** → answer the plain ACK of Problem Statement §8.
- **Failure** → answer `422 {"error":"COMPILATION_FAILED"}`. The event **still takes its seq's turn**, and a duplicate of
  it gets the same 422. After a failed SESSION_START the night exists with its config and accounts but **no rules**:
  every event that reaches the rule engine gets the ruleset's default. After a failed RULES_UPDATE the **previous
  ruleset stays in force**.
- Compiling counts towards the 8-second limit of that request.

### Worked example (Rule Language §1.7) — the two rules of P-03's R-2

```json
[
  {"id": "R-ATO-02",
   "when": {"all": [
     {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60},
     {"fact": "counterparty.is_new", "op": "eq", "value": true},
     {"any": [{"fact": "event.amount", "op": "gte", "value": 50000},
              {"fact": "f.out_count_10m", "op": "gte", "value": 1}]}]},
   "then": {"decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": true},
   "stop": true},
  {"id": "R-ATO-03",
   "when": {"all": [
     {"fact": "f.failed_logins_45m", "op": "gte", "value": 2},
     {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60}]},
   "then": {"decision": "HOLD", "reason": "ACCOUNT_TAKEOVER"},
   "stop": false}
]
```

## 8. Keyword table (Rule Language §2)

### Event types (plain names)

`LOGIN` (login) · `DEVICE_CHANGE` (device change) · `SIM_SWAP` (SIM swap) · `PASSWORD_RESET` (password reset) ·
`BENEFICIARY_ADD` (beneficiary add) · `TRANSFER` (transfer) · `MFS_CASHOUT` (MFS cash-out) ·
`CARD_TXN` (card payment) · `BILL_PAY` (bill payment) · `SALARY_CREDIT` (salary credit) ·
`REMITTANCE_IN` (incoming remittance) · `ANALYST_VERDICT` (analyst verdict)

### Event fields (`event.<path>`)

`event.type`, `event.amount`, `event.account_id`, `event.customer.id`, `event.customer.segment`,
`event.customer.age_band`, `event.customer.account_age_days`, `event.customer.last_active_days`,
`event.customer.avg_monthly_out`, `event.customer.home_geo`, `event.geo`, `event.device_id`, `event.rail`,
`event.memo`, `event.counterparty.account_id`, `event.counterparty.bank`, `event.counterparty.name`,
`event.counterparty.first_seen`, `event.agent_id`, `event.card_id`, `event.merchant.id`,
`event.merchant.category`, `event.merchant.country`, `event.entry_mode`, `event.biller_category`, `event.source`,
`event.source_country`, `event.success`, `event.old_device_id`, `event.new_device_id`, `event.method`,
`event.beneficiary.account_id`, `event.beneficiary.bank`, `event.beneficiary.name`, `event.ref_seq`,
`event.verdict`.

### Features (`f.<name>`)

All windows are "in the W minutes before this event (both ends of the window included)". "The current event counts"
is stated per feature; where it does not say so, the current event does not count.

| Keyword | Meaning |
|---|---|
| `f.agents_90m` | Number of **different** values of `event.agent_id` among the earlier MFS cash-outs of the same **account** (`account_id`) in the window. **The current event also counts if it qualifies.** 0 if none. |
| `f.bills_20m` | Number of earlier bill payments (`BILL_PAY`) of the same **account** in the window. Current does not count. 0 if none. |
| `f.card_30m` | Number of earlier card payments (`CARD_TXN`) of the same **card** (`card_id`). Current does not count. 0 if none. |
| `f.card_cnt_5m` | As `f.card_30m` with a 5-minute window. |
| `f.card_count_10m` | As `f.card_30m` with a 10-minute window. |
| `f.card_max_120m` | Largest `event.amount` among the earlier card payments of the same card in the window. **The current event also counts if it qualifies.** Missing if none. |
| `f.card_max_30m` | Largest `event.amount` among the earlier card payments of the same card in the window. Current does not count. Missing if none. |
| `f.card_txn_15m` | As `f.card_30m` with a 15-minute window. |
| `f.cash_count_60m` | Number of earlier MFS cash-outs of the same **customer** (`customer.id`). Current does not count. 0 if none. |
| `f.cash_max_45m` | Largest `event.amount` among the earlier MFS cash-outs of the same **account** in the window. Current does not count. Missing if none. |
| `f.cashouts_10m` | Number of earlier MFS cash-outs of the same **account** in the window. Current does not count. 0 if none. |
| `f.cp_senders_30m` | Number of **different** `event.account_id` values among the earlier transfers to the same **payee** (`counterparty.account_id`). **The current event also counts if it qualifies.** 0 if none. |
| `f.cust_amt_60m` | Sum of `event.amount` over the earlier transfers **or logins** of the same **customer**; events without `event.amount` are skipped. Current does not count. 0 if none. |
| `f.dev_big_60m` | Number of earlier transfers **or** MFS cash-outs of the same **device** (`device_id`) whose `event.amount` is at least 10000. Current does not count. 0 if none. |
| `f.dev_fail_30m` | Number of earlier logins of the same **device** whose `event.success` equals false. Current does not count. 0 if none. |
| `f.dev_people_60m` | Number of **different** `event.customer.id` values among the earlier logins **or** transfers of the same **device**. Current does not count. 0 if none. |
| `f.devices_60m` | Number of **different** `event.device_id` values among the earlier logins of the same **customer**. Current does not count. 0 if none. |
| `f.failed_25m` | Number of earlier logins of the same **customer** whose `event.success` equals false. Current does not count. 0 if none. |
| `f.failed_logins_{N}m` | As `f.failed_25m`. **N is 20, 30, 45 or 60.** Current does not count. 0 if none. |
| `f.last_memo` | The `event.memo` of the **latest earlier** transfer of the same **account**. Missing if there is none, or if that event has no `event.memo`. |
| `f.last_out_memo` | The `event.memo` of the **latest earlier** transfer or MFS cash-out of the same **account**. Missing if none. |
| `f.last_reset_method` | The `event.method` of the **latest earlier** password reset of the same **customer**. Missing if none. |
| `f.mins_since_device_change` | Whole minutes, rounded down, from the latest earlier device change of the same customer to this event. Missing if none. |
| `f.mins_since_fail` | Whole minutes, rounded down, from the latest earlier **failed** login of the same customer to this event. Missing if none. |
| `f.mins_since_login` | Whole minutes, rounded down, from the latest earlier **successful** login of the same customer to this event. Missing if none. |
| `f.mins_since_out` | Whole minutes, rounded down, from the latest earlier transfer / MFS cash-out / card payment / bill payment of the same **account** to this event. Missing if none. |
| `f.mins_since_reset` | Whole minutes, rounded down, from the latest earlier password reset of the same customer to this event. Missing if none. |
| `f.mins_since_sim_swap` | Whole minutes, rounded down, from the latest earlier SIM swap of the same customer to this event. Missing if none. |
| `f.new_device` | The `event.new_device_id` of the latest earlier device change of the same customer. Missing if none. |
| `f.out_cnt_60m` | Number of earlier transfers / MFS cash-outs / card payments / bill payments of the same **account** in the window. Current does not count. 0 if none. |
| `f.out_count_{N}m` | As `f.out_cnt_60m`. **N is 10, 15, 20, 25 or 30.** Current does not count. 0 if none. |
| `f.out_new_sum_90m` | Sum of `event.amount` over the earlier transfers of the same **account** whose `event.counterparty.first_seen` is missing or null. Current does not count. 0 if none. |
| `f.out_sum_30m_inc` | Sum of `event.amount` over the earlier transfers / MFS cash-outs / card payments / bill payments of the same account in a 30-minute window. **The current event also counts if it qualifies.** 0 if none. |
| `f.out_sum_{N}m` | As `f.out_sum_30m_inc` but the current event does not count. **N is 15, 30, 60 or 90.** 0 if none. |
| `f.payers_60m` | Number of **different** `event.account_id` values among the earlier transfers to the same **payee**. Current does not count. 0 if none. |
| `f.senders_15m` | As `f.payers_60m` with a 15-minute window. **The current event also counts if it qualifies.** 0 if none. |
| `f.senders_to_cp_60m` | As `f.payers_60m` with a 60-minute window. **The current event also counts if it qualifies.** 0 if none. |
| `f.small_card_10m` | Number of earlier card payments of the same card whose `event.amount` is at most 100. Current does not count. 0 if none. |
| `f.tr_max_60m` | Largest `event.amount` among the earlier transfers of the same **account** in the window. Current does not count. Missing if none. |

### Outcome words

| Keyword | Said as |
|---|---|
| `APPROVE` | "approve" |
| `HOLD` | "hold" |
| `DECLINE` | "decline" |
| `ACCOUNT_TAKEOVER` | "account takeover" |
| `MULE_ACTIVITY` | "mule activity" |
| `SOCIAL_ENGINEERING_SCAM` | "social engineering scam" |
| `CARD_TESTING` | "card testing" |
| `DORMANT_REACTIVATION` | "dormant reactivation" |
| `NONE` | "no fraud reason" |
| freeze | "freeze the account" |
| stop | "don't check any further rules" |
| continue | "keep checking the rest" |

## 9. Night 0 (practice night)

`problem_set/Night_Watch_Night_0.json` is night `P-03`, path `main`, with every delivery in grader order, its wave,
and the exact expected status and body. `waves: [{"kind":"ooo","order":[4,3]}]`.

`saved_reference` = `saved_if_answered` = `-22500.0`; `night_taka` = `null`.

**It is not the test set.** Hidden nights use other accounts, rulesets and thresholds. Copying its answers scores
nothing. It shows the format and the way the desk speaks, not every rule.
