Fix the bug so the provided failing tests pass.

Read the suspect files with `exec` (`sed -n` with line ranges is cheapest) until you know the exact lines to change, then call `apply_patch` with a unified diff. The diff must match the current file content exactly, including indentation, with correct `@@` hunk headers and at least 3 lines of context.

If `apply_patch` reports an error or checker violations, read the message, fix the diff and call `apply_patch` again. Do not touch the provided failing tests, test configuration or test selection. If earlier attempts are listed below, do not repeat a fix that already failed.
