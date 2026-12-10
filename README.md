# Night Watch — concurrent HTTPS fraud-detection service

A fraud-detection desk that answers one event at a time: it compiles the
bank's rules from natural English while the night is live, computes the facts
those rules read, and decides what happens to the money.

The deliverable is a deployed HTTPS service with two endpoints:

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/health` | `{"status":"ok"}` with HTTP 200 |
| `POST` | `/decide` | one event in, one response out |

Everything the service needs is in the Python standard library. There are no
runtime dependencies.

---

## Quick start

```bash
# The service
python -m nightwatch.server

# The replay harness: check the service against the recorded night
python -m nightwatch.cli problem_set/Night_Watch_Night_0.json

# The test suite
python -m unittest discover -t . -s tests
```

On Windows the interpreter on this machine is at
`C:\Users\LENOVO\AppData\Local\Python\bin\python.exe` (3.15.2).

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `NIGHTWATCH_HOST` | `0.0.0.0` | the address to bind |
| `NIGHTWATCH_PORT` | `8080` | the port to bind |
| `NIGHTWATCH_TLS_CERT` | — | a PEM certificate; the server speaks HTTPS itself |
| `NIGHTWATCH_TLS_KEY` | — | the key for that certificate |
| `NIGHTWATCH_LOG` | — | set to `1` to log every request |

## Deploying behind HTTPS

The grader calls a **public HTTPS base URL**. Two ways to get there.

### 1. Behind a TLS-terminating proxy (recommended)

Run the service on plain HTTP and let the platform or a proxy do TLS. This
is how most free hosting works, and it means the service needs no
certificate of its own.

```bash
NIGHTWATCH_HOST=127.0.0.1 NIGHTWATCH_PORT=8080 python -m nightwatch.server
```

Then put it behind one of:

- **Caddy** — `example.com { reverse_proxy 127.0.0.1:8080 }`. Caddy gets and
  renews a certificate on its own.
- **Cloudflare Tunnel** — `cloudflared tunnel --url http://127.0.0.1:8080`.
  No inbound port needed.
- **Fly.io / Railway / Render** — run
  `python -m nightwatch.server` as the start command and set the platform's
  HTTPS router to forward to port `8080`.
- **nginx** — `listen 443 ssl; ... proxy_pass http://127.0.0.1:8080;`.

### 2. The service speaks HTTPS itself

Give it a certificate and a key, and it terminates TLS directly. Set both
variables together; setting only one is refused.

```bash
NIGHTWATCH_TLS_CERT=cert.pem NIGHTWATCH_TLS_KEY=cert.pem \
NIGHTWATCH_HOST=0.0.0.0 NIGHTWATCH_PORT=8443 python -m nightwatch.server
```

To try it out locally, make a self-signed certificate first:

```bash
python -m pip install cryptography      # only this tool needs it
python tools/make_cert.py certs/localhost.pem
```

The `cryptography` package is **not** a dependency of the service. It is only
used by `tools/make_cert.py` and by the HTTPS test.

### A `systemd` unit, for a plain Linux box

```ini
[Unit]
Description=Night Watch
After=network.target

[Service]
ExecStart=/usr/bin/python3 -m nightwatch.server
Environment=NIGHTWATCH_HOST=127.0.0.1
Environment=NIGHTWATCH_PORT=8080
Restart=always

[Install]
WantedBy=multi-user.target
```

### A `Dockerfile`

```dockerfile
FROM python:3.12-slim
WORKDIR /app
COPY nightwatch/ ./nightwatch/
COPY problem_set/ ./problem_set/
EXPOSE 8080
ENV NIGHTWATCH_HOST=0.0.0.0 NIGHTWATCH_PORT=8080
CMD ["python", "-m", "nightwatch.server"]
```

---

## How it works

```
POST /decide
   │
   ├─ validate ──────────────► 400 MALFORMED_JSON / MISSING_FIELD /
   │                              INVALID_FIELD / UNKNOWN_TYPE /
   │                              UNKNOWN_SESSION / UNKNOWN_ACCOUNT
   │
   ├─ session lookup ────────► 400 UNKNOWN_SESSION
   │
   ├─ duplicate? ────────────► 409 PAYLOAD_MISMATCH, or the stored answer again
   │
   ├─ stale seq? ────────────► 409 STALE_SEQ
   │
   └─ the decision pipeline (Problem Statement §10.2)
        1. money in       → credit, APPROVE
        2. frozen account → DECLINE ACCOUNT_FROZEN
        3. no funds       → DECLINE INSUFFICIENT_FUNDS
        4. the rules      → compile the live ruleset, read the facts, evaluate
        5. hold capacity  → HOLD becomes APPROVE HOLD_CAPACITY_EXCEEDED
        6. freeze         → the FREEZE action
        7. apply & store  → the money moves, the answer is stored under its seq
```

### The four twists, and where each one is handled

**The rules are spoken, and they change.** `nightwatch/rules/compiler.py`
turns a rule's English into an AST. `nightwatch/rules/evaluator.py` runs that
AST against the facts. Both are driven by the rule's `text`, not by its id, so
a rule that is reworded between rulesets still means the same thing. The
whole ruleset is compiled before any of it goes in force, so a ruleset that
does not compile leaves the previous one standing and answers `422
COMPILATION_FAILED` (Rule Language §1.8).

**Money is real.** `nightwatch/state.py` holds the balance, the reservations,
the freezes and the payee history. A HOLD reserves the amount, which lowers
the available balance until an analyst decides. The events of one night are
handled one at a time, so a burst of requests for the same account cannot
approve one withdrawal too many.

**The delivery is messy.** `nightwatch/engine.py` keeps the seq order of the
night, replays a duplicate with the answer it already gave, refuses a
different payload for a seq it already answered (`PAYLOAD_MISMATCH`), and
gives up the slot of an event that never arrived after `gap_timeout_ms` — a
late copy of such an event is `STALE_SEQ`.

**Mistakes have consequences.** An analyst verdict resolves an open hold: a
FRAUD verdict releases the reservation and marks the payee as a fraudster for
the rest of the night, a LEGIT verdict turns the reservation into a final
debit (and credits the receiving account of an INTERNAL transfer).

### Facts are computed on event time

The sample night delivers the seq 3 login *after* the seq 4 SIM swap, but
the answer still has to see both. `received_at` never influences a rule or
the order of the pipeline — only `ts` does, and the feature windows are
`[t − W, t]` with both ends included.

---

## Layout

```
nightwatch/
  models.py        the dataclasses and the vocabularies
  keywords.py      the feature table of Rule Language §2
  state.py         per-night state: balances, holds, freezes, history
  facts.py         the fact and feature engine
  engine.py        the decision pipeline
  waves.py         the reorder buffer
  server.py        GET /health and POST /decide
  cli.py           the replay harness
  rules/
    compiler.py    English → AST
    evaluator.py   AST → boolean
docs/
  SPEC.md          the recovered specification
tests/             the test suite
tools/
  extract_pdf.py   the PDF extractor used to recover the specification
  make_cert.py     a self-signed certificate, for the TLS path
  show_rules.py    print the compiled rules of a ruleset
  show_gaps.py     print the gaps of a night
```

## Verification

```bash
python -m unittest discover -t . -s tests
# Ran 130 tests ... OK

python -m nightwatch.cli problem_set/Night_Watch_Night_0.json
# 7/7 deliveries match the expected answer
```

`tests/test_http.py` starts the real server on a loopback port and drives
the whole of Night 0 through it over HTTP, so the startup and the endpoint
availability are covered by the same run.
