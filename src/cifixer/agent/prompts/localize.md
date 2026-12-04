Find the source files most likely to contain the bug behind the failure below.

Use `exec` to read the failing test, the traceback and the code it calls. Start from the frames in the traceback and the expected failure. If the last verification lists failing tests, run one of them with `exec` (the same runner as the failing command) to read its error. You have a few tool calls; do not list or print the whole repository.

When you are done, reply with one JSON object and nothing else, listing at most 3 files, most likely first. For each file give the line numbers of the code you suspect (at most 10; the next step is shown the code around them):
{"hypotheses": [{"file": "path/relative/to/repo.py", "reason": "one sentence", "rank": 1, "lines": [120, 134]}]}
