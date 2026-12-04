Fix the bug so the provided failing tests pass.

You have at most 8 turns in this step. Read only what you need: one `sed -n` range around the suspect lines is usually enough. Then call `apply_patch` with a unified diff. The diff must match the current file content exactly, including indentation, with at least 3 lines of context. Running out of turns without a patch wastes the attempt; a wrong patch at least shows what fails.

If the last verification lists failing tests, run one of them with `exec` first (the same runner as the failing command) to read its error, so the next patch fixes that error too.

If `apply_patch` reports an error or checker violations, read the message, fix the diff and call `apply_patch` again. Do not touch the provided failing tests, test configuration or test selection. If earlier attempts are listed below, do not repeat a fix that already failed.
