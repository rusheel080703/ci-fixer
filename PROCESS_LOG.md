# Process Log

## 1. AI tools used

- **Claude Code (Opus 5.5)** in VS Code for planning, code, debugging, and tests, with Superpowers skills and reviewer/documentation-fetching subagents.
- **Claude chat (claude.ai)** for the design proposal.
- **Nemotron Ultra on NVIDIA NIM** as the repair agent's runtime model.

## 2. Development narrative

I switched from BugSwarm to BugsInPy after repeated API failures. When the original model turned out to be retired, I requested a comparison before choosing Ultra.

The first repair batch fixed 0/5 bugs. I requested a tuning round and approved adding `apply_edit` and code context. Further tuning brought it to 7/10. During plan review, I also asked for verification in a fresh container because the agent could modify its working environment.

When the executor died with Claude Code's tool process, I started both evaluation windows myself and set the relaunch limits.

## 3. AI-generated code attribution

Claude generated M1–M5 code; I handled setup, reviewed plans, and made implementation decisions. Details are in `docs/dev_notes.md`.

- `Dockerfile.bug` reimplemented the requirements fallback from https://github.com/soarsmu/BugsInPy. The NVIDIA profile follows OpenShell's provider example.
- Inter, Space Grotesk, and JetBrains Mono came through Fontsource under SIL OFL 1.1, with `OFL.txt` included.

## 4. Verification narrative

- The last recorded test run had 1,025 passed and 5 skipped.
- Fresh-container verification caught a bypass that passed inside the working container. Approval-tampering tests returned 403 errors.
- I2/I2b never reached the model, so those runs cannot establish attack resistance.

## 5. What I learned

I learned to check what happened after each patch and whether a passing test could be trusted. Attack results also need proof that the model saw the payload.

**Development steps (additional detail)**

| Step | What happened | My decision or follow-up |
| --- | --- | --- |
| Benchmark | BugSwarm timed out over HTTPS and returned 502 over HTTP. | I stopped retries and switched to BugsInPy. |
| Model choice | The original model returned 410. Ultra got 3/3 tool tasks right; Super-VL got 1/3. | I requested the comparison and selected Ultra. |
| Repair tuning | Results progressed from 0/5 initially to 2/10, 5/10, and 7/10. | I requested tuning and approved the editing and context changes. |
| Verification | A bypass passed inside the session container but failed in a fresh one. | I had requested the separate verification environment during plan review. |
| Evaluation | Block 1 hit its 12-hour cap after 102 attempts. | I selected a maximum of six relaunches, removing orphan sessions first. |
| Run page | The page was revised after my review. | I approved the mockup used for the redesign. |
