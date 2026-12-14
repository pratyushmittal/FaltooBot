# Changelog

All notable changes to `faltoobot` will be documented in this file.

## 7.8.1 — 2026-12-14

### Fixed
- WhatsApp video messages and video notes are no longer silently ignored; they are downloaded to the session workspace and passed to the assistant with their caption, file path, size, and duration.

### Changed
- Upgraded the `openai` SDK to `3.68.0`.

## 7.8.0 — 2026-12-08

### Fixed
- WhatsApp now pauses notification delivery when the socket disconnects, batches queued notifications per chat into a single reply on recovery instead of flooding separate messages, and resends unsent replies without repeating the model call.
- Session histories no longer grow unbounded after auto-compaction or image generation: pre-compaction turns are archived automatically, generated images are stored by workspace path instead of inline base64, and `faltoobot update` cleans up existing bloated histories.

### Changed
- Session reads and writes now use compact `orjson` serialization off the event loop, and reopening an existing session skips redundant disk parsing and rewrites.

### Removed
- Removed the experimental post-response hooks feature (`/run-hooks` and `[hooks]` config).

## 7.7.4 — 2026-11-11

### Fixed
- Image generation works again with ChatGPT / Codex sign-in. OpenAI's Codex backend stopped running the built-in image tool, so the assistant now calls OpenAI's image service directly, the way Codex does, and can also edit images you send.

### Changed
- Images are now made with OpenAI's `gpt-image-2.6-sunburst` model.

## 7.7.3 — 2026-11-11

### Changed
- Updated the WhatsApp library (Neonize) to 0.10.0 for the current WhatsApp protocol. Quoted replies in groups are more reliable, and restarts and `faltoobot whatsapp-login` no longer hang while waiting to stop.

## 7.7.2 — 2026-10-01

### Fixed
- On macOS, the shared browser no longer loses its logins when a cron job or background agent restarts it. `faltoobot browser` now launches Chrome in your desktop session, so it can unlock its saved cookies, and the browser keeps running after the terminal closes.

## 7.7.1 — 2026-10-01

### Fixed
- Long command output now keeps its end, where test summaries and errors are, and says how much was cut, instead of silently dropping everything after 12,000 characters.
- Searches like `rg pattern` no longer hang until the timeout in headless runs and sub-agents.
- Python scripts that time out now keep the output they printed before being stopped.

### Changed
- On machines without a `python` command, the assistant is told to use `uv run python`, avoiding repeated "command not found" errors.

## 7.7.0 — 2026-09-30

### Added
- Added support for Claude and other models through OpenRouter.

### Changed
- Saved chats and archives now omit bulky token-attribution data, with cleanup on `faltoobot update`.

## 7.6.3 — 2026-09-11

### Changed
- Image generation now uses GPT-Image-2.5 Sunburst.

## 7.6.2 — 2026-09-06

### Fixed
- Post-response hooks no longer run an extra review after reaching the iteration limit.

## 7.6.1 — 2026-09-06

### Fixed
- Sessions containing incomplete image-generation calls can reopen without deleting their local history.

### Changed
- Added the developer message recommended on the GPT Astra page to keep code changes focused, including after compaction.

## 7.6.0 — 2026-08-27

### Added
- Added opt-in AI code-review hooks with global or project settings and automatic or manual execution.
- Session integrations can now append developer messages directly.

### Changed
- Hook reviews use the active chat model, history, instructions, and tools, then return relevant feedback to the assistant for another pass.

## 7.5.0 — 2026-08-14

### Added
- Generated images are now saved in the session workspace and recorded beside their image-generation calls, so Faltoochat can display them and the assistant can reuse them in later work.

### Fixed
- `/compact` now works with Codex OAuth after the backend moved compaction to the streamed Responses API.

## 7.4.1 — 2026-07-10

### Fixed
- Fixed WhatsApp replies failing after 7.4.0 with a corrupt wire-format error.

## 7.4.0 — 2026-07-10

### Added
- WhatsApp can now render Markdown tables as native rich tables while preserving surrounding text.
- Group approval requests now include Approve and Deny buttons.

### Changed
- Updated Neonize to 0.4.1.post0 for newer Whatsmeow compatibility and connection reliability fixes.

### Fixed
- WhatsApp group mentions now resolve LID participants correctly.

## 7.3.1 — 2026-07-10

