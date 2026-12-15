# Author a decision map

Inspect all changed files, including untracked additions and deletions. In local
mode, `$DIR/sources/index.json` maps repository paths to numbered `old`/`new`
copies in that directory. Read those copies, not current working files. Compare
`old_mode` and `new_mode` too: 100755 is executable, 100644 is not. For an
unchanged file use `git --no-replace-objects show 'COMMIT:path'` at the repo root,
substituting the exact base for old lines and the exact target (base for worktree)
for new lines.
In live mode use `read_review_source` for both changed and unchanged files.
Count blank lines. Anchor the original repository path, never a numbered copy.

Lead with the user's problem and concrete outcome. For refactors describe the
maintenance problem. Explain behavior, risks and tradeoffs in plain language,
one decision per idea, not per file. Omit unknown reasons. State any gaps in
coverage. If there are no readable lines to anchor, explain that instead of
inventing a point.

Use this draft shape for both modes. Supply references to lines, not source text.
The engine adds `version` and `binding` after validation.

```json
{
  "title": "Stop retrying forbidden requests",
  "summary": {
    "problem": "A forbidden request was retried with the same permissions.",
    "outcome": "The client now stops on 403 as well as 400."
  },
  "route": ["retry"],
  "points": [
    {
      "id": "retry", "kind": "decision", "title": "Stop on access denial",
      "symbol": "should_retry",
      "what": "The retry predicate returns false for 400 and 403.",
      "why": "Repeating the request does not grant access.",
      "focus": {"path": "retry.py", "start_line": 2, "end_line": 2},
      "context_lines": [1, 2],
      "links": [{"target": "forbidden", "label": "The server returns 403"}]
    },
    {
      "id": "forbidden", "kind": "test", "title": "Forbidden response",
      "symbol": "test_forbidden",
      "what": "The test expects no retry for 403.",
      "focus": {"path": "test_retry.py", "start_line": 4, "end_line": 5}
    }
  ]
}
```

- Only these fields plus optional `symbol_notes` on points. Include both summary
  fields (1–320 characters each). Titles, symbols and link labels: 1–120 characters.
  `what`, optional `why` and each `meaning`: 1–500 characters.
- 1–40 points with unique IDs (`[a-zA-Z0-9_-]`, 1–48 characters). `route` lists
  every `decision` exactly once, in reading order (1–15). Reach every `context`
  and `test` via `links` (up to 12 per point, no self-links or repeated targets).
- Use repo-relative paths, 1-based inclusive lines. `focus`: 1–25 existing lines,
  default `"side": "new"`; set `"side": "old"` for deleted code. Optional
  `context_lines` spans the enclosing method on that side, includes the focus,
  and is at most 200 lines. A rename is a deletion and an addition.
- Link tests directly from decisions. Put the input in the link label, the expected
  behavior in the test's `what`, and the assertion in its focus. A test's existence
  is not evidence that it passed.
- Explain domain symbols in each focus, including tests. For lookups explain
  both key and table, with the actual selected value. Up to 8 `symbol_notes`
  per point, for example:

  ```json
  [{"symbol": "Mode.TRIAL", "meaning": "Selects the seven-day trial.",
    "declaration": {"path": "plans.py", "start_line": 3, "end_line": 5}}]
  ```

  Match the spelling in the code. Declarations use the same anchor format for
  1–50 lines, even in unchanged files. Omit the declaration for an external symbol.
  Do not anchor binary, non-UTF-8 or oversized files (over 512 KiB), symlinks or
  submodules. If the comparison exceeds 300 paths or 8 MiB of text, narrow the
  range with the reader. Unchanged files cited in the map have a separate 8 MiB
  budget; each unique file counts once at its full size.
