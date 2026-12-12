# Mneme in Albedo

Start a message with `mneme: ` and a short search cue on its own line:

```text
mneme: retry after an interrupted save
What should I check before trying that write again?
```

[Albedo's command hooks](https://tangled.org/okami.mom/albedo/blob/fe03654820bb7608a6a946f4ffda3c1e7e65eb66/extensions/hooks/README.md)
can add project summaries to that turn without a fork, extra model call or
second database owner. The hook sends **only the cue** to the selected owner.
Albedo still receives the whole message and adds the result to the session
transcript and model context. Ordinary, unmarked prompts do not contact Mneme.

## Enable for local workspaces

1. Use an existing [native configuration](../../docs/declarative-config.md)
   and running project owner. In the workspace, run
   `mnemed --json config select --config /absolute/memory.toml --cwd "$PWD"`.
   Check that `read_default` names an active `workspace = "project"` store with
   the intended ID and `eligible.context = true`. No global, misc, library,
   inactive or offline-path fallback is used. Discovery may contact configured
   catalog publishers. A cue is foreground context, not a background task.
2. Keep this checkout together: [recall.py](recall.py) imports shared helpers
   from [integrations/codex](../codex). Merge this entry into
   `$ALBEDO_HOME/hooks.json` (normally `~/.albedo/hooks.json`), substituting
   absolute, shell-quoted paths to Python 3.11+, this script, the same config and
   the native CLI. Do not include tokens or prompt substitutions in the command.

   ```json
   {
     "hooks": {
       "UserPromptSubmit": [
         {
           "hooks": [
             {
               "type": "command",
               "command": "'/absolute/python3' -I -B '/absolute/mneme/integrations/albedo/recall.py' --config '/absolute/memory.toml' --cli '/absolute/mnemed'",
               "timeout": 5
             }
           ]
         }
       ]
     }
   }
   ```

3. Enable **hooks** in `/extensions` in Albedo, then try the prompt above in a
   fresh session. The marker must begin the first line. To turn this off,
   remove only this hook entry.

The adapter admits up to 128 KiB of event JSON and an 8,192-byte UTF-8 cue.
It checks the session workspace against the process directory, freezes native
selection, requests one identity-guarded canonical `recall_context` with the
store's retrieval tags, and rechecks selection before delivering. Native work
shares a 2.5-second deadline. Up to 4,096 UTF-8 bytes of untrusted project
context include the database ID, summary completeness, native partial coverage
and number of task cards omitted by the hook. Historical episodes keep their
exact edition. The hook does not load bodies, deliver the separate core lane,
write, train or invoke the Codex/Claude recorder.

A failure produces a note, not a blocked turn or an empty-store claim. Check
`mnemed config inspect --config /absolute/memory.toml --cwd "$PWD"` and
`mnemed --memory-config /absolute/memory.toml status` in the same workspace.
Use trusted workspaces: Albedo's hook receives model-facing prompt text, **not**
a human-authenticated event. A matching non-human prompt can also trigger a
read. Its empty transcript path and absent turn receipt cannot support automatic
capture. Do not point the Claude recorder at Albedo.

## Manual saves

After confirming the same active project and write grant, use the normal CLI
in that workspace, including from Albedo's Python kernel:

```python
print(await run("/absolute/mnemed", "--json", "--memory-config", "/absolute/memory.toml",
                "save", "Inspect the operation receipt before retrying.",
                "--operation-id", "retry-review-1", cwd="/absolute/project").text())
```

Use your own stable operation ID for each distinct submission. Inspect an
ambiguous outcome before retrying; retain the **same ID and entire payload**
for an exact retry. See [SAVE](../../docs/cli-and-mcp.md#save-and-retry).
Albedo's built-in `memory` extension is separate. A globally configured Albedo
stdio MCP server does **not** inherit each session's working directory; do not
rely on it to pick a project.

Run the provider-free adapter tests from Mneme's root:
`python3 -m unittest discover -s integrations/albedo -v`.