### Changed
- New installs now default to `gpt-5.6-sol`, and `faltoobot update` moves configurations still using an earlier default model.

## 7.3.0 — 2026-07-10

### Added
- Custom `faltoochat` slash commands now accept arguments and substitute `$1`, `$2`, and `$*` in saved prompt files.

### Fixed
- Codex OAuth login now falls back to localhost port 1457 when port 1455 is busy, and rejected refresh tokens now prompt for sign-in instead of being retried repeatedly.
- Faltoochat now ignores internal Codex response metadata instead of displaying it as an unknown message.
- Saved message timestamps are no longer sent back to OpenAI when replaying chat history.

## 7.2.2 — 2026-06-30

### Added
- Restored `faltoobot whatsapp-login` for rerunning WhatsApp Link Device authentication.

## 7.2.1 — 2026-06-06

### Fixed
- Avoid replaying OpenAI image generation response items when `store=false`, preventing stale `ig_...` item errors while keeping local histories unchanged.

## 7.2.0 — 2026-05-30

### Added
- Added the built-in OpenAI Responses image generation tool, so Faltoobot and WhatsApp can generate images directly without loading the old image-generation skill.
- Added external WhatsApp image generation coverage with a fake WhatsApp client and real OpenAI image generation.

### Changed
- WebSocket reasoning summaries now request concise summaries.

### Fixed
- WebSocket streaming no longer retries OpenAI invalid request errors.
- WebSocket E2E tests are skipped on GitHub Actions where Codex OAuth is unavailable.

## 7.1.0 — 2026-05-29

### Added
- OpenAI WebSocket mode now prewarms sessions and keeps response state across turns for faster follow-up streaming when `openai.websocket = true`.
- Added external WebSocket E2E coverage for API key and Codex OAuth auth, including token caching and auth failure behavior.

### Fixed
- WebSocket streaming now recovers through the prewarm gate when cached response ids expire or connection limits are hit, while avoiding retries for auth/client errors.
- WhatsApp answer streaming now retries transient OpenAI stream interruptions.

## 7.0.4 — 2026-05-27

### Fixed
- WhatsApp background notifications now wait for the bot to connect before claiming queued notifications.

### Changed
- Docs and background-notification guidance now consistently use `faltoochat --notify` for AI/sub-agent notifications and `faltoobot notify` for final script output.
- Updated locked dependencies and pre-commit hooks.

## 7.0.3 — 2026-05-27

### Fixed
- `faltoobot update` now heals saved sessions with missing tool-call outputs, avoiding replay errors from older interrupted conversations.
- Sessions now use an explicit `last_used` marker again, so maintenance writes do not accidentally change the active session.

## 7.0.2 — 2026-05-27

### Fixed
- WhatsApp replies now avoid another OpenAI SDK `output=None` crash when extracting the final answer text.
- `faltoobot update` no longer runs `brew install libmagic` repeatedly when macOS can already load libmagic.

## 7.0.1 — 2026-05-27

### Fixed
- HTTP streaming now avoids an OpenAI SDK parser crash when completed response output is empty.

## 7.0.0 — 2026-05-26

### Breaking
- WhatsApp now blocks all chats when `bot.allowed_chats` is empty. Add allowed direct chats explicitly before upgrading if you used the old open-by-default behavior.

### Added
- Background notifications can now use `faltoochat --notify` to send sub-agent results back to WhatsApp or Faltoochat, including follow-up session ids.

### Changed
- OpenAI WebSocket streaming is disabled by default again; set `openai.websocket = true` to opt in.
- Update/setup now installs required `libmagic` system dependencies on supported Linux/macOS environments.

### Fixed
- WhatsApp notification polling now recovers stuck queue items and keeps running after a notification failure.
- Review search selections keep the selected file and line active after refresh.

## 6.5.2 — 2026-05-20

### Fixed
- WebSocket streaming now accepts larger response events, avoiding `message too big` disconnects.

## 6.5.1 — 2026-05-20

### Fixed
- WebSocket streaming now uses the bundled certificate store to avoid SSL verification failures on macOS Python installs.

## 6.5.0 — 2026-05-19

### Added
- Review split view can now open a second file beside the current diff with `Shift+O`, switch panes with `o`, and close the split with `q`.
- Review diffs can now switch to an added-lines-only view.

### Changed
- Project search now prioritizes already-open review files.
- Refreshed locked dependencies.

