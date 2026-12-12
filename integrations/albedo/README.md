# Mneme in Albedo

In the Mneme-enabled build, open **Albedo** in your workspace and ask a
normal question. No prefix, `hooks.json`, Python cell or separate MCP server
is needed. The [native extension](src/mneme.gleam) is on by default.

- **At session preparation**, Albedo loads core from stores selected for
  core delivery. The session keeps its workspace and selection. Change
  configuration or projects? Start a fresh session to select again.
- **On each human prompt**, it searches the current project and `global`
  independently. No project means global only. A project outage is reported,
  never redirected. Neither `misc` nor linked workspaces are searched
  automatically. Both context and automatic recall must be enabled for each
  participating store. Tool results and agent-generated prompts are not cues.
- **For an explicit action**, ask Albedo to search a particular store, get
  a note, or save something. It gets these tools for the selected grants:

  | Tool | Required arguments | Result |
  | --- | --- | --- |
  | `mneme_recall` | `store`, `query` | Task summaries with exact IDs and omissions |
  | `mneme_get` | `store`, `id` | One note or exact episode edition; up to 8 KiB of body, see `body_range.has_more` |
  | `mneme_save` | `store`, `summary`, `body`, `operation_id` | A new note with verified readback; use an empty body for a summary alone |

Use the logical store names shown in the session, not a server alias. Save
requires both read and write. An unverified save may already have landed:
inspect the store and reuse the **same operation ID and entire payload**
for an exact retry. No automatic transcript capture, feedback, or extra model
call. Prompt recall sends the first 8,192 UTF-8 bytes of human text to
eligible owners. The returned context becomes part of the session and is
visible to its configured model provider. Use only in trusted workspaces.

## Install with Home Manager

Use an existing [native configuration](../../docs/declarative-config.md)
and reachable owners. Add Albedo as a flake input alongside Mneme:

```nix
inputs.albedo.url = "git+https://tangled.org/okami.mom/albedo?ref=main";
```

In the user's Home Manager module (with `inputs` passed through):

```nix
home.packages = [
  (import (inputs.mneme + "/integrations/albedo/package.nix") {
    inherit (inputs) albedo;
    system = pkgs.stdenv.hostPlatform.system;
    configPath = "${config.xdg.configHome}/mneme/memory.toml";
    cli = "${inputs.mneme.packages.${pkgs.stdenv.hostPlatform.system}.client}/bin/mnemed";
  })
];
```

For owners that require credentials, point `cli` at the absolute path of
your existing authenticated client wrapper instead. Do not put credentials
or memory contents in the Nix store. This installs the CLI and its on-demand
daemon, not a login service. It doesn't configure provider accounts.

[package.nix](package.nix) builds an external Gleam `ManagedPlugin` with
Albedo's own SDK. The only upstream substitution changes the default extension
ID from `memory` to `mneme`. Tested against
[fe036548](https://tangled.org/okami.mom/albedo/commit/fe03654820bb7608a6a946f4ffda3c1e7e65eb66)
on x86_64 Linux. Keep the flake lock. Set `defaultMemory = false;` to keep
the upstream default instead. To switch back in Albedo, disable **mneme** and
enable **memory** in `/extensions`, then open a fresh session. The Markdown
files are independent and are neither imported nor deleted.

### Boundaries and troubleshooting

[native.py](native.py) uses the same native selection, passive core reader,
and identity-checked client as the Codex integration, not the Codex recorder.
It only works in local workspaces. Prompt reads share 2.5 seconds of native
work and 4 KiB of output across both stores. They respect retrieval tags,
omit intact cards rather than chopping IDs, and avoid re-sending complete,
unchanged summaries already in core. `omitted_by_hook` counts skipped cards,
including repeats. Explicit recall gets its own 4 KiB. No cached data is
silently treated as current.

If unavailable, the turn continues. Check `mnemed config inspect` and
`mnemed --store NAME status` with the same configuration in that workspace.
Use `--memory-config /absolute/memory.toml` if it is not the default.
After a package update, finish active work, stop any older daemon with
`albedo daemon --stop`, then launch `albedo` again.

## Alternative: stock Albedo with a project cue

Use this **instead of** the native extension, not alongside it.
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

### Enable the command hook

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

### Manual saves without the extension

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
