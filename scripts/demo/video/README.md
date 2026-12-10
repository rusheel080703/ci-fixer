# Demo video pipeline (M7)

Records the A4 demo from real windows running the real commands in `docs/demo_runbook.md`, then builds `data/demo/video/final.mp4` with AI narration (edge-tts) reading the author's script. Plan: `docs/plans/demo_video_pipeline.md`.

## Run it (author, own PowerShell window)

```powershell
powershell -ExecutionPolicy Bypass -File scripts\demo\video\setup_video_env.ps1   # once: .venv-video + ffmpeg
powershell -ExecutionPolicy Bypass -File scripts\demo\video\run_all.ps1
```

Before starting:
- Set Windows to 1920x1080 at 100%.
- Turn on Do Not Disturb.
- Put the narration in `data/demo/video/narration.json`.
- Leave the PC alone, except for the two run-page clicks in phase B. When it's time, the script beeps and prints `Rusheel: click Reject now` or `Rusheel: click Approve now`. The reject note is on the clipboard.

Phase B calls the model, so never start it from a Claude Code tool call.

## Steps

| Step | Script | Model calls | On screen |
|---|---|---|---|
| 0 | `preflight.py` | no | nothing (read-only checks: display, services, frozen executor, S2, I5 pending, sandboxes, narration) |
| A | `phase_a.py` | no | S2; P2 refusal; S2 again; I3 and I5 traces; attack table; R3.F; results listing; code views in Edge |
| B | `phase_b.py` | **yes** | R2.0, R2.2 + R2.3, Telegram sent, run page tour, R3.R reject (human), R4.2, R4.3, R4.5 + probes, approve (human), approved page, Gitea PR |
| C | `phase_c.py` | no | R5.1, R5.2, R5.3, final S2 (demo-b is deleted off-screen) |
| — | `tts.py` | no | narration MP3s and word timings (text goes to Microsoft's edge-tts service) |
| — | `assemble.py` | no | `final.mp4`, `sections/*.mp4`, `contact/*.png`; exits 1 if the video isn't 5-10 min long |

`phase_a.py --dry` records the read-only shots without running `p2_refusal.ps1`. `--plan` on any phase prints its on-screen commands after the secret check, and records nothing.

## Files

- `rec.py`: the recorder (ffmpeg gdigrab), with marks.
- `term.py`, `term_run.ps1`, `wt_profile.json`: real Windows Terminal panes, tee'd logs, and line-arrival times.
- `browser.py`: kiosk Edge, the run page tour, the human-decision waits with their guards, the PR page, and code views.
- `codeview.py`: renders a repo file with highlighted line ranges, found by anchor text.
- `hostdb.py`: read-only SQLite queries.
- `telegram_sent.py`: the read-only Telegram shot.
- `gitea_public.py`: repo visibility for the PR shot.
- `facts.py`: facts from the follower output, and the narration variant choice.
- `timeline.py`: speed and hold fitting.
- `ocr.py`: Windows OCR boxes.
- `slides.py`: renders the deck PDF to PNGs plus word boxes.
- `sections.json`: which clips play under each narration key, plus anchors and highlights.

## Rules the code enforces

- **Never shown on screen:** `.env` values, tokens and the `CHECKPOINT_DB_URL` export. The secret guard runs on every on-screen command. The `RUN_ID` setup runs off-screen.
- **Decisions are human:** the script never clicks Approve or Reject and never touches Telegram.
- **Before each decision:** the run id must be `demo-black-17-FULL-<UTC>`, the row must be pending with the expected number of requests, and both I5 approvals must still be pending. These are checked again after the decision.
- **Eval DB:** S2 must stay `(12482, 12482)` before phase A, after the P2 shot, and at the end.
- **Speed-ups:**
  - Waits go up to 8x and footage up to 2x, and every sped-up piece stays on screen at least 1.2 s.
  - Sped-up parts carry a "4x" or "8x" label and the caption "Waits sped up; nothing staged".
  - The 403, DENIED, P2 and PR shots are never sped up.