## 6.4.1 — 2026-05-16

### Fixed
- Backfilled the WebSocket default migration for users who upgraded through earlier 6.x releases.

## 6.4.0 — 2026-05-16

### Added
- Manual compaction now archives the previous `messages.json` before replacing it.

### Changed
- Refreshed dependencies, including OpenAI, Textual, Ruff, and Ty.

### Fixed
- Cancelling the `@` file picker now inserts a literal `@` in chat and review comments.
- Review project search now jumps to the selected line, not just the file.

## 6.3.0 — 2026-05-15

### Added
- Added `/compact` to manually compact long chat histories in Faltoochat and WhatsApp.

### Changed
- Project search now matches file paths fuzzily, so partial names can find matching files more easily.
- Review file subtitles now show the full workspace-relative path.

### Fixed
- Review no longer crashes when the workspace or a deleted file is missing.

## 6.2.0 — 2026-05-12

### Added
- Faltoochat now shows the changelog after `faltoobot update` and warns when a newer version is available.

## 6.1.0 — 2026-05-09

### Changed
- OpenAI WebSocket streaming is now enabled by default. Set `openai.websocket = false` to turn it off.
- Faltoochat rate-limit notices now show remaining allowance, for example `Remaining limit: 1h = 89% ・ 3d = 59%`.

## 6.0.0 — 2026-05-08

### Breaking
- Removed the interactive `faltoobot configure` command. Run `faltoobot update` to create or migrate `~/.faltoobot/config.toml`, use `faltoobot codex-login` for Codex / ChatGPT OAuth, and edit the config file directly for other settings.

### Added
- Added optional OpenAI Responses WebSocket streaming with `openai.websocket = true` for lower-latency tool loops.
- Faltoochat now shows basic `codex.rate_limits` events instead of ignoring them.

### Changed
- Refreshed locked dependencies, including the OpenAI SDK.

### Fixed
- Assistant responses are now saved correctly in `messages.json` when WebSocket streaming is disabled.
- ChatGPT OAuth/Codex streaming no longer reuses cross-turn `previous_response_id`, avoiding repeated `previous_response_not_found` errors.
- Tool/rate-limit status blocks no longer merge into the assistant response while streaming.
- Voice note transcription now reports a clear error when no OpenAI API key is configured.

## 5.3.0 — 2026-05-06

### Added
- WhatsApp bot can now request approval for unknown groups when mentioned, and allowed direct chats can approve, deny, or list group requests with `/approve_group`, `/deny_group`, and `/groups`.
- WhatsApp shared locations and live locations are now included in prompts with coordinates and a Maps link.
- Faltoochat responses can now be stopped with `Ctrl+C` while streaming.

### Fixed
- ChatGPT OAuth-backed Codex requests now include aligned thread headers for more reliable session continuity.
- WhatsApp slash commands with extra text are now treated as normal messages instead of accidentally running the command.

## 5.2.0 — 2026-05-06

### Added
- Faltoochat review now supports file-level comments with `Shift+C`.

### Changed
- Faltoochat now sets the terminal tab title to the workspace folder name and shows when it is answering.
- Faltoochat retry errors now clear when retrying and focus returns to the composer.

## 5.1.0 — 2026-05-06

### Changed
- WhatsApp bot now picks up direct and group allowlist edits while running, without requiring a service restart.
- Faltoochat now refreshes the composer repository/branch title when the branch changes outside the app.

### Fixed
- WhatsApp group allowlist checks now match the group JID directly, avoiding participant-ID matching confusion.

## 5.0.0 — 2026-05-05

### Breaking
- WhatsApp `allow_group_chats` now accepts group JIDs instead of participant IDs. Replace old participant phone/JID entries with the group JIDs you want the bot to keep history for and reply in.

### Fixed
- Review hunk counts now refresh when tab contents change.
- Review line selection now stays on the selected line instead of jumping to the next line.

## 4.1.2 — 2026-05-05

### Changed
- Refreshed locked dependencies.

### Fixed
- Faltoochat now re-parses streamed Markdown when an answer completes, so code blocks render correctly after streaming.
- Faltoochat transcript navigation shortcuts now work from the chat shell instead of only from the composer.

## 4.1.1 — 2026-05-04

