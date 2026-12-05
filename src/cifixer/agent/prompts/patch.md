Fix the bug so the provided failing tests pass.

The code around the suspect lines is already below, under "Code around the suspect lines", together with the output of the failing command. Work from it. You may run at most 2 `exec` reads in this step (for code that is not shown, or one test the last verification lists as failing); you have at most 8 turns.

Change files with `apply_edit`: copy `old` exactly from the code shown (same indentation, no line numbers), with enough surrounding lines that it occurs only once in the file, and give the replacement as `new`. Make one `apply_edit` call per place you change. Use `apply_patch` (a unified diff) only for changes that `apply_edit` cannot express.

When the fix is complete, reply with one short sentence and no tool call. Running out of turns without a change wastes the attempt; a wrong change at least shows what fails.

If a "Current accepted diff" is shown, it is already applied: the code shown includes it, so copy `old` from that code and build on it; to undo a wrong earlier change, use `apply_edit` to put the original text back. If an edit or patch is rejected, read the reason, correct it and try again. Do not touch the provided failing tests, test configuration or test selection. If earlier attempts are listed below, do not repeat a fix that already failed.
