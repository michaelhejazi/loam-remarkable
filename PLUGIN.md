---
id: remarkable
name: reMarkable
version: 1.1.2
author: Michael Hejazi
api: 0
kind: [extension]
description: "Connect your reMarkable tablet to Loam: sync highlights and handwriting to your vault, typeset EPUBs, and give your agents full access."
icon: assets/icon.svg
places: [settings.section]
overrides: []
keys:
  - provider: google
    optional: true
    why: Transcribes handwritten margin notes, inserted pages, and synced notebook pages with a vision model
  - provider: openai
    optional: true
    why: Fallback vision transcription for handwriting when no Google Gemini key is saved
server:
  run: .venv/bin/python server/main.py
  memory_max: 8G
touches:
  network:
    - host: webapp-prod.cloud.remarkable.engineering
      why: Exchanges your one-time pairing code for a device token and refreshes short-lived session tokens
    - host: internal.cloud.remarkable.com
      why: Checks your root hash, downloads changed documents and strokes, uploads PDFs and EPUBs, organizes folders and tags, and updates reading place
    - host: generativelanguage.googleapis.com
      why: Transcribes handwritten margin notes, inserted pages, and notebook pages when a Google Gemini key is saved
    - host: api.openai.com
      why: Fallback vision transcription when no Google Gemini key is saved
  record: none
  memory: none
  server: true
contributes:
  plugin.service:
    - interface: remarkable.sync
      version: 2
      mount: /service
  schedule.kind:
    - name: poll
      calendar: "*-*-* *:00/3:15"
      run: .venv/bin/python server/poll.py
      timeout: 300
  settings.entry:
    - key: devices
      label: Your tablets
      note: Comma-separated tablets that books are made for (paper_pro, move, rm2). With two or more, each has its own folder inside Loam. Empty uses the tablet model below.
      default: ""
    - key: text_size_paper_pro
      label: Text size on Paper Pro
      note: Applies to EPUBs sent from now on.
      choices: ["small", "standard", "large"]
      default: "standard"
    - key: text_size_move
      label: Text size on Paper Pro Move
      note: Applies to EPUBs sent from now on.
      choices: ["small", "standard", "large"]
      default: "standard"
    - key: text_size_rm2
      label: Text size on reMarkable 2
      note: Applies to EPUBs sent from now on.
      choices: ["small", "standard", "large"]
      default: "standard"
    - key: device_model
      label: Tablet model
      note: Used only when no tablets are chosen above.
      choices: ["auto", "paper_pro", "move", "rm2"]
      labels:
        auto: "Auto (from cloud)"
        paper_pro: "reMarkable Paper Pro (11.8\")"
        move: "reMarkable Paper Pro Move (7.3\")"
        rm2: "reMarkable 2 (10.3\")"
      default: "auto"
      advanced: true
    - key: sync_enabled
      label: Automatic sync
      note: Checks your reMarkable cloud every 3 minutes by default using its lightweight root hash.
      choices: ["on", "off"]
      default: "on"
      control: switch
    - key: sync_interval
      label: Check interval
      note: How often to check whether anything changed on your reMarkable (timer runs every 3 minutes).
      choices: ["3m", "5m", "15m", "30m"]
      labels:
        3m: "Every 3 minutes"
        5m: "Every 5 minutes"
        15m: "Every 15 minutes"
        30m: "Every 30 minutes"
      default: "3m"
    - key: documents_folder
      label: Documents folder
      note: Vault folder where synced PDF and EPUB annotation notes are written (one Markdown note per document).
      default: "reMarkable/Documents"
    - key: notebooks_folder
      label: Notebooks folder
      note: Vault folder where synced handwritten notebook notes are written (one Markdown note per notebook).
      default: "reMarkable/Notebooks"
    - key: attachments_folder
      label: Ink attachments folder
      note: Vault folder where rendered handwriting crops and inserted-page PNGs are stored.
      default: "Attachments/remarkable"
    - key: sync_loam_tag
      label: Sync items tagged loam
      note: Tag any document, PDF, or notebook with loam on your tablet to sync its notes into your vault.
      choices: ["on", "off"]
      default: "on"
      control: switch
    - key: sync_sent_docs
      label: Track app-sent documents
      note: Automatically pull highlights, handwriting, inserted pages, page tags, and reading place for documents sent via the remarkable.sync service.
      choices: ["on", "off"]
      default: "on"
      control: switch
    - key: auto_move_finished
      label: Move finished documents
      note: Allow connected plugins to move completed documents into their finished folder on your tablet.
      choices: ["on", "off"]
      default: "on"
      control: switch
    - key: write_place
      label: Update tablet reading place
      note: Allow tools and connected plugins to update cPages.lastOpened so your tablet opens on the latest page.
      choices: ["on", "off"]
      default: "on"
      control: switch
    - key: place_mode
      label: Reading place mode
      note: Write cPages.lastOpened to the device, or fall back to reporting Pick up at p. N.
      choices: ["auto", "write", "fallback"]
      labels:
        auto: "Write to device (fall back if needed)"
        write: "Always write to device"
        fallback: "Fallback only (Pick up at p. N)"
      default: "auto"
      advanced: true
    - key: transcribe_handwriting
      label: Transcribe handwriting
      note: Send cropped margin handwriting and inserted or notebook pages to your vision model; uncertain words are flagged for review.
      choices: ["on", "off"]
      default: "on"
      control: switch
    - key: sync_folders
      label: Synced folders
      note: Comma-separated reMarkable folder IDs or paths opted into automatic vault sync.
      default: ""
      advanced: true
    - key: sync_items
      label: Synced items
      note: Comma-separated reMarkable document IDs opted into automatic vault sync.
      default: ""
      advanced: true
  agent.tool:
    - name: remarkable
      run: python3 tools/remarkable_mcp.py
      lanes: [persona, engineer]
  agent.prompt:
    - lanes: [persona, engineer]
      file: prompt.md