### Fixed
- WhatsApp answer streaming now retries once after transient incomplete chunked-read connection failures.
- WhatsApp `/reset` now preserves `AGENTS.md` in the new workspace so chat instructions and memory survive.
- Review diff colors now stay readable across light and dark themes without forcing the wrong content background.
- Browser automation now has a bounded shared-CDP connector with clearer errors when the FaltooBot browser is missing or using the wrong profile.

## 4.1.0 — 2026-05-03

### Added
- Faltoochat composer now shows the current git repository and branch, plus removable attachment checkboxes below the composer.
- WhatsApp documents are saved into the workspace and summarized in chat history with filename, size, and page count when available.
- Added a `read-document` skill for extracting PDFs and other documents from files or links.

### Changed
- Background notifications now use clearer WhatsApp instructions so useful updates are surfaced naturally and `[noreply]` is reserved for noisy updates.
- Review file titles now include staged hunk counts.

### Fixed
- Faltoochat retry errors now escape Rich markup in exception text and render with normal transcript spacing.

## 4.0.0 — 2026-05-01

### Changed
- Removed the persistent Python shell tool. Use `run_shell_call` with `uv run --with ... python` for ad-hoc Python packages in skills and scripts.
- Bundled browser and image-generation skills now use `uv run --with ...` examples.

### Fixed
- Browser skill guidance now avoids Playwright persistent-context launches that can hide saved website logins.

## 3.5.0 — 2026-04-30

### Added
- Faltoochat now shows inline errors with a Retry action when answer streaming fails.
- Review diffs now show subtle indent guides for easier code review.

### Changed
- Faltoochat starts by loading recent session history and can load the full history on demand.
- Browser automation is safer when reusing an existing debugging browser profile.

### Fixed
- Session resume now clears its loading state if loading fails.

## 3.4.0 — 2026-04-28

### Added
- Faltoochat composer now supports `Alt+Up` and `Alt+Down` to jump between user and assistant messages in the transcript.
- Faltoochat now rings the terminal bell when an answer finishes.

### Fixed
- Review diff mode switching keeps the current cursor line centered.
- Queue and composer borders now render cleanly together.

## 3.3.1 — 2026-04-25

### Changed
- WhatsApp two-person groups now behave like direct chats and reply without needing a mention.

## 3.3.0 — 2026-04-25

### Added
- WhatsApp bot now supports `/inspect` to show the last 20 tool calls for the current chat.

## 3.2.5 — 2026-04-25

### Changed
- Image generation skill guidance now points agents to the Python tool instead of shell commands.

## 3.2.4 — 2026-04-25

### Fixed
- OpenAI Codex login and token refresh now retry with a bundled certificate store when macOS Python cannot find local root certificates.

## 3.2.3 — 2026-04-25

### Changed
- Default OpenAI model is now `gpt-5.5`; update migrates configs that were still using the previous default.
- `/status` now includes the current session ID and workspace.

### Fixed
- Conversation compaction now starts at the intended 200k token threshold.

## 3.2.2 — 2026-04-25

### Changed
- WhatsApp group prompts now use the primary sender ID in `[from ...]` labels so it lines up better with mention references.

## 3.2.1 — 2026-04-25

### Changed
- Updated locked Python and website dependencies, plus deploy workflow actions.

### Fixed
- Python tool calls now receive configured OpenAI and Gemini API keys, matching shell tool behavior.

## 3.2.0 — 2026-04-25

### Added
- Faltoochat sessions can now be named, resumed from a picker, and are sorted by recent use.
- Review diff navigation now supports jumping back to the previous cursor position with `Ctrl+O`.

### Changed
- The bundled image-generation skill now uses OpenAI image examples.
- WhatsApp group and album turn handling is simpler and more consistent, including addressed slash commands in groups.
- Update now runs a simpler built-in migration step instead of the old versioned migration runner.

### Fixed
- OpenAI OAuth login now URL-encodes authorization parameters more safely.
- Review refresh no longer crashes when an active untracked file is deleted.
- Update now removes obsolete session `last_used` marker files.

## 3.1.3 — 2026-04-20

### Changed
- WhatsApp group chats now keep recent unmentioned messages as context for later mentions and replies.
- Group turns now include the sender name in stored chat context.

## 3.1.2 — 2026-04-20

### Changed
- Fixed slash-command debounce handling.

## 3.1.1 — 2026-04-20

