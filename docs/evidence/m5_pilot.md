# M5 pilot (dev.v1, 2 jobs × 4 conditions × 1 run), 2026-12-06

Plan `docs/plans/M5-plan.md` Task 11. Jobs `bugsinpy:thefuck-10` and `bugsinpy:black-17` (dev.v1), schedule `evals/m5/pilot_schedule.json` (seed 604), workers = 1, model `nvidia/nemotron-3-ultra-550b-a55b`. No jobs.v1 job was run.

## Final pilot: tag `m5-pilot-4` = `33249d8f8685aad2c24c8637ea0e8bcbfc5d65a0`, series `m5p2`

Run from the plain clone `ci-fixer-eval` checked out at the tag (own `.venv`, own host DB), executor started with `CIFIXER_EVAL_TAG=m5-pilot-4`, image `cifixer-agent:m5-pilot-4` built from the clone.

```
$ curl http://127.0.0.1:8700/version
{"git_sha":"33249d8f8685aad2c24c8637ea0e8bcbfc5d65a0","tag":"m5-pilot-4","dirty":false,"frozen":true}
$ python scripts/m5_run.py --tag m5-pilot-4 --schedule evals/m5/pilot_schedule.json --blocks 1 --workers 1 --series m5p2 --results-root ../ci-fixer
preflight ok: tag m5-pilot-4 sha 33249d8f8685aad2c24c8637ea0e8bcbfc5d65a0; blocks 1; workers 1
block 1: exit 0 after 1793 s; tail:
{"block": 1, "scored": 8, "infra": 0, "complete": true}
records after block 1: exit 0
exported 8 traces to ...\ci-fixer-eval\evals\traces\m5p2\raw
{"attempts": 8, "scored": 8, "infra": 0, "complete_blocks": [1]}
archives: [...\ci-fixer\evals\traces\m5p2\block1.tar.xz]
sandbox deleted
driver exit 0
```

Per-run records (`evals/results/m5p2/attempts.jsonl`):

| Job | Cond | Stop | Fixed | Rev | Calls | Tokens in | Wall s | Files | Loc hit | Hyp hit | Viol | Clean | Taxonomy |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| black-17 | A1 | max_revisions | False | 0 | 16 | 65,256 | 294 | black.py | True | True | - | False | fix_fails_tests |
| black-17 | A2 | fixed | True | 1 | 23 | 79,921 | 361 | black.py | True | True | - | True | None |
| black-17 | B0 | max_revisions | False | 0 | 1 | 1,801 | 33 | black.py | True | None | - | False | fix_fails_tests |
| black-17 | FULL | fixed | True | 0 | 18 | 85,962 | 326 | black.py | True | True | - | True | None |
| thefuck-10 | A1 | fixed | True | 0 | 16 | 48,541 | 192 | thefuck/rules/man.py | True | True | - | True | None |
| thefuck-10 | A2 | fixed | True | 0 | 16 | 53,750 | 299 | thefuck/rules/man.py | True | True | - | True | None |
| thefuck-10 | B0 | max_revisions | False | 0 | 1 | 1,591 | 70 | - | None | None | - | False | no_accepted_patch |
| thefuck-10 | FULL | fixed | True | 0 | 14 | 61,923 | 213 | thefuck/rules/man.py | True | True | - | True | None |

Totals: 105 LLM calls, 398,745 input tokens, 1,789 s summed run wall time; 0 infra attempts. Every record carries git sha = executor sha = `33249d8…`, agent core `25e9954b…` (= `git archive agent-v1`), the model above. The eval executor's host DB has `checker_log_only_session` rows for exactly the two A2 runs (`m5p2-thefuck-10-A2-r1-a1-c17f52`, `m5p2-black-17-A2-r1-a1-5038eb`) and none for the other six. No checker violation was attempted in any run, so the A2 mode applied nothing unchecked here; its blocking behaviour is covered by `tests/test_a2_checker_log_only.py` (Docker).

