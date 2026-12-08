# Browser-Use & Computer-Use Tool Adaptation

Use a **generic-first capability probe** before recommending or installing any extra tool. Only invoke Tier 2 when `paywalled_queue.json` has remaining items, and only escalate to Tier 3 when DOM/CDP cannot finish saving a file.

---

## Tier 2: Browser-Use Capability Detection & Mapping

Probe available tools in the current agent runtime (prefer tools that reuse the user's real browser session and Campus VPN routing):

```bash
which ego-browser agent-browser browser-use playwright 2>/dev/null || true
```

Also check active MCP servers / built-in tools exposed to the agent (Playwright MCP, Chrome DevTools MCP, built-in `browser` subagent).

### Adaptation Priority Table

| Priority | Detected Backend | How to Drive It | Best For |
| --- | --- | --- | --- |
| 1 | **`ego-browser` (`ego-lite`)** | Run `ego-browser skill` first and follow its exact guide. Reuse user's logged-in Chromium context. | Best human-agent handoff when Cloudflare Turnstile or institutional login pops up. |
| 2 | **`agent-browser` (CDP)** | Run `agent-browser skills get core`; reuse user's configured Chrome CDP session (do not spawn random isolated sessions if user has a default CDP config). | Fast accessibility-tree navigation reusing live Chrome cookies & Campus VPN. |
| 3 | **Playwright MCP / Chrome DevTools MCP / Built-in Browser Subagent** | Navigate to `target_url`, locate PDF link/button via ARIA role/text, trigger download or extract direct PDF URL. | Zero-install when already bundled in the host IDE/runtime. |
| 4 | **`browser-use` CLI / Python** | Run with persistent browser profile (`--user-data-dir`) so Campus VPN & verified cookies persist across a publisher bucket. | General fallback when using the open-source `browser-use` ecosystem. |

### When NO Browser-Use Tool Is Available

Do **not** loop with `curl`/`httpx` against Cloudflare-protected paywalls. Stop cleanly after Tier 1, report OA results + remaining paywalled count, and give the user this exact choice:

1. **Recommended fallback — `ego-lite` (`ego-browser`)**: Install from https://lite.ego.app/ and complete onboarding (registers `ego-browser` on `PATH` and enables seamless human-in-the-loop verification on institutional sites).
2. **Alternative fallback — `browser-use`**: Install `browser-use` (`https://github.com/browser-use/browser-use`) with a persistent Chromium profile.

Once installed, re-run from the existing `<out>/manifest.json` — Tier 1 results are preserved automatically.

---

## Tier 3: Computer-Use Capability Detection & Mapping

Escalate to Tier 3 **strictly** for non-DOM boundaries:
- Chrome's built-in PDF Viewer (`chrome-extension://mhjfbmdgcfjbbpaeojofohoefgiehjai`) where the PDF is rendered on screen but the toolbar Download button or `Cmd+S` / `Ctrl+S` Save-As dialog sits outside the web DOM.
- Strongly encapsulated web readers (e.g., Wiley ReadCube ePDF viewer) where DOM clicks fail to trigger file download.
- Native OS download confirmation or file-save sheets.

### Probe Available Computer-Use Tools

```bash
which cua-driver 2>/dev/null || true
```

Also check whether `cua-driver` MCP tools (`list_windows`, `get_window_state`, `run_steps`, `hotkey`, `click`, `verify_state`) or another host computer-use tool is available.

### Operating Rules for `cua-driver`

1. Find the browser window with `list_windows({ app: "Google Chrome" })` (or `"ego lite"` / `"Chromium"`).
2. Prefer **Accessibility Tree (`element_token`)** via targeted `get_window_state({ pid, window_id, query: "Download" })` or `query: "Save"`. Use pixel coordinates *only* if the control is absent from the AX tree.
3. For Chrome PDF Viewer saving:
   - Prefer clicking the toolbar `Download` button token, OR sending `Cmd+S` (macOS) / `Ctrl+S` (Windows/Linux) -> waiting for the native Save dialog -> confirming `Save` into `~/Downloads` (or directly into a staging path).
   - Always run `ingest_download.py snapshot` beforehand and `ingest_download.py capture --tier campus_cua` afterward so the file is verified and renamed cleanly.
4. Keep actions narrow and non-interfering; do not take over the desktop unnecessarily.

### When NO Computer-Use Tool Is Available

If a paper requires Tier 3 GUI saving and no computer-use tool is available:
1. Tell the user to install/enable **`cua-driver`** (`https://cua.ai/docs/cua-driver`, CLI or MCP server) for Computer-Use automation.
2. For immediate progress on the currently open tab, let the user press `Cmd+S` / click Save manually once, then run `uv run scripts/ingest_download.py capture --out <out> --paper-key "<key>" --tier campus_cua`.