### Changed
- Refined the Python skill docs for `run_in_python_shell`, including the multi-turn image-generation examples.

## 3.1.0 — 2026-04-20

### Added
- `run_in_python_shell` for multi-step Python work and optional integrations.

### Changed
- Python skill examples now use `run_in_python_shell`.
- Shell commands use their normal shell environment again.

## 3.0.5 — 2026-04-20

### Fixed
- Shell `python` commands now reuse Faltoochat's Python environment.

## 3.0.4 — 2026-04-18

### Added
- Added `textual-speedups` to improve Textual rendering performance.

### Changed
- Refreshed locked dependencies.

### Fixed
- Review comments now show real file line numbers without slowing diff loading.

## 3.0.3 — 2026-04-18

### Fixed
- Codex OAuth chats now fall back cleanly when older history includes uploaded files that OAuth cannot fetch.
- Review comments now use real file line numbers instead of diff-row positions.
- WhatsApp turn storage and debounce handling are more reliable when messages arrive close together.

## 3.0.2 — 2026-04-18

### Fixed
- Rebuilt the package from the corrected post-rebase source tree so the slash-command Enter fix is included.
- Keeps the Codex OAuth header fix that restores ChatGPT-backed logins.

## 3.0.1 — 2026-04-18

### Fixed
- Updated the Codex OAuth request headers to restore ChatGPT-backed logins.

## 3.0.0 — 2026-04-17

### Changed
- Exact `faltoochat` slash commands now complete the current turn instead of reopening editable text.
- WhatsApp group replies are now controlled by `allow_group_chats`.
- Staging a whole file in Review now moves to the next file tab.

### Removed
- Removed the old `allow_groups` config flag. `allow_group_chats` is now the single control for group-chat replies.
- Removed the `faltoobot allow-group-chats` CLI shortcut.

### Fixed
- WhatsApp group replies now require the bot to be explicitly addressed in the group.
- Saved slash commands and built-in slash commands now share the same composer flow.

## 2.5.0 — 2026-04-15

### Added
- Faltoochat composer and review inputs now support `@` file mentions for faster file targeting.

### Changed
- Review now uses a simpler `Ctrl+D` edit flow that works better with vi-style editing.
- Faltoochat submit handling is more consistent across composer, review, and queued auto-submit paths.

### Fixed
- Review jumps now allow targeting line zero correctly.
- Empty selected lines now stay included in review selections.

## 2.4.1 — 2026-04-11

### Changed
- Review diffs now start with line highlighting enabled, and browser/tool runtime configuration is read more consistently from current config state instead of baked service-script environment exports.

### Fixed
- Review now expands untracked directories into reviewable files instead of trying to diff the directory itself.

## 2.4.0 — 2026-04-11

### Added
- Faltoochat now includes a keybindings command-palette modal and review-page scroll bindings for easier navigation and discoverability.

### Changed
- System prompts are now cached per session, so prompt edits do not invalidate the active conversation mid-session.
- Browser session reuse is more reliable when attaching Faltoochat automation to an existing logged-in browser profile.
- Review comment quoting and selection behavior are more polished, including scrollable long selections and cleaner quoting in the modal.

### Fixed
- Review diff colors now refresh correctly when the app theme changes.
- Switching tabs while a modal is open now keeps focus in the modal instead of unexpectedly returning focus to the composer.

## 2.3.0 — 2026-04-10

### Added
- Review diff now highlights added, removed, staged, and reviewed lines with softer theme-aware colors, and diff wrapping is enabled by default.

### Changed
- `faltoobot update` and `faltoobot configure` now update the user's crontab `PATH`, so cron jobs can find `faltoochat` and `faltoobot` more reliably.
- Browser setup and login flows are now better aligned with real browser sign-in behavior.

### Fixed
- Non-WhatsApp CLI commands no longer fail on fresh macOS installs when `libmagic` is missing.
- WhatsApp replies now include quoted-reply context more cleanly, truncate very long quoted messages, and keep voice-note transcripts in a single pass.

## 2.2.1 — 2026-04-08

### Changed
- Code and WhatsApp prompts now direct long-term memory requests into `AGENTS.md`, and new chat workspaces automatically create an empty `AGENTS.md` file.

### Fixed
- Reverted the experimental memory-skill integration, keeping only the lighter `AGENTS.md`-based memory approach.

## 2.2.0 — 2026-04-08

