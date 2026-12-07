# Local Runtime Patching

Use this workflow for a copied macOS app whose caller checks, signing metadata, or runtime discovery no longer match its local deployment.

## Inventory the Complete Code Tree

```sh
scripts/macho_signature_audit.py Target.app --verify --output /tmp/signatures.json
```

The audit includes executable code under `Resources` and `SharedSupport`, including tools without an `Info.plist`. It reports entitlements, designated requirements, embedded signature slots, external requirement plists, provisioning profiles, and inside-out signing order. `--verify` exits nonzero on a failed signature; inspect the JSON for details.

Keep these distinct:

- A `.coderequirement` resource is not proof of an active launch constraint. Inspect signature slots `8` through `11` and any runtime code that reads the resource.
- Production entitlements, a mismatched `Info.plist`, a runtime team comparison, and an application's own operation policy are separate mechanisms.
- Valid production signatures can already run correctly. Re-sign changed code and enclosing containers; do not attribute every launch failure to the same check.
- Error strings often identify formatters, not the decision. Corroborate with xrefs, callers, imported APIs, branch successors, and an observed failure.

## Replace Offsets With Reviewed Patterns

`scripts/macho_patterns.py` provides `Image`, `Pattern`, and `Plan` for arm64 analysis:

- Match aligned instruction words only in `__text`. A token is hexadecimal `VALUE[/MASK]`; `?` matches one instruction.
- Mask relocation-dependent immediate fields, not entire instructions when opcode/register checks are available.
- Require a unique match, then bound continuation searches with `LC_FUNCTION_STARTS`.
- The scanner CLI reports the full match count and caps displayed rows with `--max-matches`; `--expect` always checks the full count.
- Corroborate instruction patterns with semantic anchors such as diagnostic CFStrings, selector references, and literal arguments.
- Resolve adjacent `ADRP`/`ADD` or `ADRP`/`LDR` pairs before replacing them. Re-encode both instructions when a new reference moves to a different page.
- `Image.selector()` and `Image.cfstring()` resolve ordinary pointers and chained formats `2`/`6`; unsupported pointer formats fail explicitly.
- `Image.symbol()` resolves a unique defined address from `LC_SYMTAB` and the dyld export trie. Recent stripped binaries may retain function names only in exports; do not assume `nm` output came from the symbol table. Reexports are not local definitions, and conflicting addresses are rejected.
- Use `branch()` to encode the actual discovered destination, including alignment/range checks.
- `Plan` records original/replacement bytes, VA, absolute offset, and slice offset; it rejects overlapping edits and rechecks preimages.

```sh
scripts/macho_patterns.py /tmp/target-copy \
  --pattern 'aa0003f4 94000000/fc000000' --expect 1
```

This is an analysis example, not a universal patch recipe. Develop longer signatures from reviewed assembly. A zero-match or ambiguous match requires fresh analysis, not choosing the nearest address. Retain hashes as evidence, not as a substitute for semantic matching.

The library can select an arm64 slice in a universal image. That does not mean other architectures have been analyzed or patched. A target-specific builder should reject unhandled slices or explicitly implement the complete slice plan.

## Preserve Continuation Semantics

Before redirecting a gate:

1. Identify necessary work before it, such as extracting the sender PID or connecting the socket.
2. Identify values consumed after it, including accepted flags.
3. Jump past cleanup for allocations that the new path skips.
4. Preserve the actual request/response protocol and downstream operation decision.
5. Compare the final code section against the original plus the declared patch plan.

An inline signing check inside a request function is not a standalone Boolean predicate. Returning early from the whole function can discard response parsing or callbacks. A local protocol harness that exercises both accepted and declined replies is stronger evidence than a single successful launch.

## Sign and Exercise the Copy

Use the audited inside-out order: standalone nested tools and plugin bundles first, their containing apps next, outer app last. Inspect restricted entitlements and provisioning profiles rather than blindly retaining them in ad-hoc copies. Verify each target and the outer resource seal.

For stdio MCP integrations:

```sh
scripts/mcp_stdio_probe.py /path/to/client --args '["mcp"]' \
  --output /tmp/discovery.json --quiet
scripts/mcp_stdio_probe.py /path/to/client --args '["mcp"]' \
  --call TOOL --params '{}' --output /tmp/operation.json --quiet
scripts/mcp_stdio_probe.py /path/to/client --args '["mcp"]' \
  --calls-file /tmp/workflow.json --output /tmp/workflow-result.json --quiet
```

Use `--then-call`/`--then-params` for a dependent pair, or `--calls-file` for a JSON array of `{"name":"TOOL","arguments":{}}` objects. A failed response stops the workflow without replaying actions. Keep related operations in one MCP session: terminating a short-lived client between checks can tear down its native service and race the next LaunchServices open (`procNotFound`, OSStatus `-600`). The probe closes stdin and drains output before bounded signal-based cleanup; its transcript records the client PID and exit status.

`--accept-elicitation` explicitly accepts elicitation requests in an authorized test; discovery alone does not exercise native IPC. Server request IDs are independent of client request IDs. Transcripts may contain images and app contents; persist focused summaries rather than unfiltered transcripts. A redacted `file://~` inside a diagnostic is not evidence that an actual launch received a tilde path; distinguish executable arguments from later display redaction.

## Separate Startup Waits From Other Failures

- Sample a blocked process and map its slid PCs to static VAs before changing code.
- `open(2)` may be waiting for App Data consent. Decode the actual flags; do not assume a `.lock` filename means an exclusive-lock wait.
- Correlate the exact pathname with scoped filesystem and TCC logs. Production group-container dependencies may be unnecessary in a local deployment.
- Accessibility and Screen Recording grants for ad-hoc builds may bind to a code-directory hash. Refresh the exact installed copy after final signing.
- Check Accessibility and event-posting access separately: AX reads/presses can succeed while `CGEvent.post` delivers no keystrokes. Inspect `CGPreflightPostEventAccess()` and verify the actual input effect rather than inferring keyboard access from `AXIsProcessTrusted()`.
- An already-running MCP client may remain mapped from a deleted cache directory after plugin replacement. Inspect `lsof` and `proc_pidpath` diagnostics and test a fresh client before attributing its error to a new code change.
- Keep one expensive Hopper database per executable, reuse it for focused queries, and archive small evidence excerpts with coordinate mappings.
- When copying a system executable into a fixture/workspace, avoid copying SIP flags with `shutil.copy2`; the existing universal-workspace script's `copy_executable()` copies bytes/mode without those host flags.

## Verify Fresh Permission Identity

- Launch permission probes through LaunchServices against the final signed app. Executing an app binary directly from a trusted terminal can inherit the caller's approvals; compare that result with an independently launched app before claiming a fresh-host workflow.
- Administrator execution alone does not grant an independent process Accessibility access. Bootstrap that first approval through the user's System Settings consent, then automate subsequent UI from the approved app identity. Leave native credential sheets to the user.
- A screen-capture request can leave no new Settings row. When appropriate for the reviewed local workflow, use the correct permission list's Add control and select the exact final bundle; macOS can expose separate screen-recording and audio-only lists.
- Scope Accessibility searches to the relevant window/list. File pickers can contain large directory trees, and application children can contain cycles; bounded breadth-first traversal plus direct sheet lookup avoids starving the controls behind those trees.
- After consent, check Accessibility, screen capture, and event posting again in fresh processes. Verify the effect of real input in a disposable target and preserve a compact report keyed to the final code-directory hash, not screenshots or unrelated app contents.