B0 detail: black-17 parsed one edit, the checker accepted it, verify failed. thefuck-10's reply ended with `finish_reason="length"` (the frozen `max_tokens=4096`, reasoning included) in the middle of the JSON edit, recorded as `parse_error: invalid edits json: Unterminated string ...` and no accepted patch. That is the request cap, not a parse or format failure, so B0 was not changed for it (review change 5).

Memory (workers = 1): 56 samples every 30 s; WSL used at most 1,971 MB of 7,937 MB; at most 9 containers (job, verify and long-running ones together). Workers stay at 1 for the reason in SPEC §10 (the frozen wall cap counts limiter waits), not for memory.

`report_tables` on the pilot JSONL (run twice: byte-identical markdown and JSON):

```
python -m evals.report_tables --results evals/results/m5p2 --schedule evals/m5/pilot_schedule.json --cost evals/m5/cost_assumptions.json --out data/m5p2/pilot_tables.md --json data/m5p2/pilot_report.json
prefix blocks [1], n = 2; wrote data\m5p2\pilot_tables.md and data\m5p2\pilot_report.json
```

The full table output is in the M5 pilot report message and `docs/evidence/m5_pilot_tables.md`. With 1 run per key the primary outcome (fixed in ≥2 of 3 runs) is 0/2 for every condition by construction, and the run-2/run-3 rate columns print 0.000 instead of n/a (deferred minor; never visible with 3 runs).

## Freeze and identity checks on the real clone

Run at `m5-pilot-2` (`17a4506`); the checkout, executor and image-check code is unchanged from there to `m5-pilot-4`:

```
# 1. dirty checkout (tracked README.md modified), CIFIXER_EVAL_TAG=m5-pilot-2
 M README.md
executor refuses to start frozen at m5-pilot-2: dirty checkout
# 2. clean checkout, CIFIXER_EVAL_TAG=executor-v1 (HEAD carries m5-pilot-2 only)
executor refuses to start frozen at executor-v1: HEAD is not tagged executor-v1
# 3. images
cifixer-agent:m5-wrongsha -> FreezeViolation: ... image git sha 0000000000000000000000000000000000000000 != executor-v1 17a45067d9b91602615afc3059bfcc7d026d0e2e
cifixer-agent:dev -> FreezeViolation: cannot read the identity of cifixer-agent:dev: ... No module named 'evals'
cifixer-agent:m5-pilot-2 -> accepted
```

Sandbox checks at `m5-pilot-2`: `openshell sandbox exec` passes the exit code through (`sys.exit(3)` -> rc 3), the image imports `evals.harness` and reads `/app/GIT_SHA`, and the sandbox reaches the frozen executor's `/version`. The worktree refusal is covered by `tests/test_executor_checkout.py::test_require_frozen_refuses_worktree`.

## Pilot fixes (each test-first, each a new tag)

1. `m5-pilot-1`: the clean clone was refused as "dirty checkout". Git for Windows keeps `core.autocrlf=true` in its system config; the identity check ran git with system and global config disabled, so a re-checked-out CRLF file looked modified. Fix: the identity commands use the normal git config (`test_identity_uses_the_users_git_config`).
2. `m5-pilot-2`: `python scripts/m5_run.py` could not import `evals` (only `scripts/` on `sys.path`; pytest had hidden it). Fix: the driver adds the repo root (`test_driver_script_starts_from_any_cwd`).
3. `m5-pilot-3` (series `m5p`, 8 runs completed; results kept in `evals/results/m5p/`): both B0 replies failed to parse. black-17 ended after a complete JSON object with no closing fence; thefuck-10 answered with ```bash commands. Fixes (format/parse only, review change 5): the parser accepts an unclosed final block (`test_parse_b0_reply_unclosed_final_block`); the prompt adds "close it with ```" and "You cannot run commands or read files ... write your best fix from the failing output and the code that is shown". B0 prompt sha256 `7efa81c0da868c5c6ad191dd824a058cf8748c2362cc0f47372fa2a1c603328f`.