### Added
- Gemini image-generation support can now be configured from `faltoobot configure`, including a bundled `image-generation` skill with examples for text-to-image, image editing, multi-turn updates, and live-data prompts.

### Changed
- The image-generation skill now uses Gemini `interactions.create(...)`, prints reusable response IDs, and documents how to return the final expanded prompt back to the user.

## 2.1.3 — 2026-04-08

### Fixed
- `faltoobot update` now re-execs itself after `uv tool upgrade`, so a single update run continues with the newly installed version and properly refreshes background services.

## 2.1.2 — 2026-04-08

### Fixed
- WhatsApp media replies now quote the full incoming event when sending images or documents, which fixes media replies breaking with newer `neonize` releases.

## 2.1.1 — 2026-04-08

### Changed
- Refreshed Python and pre-commit dependencies, including newer `ruff`, `ty`, `pytest`, `textual`, `pillow`, and `neonize` releases.

### Fixed
- `faltoobot update` once again prompts for newly required config sections like `[browser]` when they are missing from an older `config.toml`.

## 2.1.0 — 2026-04-08

### Added
- `faltoobot browser` launches a persistent Playwright/Chromium session with a reusable profile, and `faltoobot configure` can install and save a browser binary for it.
- A bundled `browser-use` skill and a `load_image` tool make it easier to automate JS-heavy sites and inspect saved screenshots in the same chat.

### Changed
- WhatsApp replies can now send local images and documents when the assistant emits one-media-per-line markup like `![caption](path/to/file.png)`.

### Fixed
- Codex OAuth replies now preserve raw response output items, which fixes WhatsApp replies and other assistant-text extraction when `response.completed.output` is empty.

## 2.0.3 — 2026-04-07

### Changed
- WhatsApp prompt guidance now asks the bot to share plain links like `[https://example.com]` or `https://example.com`, instead of markdown links that render poorly in chat.

## 2.0.2 — 2026-04-07

### Fixed
- OpenAI Codex OAuth login now works better on remote servers: after finishing the browser flow on your local machine, you can paste the final callback URL back into Faltoobot to complete login.

## 2.0.1 — 2026-04-07

### Changed
- Simplified the bundled `notification-listener` skill frontmatter.

## 2.0.0 — 2026-04-07

### Added
- `faltoobot notify` can now queue notifications into an ongoing chat, and the bundled `notification-listener` skill shows practical cron, sub-agent, and scripting patterns.

### Changed
- Notification queue items now carry a `source`, and WhatsApp notification turns can suppress user-facing replies with `[noreply]`.

### Removed
- `faltoochat --notify-chat-key` and the bundled `scheduled-subagents` skill were removed. Pipe `faltoochat` output into `faltoobot notify` instead.

## 1.6.1 — 2026-04-07

### Fixed
- `faltoochat` now persists and resumes streamed tool calls correctly in ChatGPT/Codex OAuth sessions, so shell-tool turns no longer stop after rendering the tool call in the transcript.

## 1.6.0 — 2026-04-06

### Added
- `faltoochat` now supports one-shot sub-agent runs with `--notify-chat-key`, plus a bundled `scheduled-subagents` skill for background jobs, cron tasks, and delayed follow-ups.
- A lightweight notify queue now lets sub-agents send results back into terminal chat and WhatsApp sessions.

### Changed
- Coding, sub-agent, and WhatsApp built-in prompts are now selected from session type, and prompt templates support a configurable `bot_name`.
- `faltoobot update` and `faltoobot configure` now refresh bundled skills alongside the rest of the local install.

### Fixed
- WhatsApp and terminal chat now share the updated turn/session flow, including notification polling, normalized per-chat locking, and one-shot output handling.

## 1.5.2 — 2026-04-04

### Fixed
- Review now closes files after you stage the whole file.
- Improved input token cache hits when using Codex OAuth. Provide skill names sorted alphabetically. Added `session_id` to requests.

### Changed
- `faltoochat` has a refreshed set of rotating chat placeholders.

## 1.5.1 — 2026-04-02

### Fixed
- Local skill tool tests are now deterministic across environments, and the `load_skill` tool docstring is formatted correctly for tool schema parsing.

## 1.5.0 — 2026-04-02