---

Connect your reMarkable tablet directly to Loam. Browse, search, and read anything on your device, upload vault PDFs and EPUBs (with book-quality Typst typesetting sized for your tablet), export annotated PDFs or Markdown, sync chosen documents and notebooks into your vault as Markdown notes, and give your agents full access with a delete safety guard.

## What you can do

- **Pair once with a one-time code:** Open [my.remarkable.com/device/desktop/connect](https://my.remarkable.com/device/desktop/connect), copy the 8-character code, and paste it in **Settings › Plugins › reMarkable**. Your device token stays in private local storage (`0600`) and is never printed or synced to git.
- **Standalone EPUB typesetting:** EPUBs are typeset with bundled Typst (`Libertinus Serif`, cover image, nested PDF bookmarks, internal links, tables, block quotes, and an exact paragraph map built directly from the EPUB) set for the exact screen of reMarkable Paper Pro (11.8"), Paper Pro Move (7.3") or reMarkable 2 (10.3"), in one of three text sizes. PDFs go over untouched.
- **More than one tablet:** Choose your tablets in Settings. A document can be on one or several, each with pages set for its own screen, in its own folder inside `Loam`. Turning a page on one moves the others to the same place, and marks from all of them come back together.
- **Opt-in vault sync:** Nothing on your tablet enters your vault until you tag it `loam` on the device or switch on its folder or item in Settings. Choose your own vault folders for documents, notebooks, and ink images. Deleting something on your tablet never deletes your vault notes.
- **Full agent access:** Every persona can list, search, read (exact highlight text with colors, typed text, transcribed handwriting, PDF text, rendered page images), extract all annotations from long documents, export annotated PDFs/PNGs/Markdown/originals, upload from your vault, organize folders, rename, move (including restoring from Trash), tag, star, and jump pages. Deleting anything an agent did not put on the tablet waits for the owner's direct yes.
- **Open peer service (`remarkable.sync` v2):** Other Loam plugins can send files (with optional paragraph/sentence anchor maps), pull annotations and reading place changes, push reading place, move documents, and remove files they sent — all over loopback.

---

## Technical details

- **Direct thin cloud client:** Speaks reMarkable's unofficial sync v3/v4 content-addressed protocol directly (`webapp-prod.cloud.remarkable.engineering` for token exchange/refresh; `internal.cloud.remarkable.com` for `/sync/v4/root`, `/sync/v3/root`, and `/sync/v3/files/<sha256>` with Castagnoli CRC32C headers and generation CAS retries). No `rmapi` binary dependency. Because reMarkable's cloud API is unofficial, protocol changes from reMarkable can pause syncing until updated.
- **Private token storage:** The device token and short-lived user JWT live exclusively in `$LOAM_PLUGIN_PRIVATE/auth.json` (`0600` inside a `0700` directory) and are redacted from all logs, responses, and tool output.
- **Typesetting & memory safety:** Uses a system `typst` binary if present, or the `typst` Python package declared in `pyproject.toml` / `uv.lock` (bundling `Libertinus Serif` and `DejaVu Sans Mono`). Runs each Typst compile/query inside its own transient systemd user scope so an out-of-memory kill on a huge table-heavy EPUB never crashes the sync server and instead returns a plain per-document "too large for this server" error. On smaller hosts (≤ 5 GiB RAM), the scope cap scales down automatically to keep the server responsive.
- **Strokes & highlights:** Parses `.rm` v6 binary files with `rmscene` (including Paper Pro RGBA highlighter colors, `SceneInfo.paper_size`, `GlyphRange` exact text highlights, `Line` strokes, and `TextDocument` typed text). Margin strokes are clustered spatially, rendered at 2× supersampling into your configured ink folder, and optionally transcribed with Google Gemini (or OpenAI fallback) with uncertainty flagging (`needs_review`).
- **Reading place (`cPages.lastOpened`):** Updates `cPages.lastOpened` using a strictly newer CRDT timestamp alongside `.metadata` `lastOpened`/`lastOpenedPage`, preserving unknown `.content` keys losslessly. Includes `remarkable_test_place` to verify live device uptake.
- **Agents & CLI:** Exposes lightweight pure-stdlib MCP tools (`remarkable_*`) on `persona` and `engineer` lanes, plus `loam remarkable ...` CLI.