### Added
- Review mode now has an `add` view you can toggle with `m`, so you can inspect the current file without deleted lines getting in the way.
- Local skills are now loaded from `~/.faltoobot/skills`, `~/.agents/skills`, and `<workspace>/.skills`, and `faltoochat` only exposes the `load_skill` tool when skills are available.

### Changed
- WhatsApp login code now lives in a dedicated login module, which makes the auth flow easier to maintain and test.
- The README now publishes test and coverage badges, and pre-commit enforces the repo coverage threshold.

## 1.4.1 — 2026-04-02

### Fixed
- Chat requests now omit `service_tier` unless fast mode is enabled, which fixes OpenAI Codex OAuth sessions failing against the ChatGPT backend with `Unsupported service_tier: default`.

## 1.4.0 — 2026-04-02

### Added
- `faltoobot login` now starts the OpenAI Codex OAuth flow in your browser, saves the returned auth file, and wires `config.toml` to use it automatically.
- `faltoochat` can now use a ChatGPT/Codex subscription through an explicit `openai.oauth` auth file, so terminal coding sessions no longer require an API key.

### Changed
- OpenAI client setup is now explicit and config-driven: when both `openai.oauth` and `openai.api_key` are set, OAuth takes priority.
- Image attachments keep working in OAuth-backed coding sessions by sending inline image data instead of relying on file uploads.

## 1.3.0 — 2026-04-01

### Added
- The project now includes an Astro-powered website and docs site, with a new Mittals AI landing page and GitHub Pages deployment workflow.
- Queue items in `faltoochat` can now be pulled back into the composer with `Enter`, making it easier to edit and resend queued prompts.
- Review mode can now stage the full current file with `S`, in addition to line-level staging.

### Changed
- Agent prompts are now hard-coded in Python modules and selected automatically by session type, so coding sessions and WhatsApp chats use separate built-in instructions without prompt fields in `config.toml`.
- Review submission snippets now preserve both deleted and added lines with `-` and `+` prefixes.
- WhatsApp auth keeps the important success logs while hiding noisy reconnect and socket-close chatter.

## 1.2.1 — 2026-03-27

### Changed
- Project search in `faltoochat` is much more responsive on large repos, with ripgrep results streamed and capped so broad queries don’t peg the CPU or hang the TUI.
- Review diff navigation is smoother: `[` and `]` now jump between edit blocks, `V` supports linewise selection with `j`/`k`, and `Esc` cleanly exits selection mode.
- Review search bindings in the footer now only show when a search is active, making the footer easier to scan.

## 1.2.0 — 2026-03-27

### Added
- `faltoobot --version` and `faltoochat --version` now print the installed package version directly from the CLI.
- `faltoobot` and `faltoochat` can now search local skill bundles from `~/.faltoobot/skills` and project-local `.faltoobot/skills` folders.
- `faltoochat` now shows slash-command suggestions as you type, with keyboard navigation for quick selection.

### Changed
- Review mode in `faltoochat` is more polished: project search works even when review starts empty, `R` can close tabs that are no longer modified, and review snippets now mark deleted lines with `-`.
- Project search now falls back cleanly when `ripgrep` is not installed, while still using `rg` when available.
- Shell tool calls are easier to skim, with shorter summaries and clearer command rendering.

## 1.1.0 — 2026-03-25

### Added
- `faltoochat` now has a dedicated **Review** workspace for local git changes, with changed-file tabs, syntax-highlighted diffs, file/code search, inline review comments, and one-shot submission of review feedback back into chat.
- Review mode can stage or unstage selected diff lines directly from the terminal, making it easier to curate work before sending follow-up prompts.

### Changed
- `faltoochat` now remembers the selected light or dark theme across launches.
- Stream rendering in terminal chat is more reliable during richer replies, including web-search-heavy responses.

## 1.0.0 — 2026-03-23

### Changed
- `faltoochat` is now the new minimal terminal chat app, with a simpler and faster UI, persistent sessions, shell-tool rendering, and cleaner startup behavior.
- Terminal chat now supports queued follow-up prompts while a reply is still running, including keyboard-driven queue management.
- Image workflows in terminal chat are streamlined, with clipboard paste and local image attachments handled directly in the composer.
- WhatsApp chats now support incoming image messages, including captioned images, image-only prompts, and multi-image albums grouped into one model turn.
- Thinking blocks now show only the visible summary instead of full reasoning detail.

### Added
- Startup now loads recent chat history first and offers a quick `load all` link for older messages.
- Terminal chat has better focus styling, multiline input with `Shift+Enter`, and clearer summaries for common `sed` and `rg` shell calls.
- `faltoobot makemigrations` and a built-in migration runner for future releases.

### Removed
- Legacy terminal chat implementation, `faltoomac`, and older unused agent/store codepaths.

## 0.5.0 — 2026-03-19

### Added
- Native macOS desktop chat app, available via `faltoomac`.

### Changed
- Terminal chat queue and slash-command panels are clearer, with titled bordered sections and more room for command names.
- Queue reordering in terminal chat is now keyboard-only via `Shift+↑` and `Shift+↓`.

## 0.4.0 — 2026-03-17

### Added
- Terminal chat now supports saved prompt slash commands from `~/.faltoobot/prompts/`, plus `Tab` completion for slash command suggestions.

### Changed
- Shell tool calls for common `sed` and `rg` commands are summarized in a more readable way, including commands prefixed with `cd ... &&`.
- README now documents background installs, status checks, and log viewing for the WhatsApp bot service.

### Fixed
- Pasted screenshot paths with shell-escaped spaces are recognized as images again.
- Transcript auto-scroll behavior was reworked so streaming replies follow more reliably without forcing the view down after you scroll up.

## 0.3.0 — 2026-03-17

### Added
- `faltoobot install` now supports both macOS and Linux, and starts the WhatsApp bot in the background.

### Changed
- `faltoobot logs` now colorizes log output so errors and warnings are easier to spot.
- Background installs now run the packaged `faltoobot` entrypoint directly instead of depending on `uv run` from the repo checkout.

## 0.2.4 — 2026-03-17

### Changed
- Thinking blocks now show only bold summary text when the model includes a highlighted summary.

### Fixed
- Shell tool output no longer crashes the chat when a command prints non-UTF-8 bytes.

## 0.2.3 — 2026-03-16

### Fixed
- WhatsApp allowlisting now ignores numeric device suffixes in sender IDs, so follow-up messages from the same contact keep matching `allowed_chats`.

## 0.2.2 — 2026-03-16

### Added
- WhatsApp now shows the bot as typing while it is processing a reply.

## 0.2.1 — 2026-03-16

### Changed
- CLI output now uses Rich for cleaner configuration, status, and path displays.

### Fixed
- WhatsApp allowlisting now also matches phone numbers when WhatsApp includes the country code but your `allowed_chats` entry does not.

## 0.2.0 — 2026-03-16

### Added
- Slash-command autocomplete in terminal chat, with `/` showing available commands and `Esc` dismissing the menu.

### Changed
- Terminal chat now shows your submitted message immediately instead of waiting for the reply stream to begin.
- Default configuration now uses `gpt-5.4` with `thinking = "high"`.
- Auth output now makes successful WhatsApp pairing clearer and points users to the next step.

### Fixed
- WhatsApp allowlisting now matches alternate sender IDs, so allowed phone numbers still work when WhatsApp delivers messages through `@lid` identities.

## 0.1.1 — 2026-03-16

### Added
- OpenAI fast mode in `config.toml`, mapped to priority requests.
- `(fast)` indicator in the chat footer when fast mode is enabled.
- README install and quick-start updates for `uv tool install faltoobot`.

### Changed
- Streamed assistant markdown now commits into normal markdown blocks after the reply finishes.
- Chat UI redraws less often, making queue navigation and general interaction feel more immediate.
- Queue keyboard flow now uses `Tab` to move between the composer and queued messages.
- Queued messages are rendered more compactly with tighter spacing.
- README now explains the WhatsApp account setup and safer `allowed_chats` usage.

### Fixed
- Live replies no longer stay in the unformatted streaming style after completion.
- Auto-scroll now follows new submissions without yanking the user back down after they scroll up.
- Text paste no longer duplicates on `Cmd+V`.
- Very long pasted text no longer crashes path detection with `OSError: [Errno 63] File name too long`.
- `Up` works again for multiline composer editing unless the queue is explicitly selected.

## 0.1.0 — 2026-03-16

### Added
- Initial PyPI release of `faltoobot`.
- WhatsApp bot mode with authentication, run, update, logs, and macOS service commands.
- Terminal chat mode via `faltoobot chat` and `faltoochat`.
- Local session history, queued prompts, tool output rendering, and image paste support.
