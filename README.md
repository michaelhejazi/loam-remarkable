# reMarkable

<!-- loam:hero -->
**Connect your reMarkable tablet to Loam: sync highlights and handwriting to your vault, typeset EPUBs, and give your agents full access.**
<!-- /loam:hero -->

A standalone plugin for [Loam](https://github.com/loamhq/loam). Pair your tablet once with an eight-character code, sync chosen documents and notebooks into your vault as clean Markdown notes with cropped handwriting images, upload vault PDFs and EPUBs typeset for your exact screen, and let your agents browse, read, search, export, and organize everything on the device under a strict delete guard.

<!-- loam:gallery -->
![Pair your reMarkable once with an eight-character code](assets/shots/remarkable-setup-light.webp)
*Pair once with a one-time code from my.remarkable.com — no third-party CLI bridge needed.*

![Choose your vault folders, device model, and sync interval](assets/shots/remarkable-settings-light.webp)
*Choose where synced documents, handwritten notebooks, and ink images live in your vault.*

![Unpaired setup screen in dark mode](assets/shots/remarkable-setup-dark.webp)
*Adapts to light and dark mode on desktop and phone.*
<!-- /loam:gallery -->

## Who it is for

Anyone who reads PDFs, books, essays, or keeps handwritten notebooks on a reMarkable tablet (**reMarkable Paper Pro** or **reMarkable 2**) and wants:

- Highlights, typed notes, and handwritten margin marks pulled into plain vault Markdown files.
- Vault EPUBs typeset cleanly for e-ink (exact screen size, `Libertinus Serif`, cover image, bookmarks, internal links, tables, block quotes, and an exact paragraph-to-page map) without needing any other plugin.
- Agents that can inspect, search, read, annotate-extract, export, upload, organize, tag, star, and jump pages across the tablet — while refusing to delete anything they did not upload unless you explicitly say yes.

## What you can do

- **Opt-in vault sync.** Nothing on your tablet enters your vault automatically. Tag an item `loam` on your tablet, or toggle a folder or document on in **Settings › Plugins › reMarkable**. Each synced document or notebook produces one Markdown note with exact `GlyphRange` highlights (preserving Paper Pro highlighter colors), typed text, page tags, rendered handwriting crops, and optional vision transcriptions. Deleting an item on your tablet never deletes its vault note.
- **Choose your own vault folders.** Fresh installs default to `reMarkable/Documents`, `reMarkable/Notebooks`, and `Attachments/remarkable`. Folders are never created until you actually sync something, and you can pick any non-system vault folder at any time in Settings.
- **Standalone EPUB typesetting.** Upload any `.epub` (or untouched `.pdf`) from your vault via an agent, CLI, or peer plugin. EPUBs build their own paragraph and sentence map directly from the archive and compile via bundled Typst sized for your detected tablet.
- **Background polling every 3 minutes.** Checks reMarkable's lightweight root hash on a 3-minute timer (configurable to 3, 5, 15, or 30 minutes) and downloads only blobs whose SHA-256 hash changed.
- **Export anything.** Export any tablet document or notebook as an annotated PDF (with highlights and ink rendered at vector/2× quality), page PNGs, Markdown notes, or the original PDF/EPUB archive.
- **Open peer service (`remarkable.sync` v2).** Other Loam plugins can optionally send files (with custom paragraph/sentence anchor maps), pull annotation and reading-place updates, push reading place, move finished items, and remove documents they uploaded — all over loopback.

## Install from a link

In **Settings › Plugins › Install from a link**, paste this repository's tagged release URL:

```text
https://github.com/michaelhejazi/loam-remarkable
```

Then turn the plugin on and open **Settings › Plugins › reMarkable**.

## How to pair

1. Visit [my.remarkable.com/device/desktop/connect](https://my.remarkable.com/device/desktop/connect) while signed in to your reMarkable account and copy the **8-character one-time code**.
2. Paste the code in **Settings › Plugins › reMarkable** and press **Pair device**.
3. Your device token and short-lived session JWT are saved locally in private storage (`$LOAM_PLUGIN_PRIVATE/auth.json`, mode `0600` inside a `0700` directory). They are never committed to git, returned by any endpoint, or printed in logs.

> **Unofficial cloud API caveat:** reMarkable does not publish a supported public third-party cloud API. This plugin implements reMarkable's sync v3/v4 content-addressed protocol directly (`Castagnoli CRC32C` headers and generation compare-and-swap retries). If reMarkable changes its cloud protocol, sync will pause safely with a clear status message until the plugin is updated. Unlinking or changing accounts never deletes files on your tablet or notes in your vault.

## Keys

**No API key is required** to pair, browse, search, read exact highlights and typed text, typeset and upload EPUBs/PDFs, organize folders/tags, export annotated PDFs/PNGs/Markdown, or save cropped handwriting images into your vault.

An **optional** Google Gemini or OpenAI key of your own, saved in **Settings › Connections › API keys**, turns on transcription of handwritten margin notes, inserted pages, and notebook pages. Google is used when both are saved. Uncertain words are flagged for you to review.

Turn off **Transcribe handwriting** in Settings at any time to keep ink images purely local with zero calls to Google or OpenAI.

## What leaves your server (every contacted host)

Every outbound host matches `touches.network` in [PLUGIN.md](PLUGIN.md):

- **`webapp-prod.cloud.remarkable.engineering`** — Exchanges your one-time pairing code for a device token and refreshes short-lived session JWTs.
- **`internal.cloud.remarkable.com`** — Checks your account root hash, downloads changed document metadata and `.rm` v6 stroke blobs, uploads PDFs/EPUBs you send, creates/renames/moves folders and tags, and updates `cPages.lastOpened` reading place.
- **`generativelanguage.googleapis.com`** *(optional)* — Receives cropped PNG images of handwritten margin notes, inserted pages, or notebook pages when a Google key is saved and **Transcribe handwriting** is on. For a note written in a book Loam sent to the tablet, it also receives up to 700 characters of the book paragraph beside the note, so names and terms are read correctly.
- **`api.openai.com`** *(optional)* — The same handwriting crops and book-paragraph context, used only as a fallback when no Google key is saved and **Transcribe handwriting** is on.

## Agent tools (`remarkable_*`)

Available on both `persona` and `engineer` lanes (`tools/remarkable_mcp.py`), plus matching CLI commands (`./loam-remarkable <subcommand>`):

| Tool | Purpose |
| --- | --- |
| `remarkable_status` | Pairing state, detected device model, configured vault folders, document counts, Typst and vision status, last sync time, pause state |
| `remarkable_list` | List folders and documents at any path (optional recursive listing or Trash view) |
| `remarkable_search` | Search documents and folders by name, path, tag, page tag, type, or starred status |
| `remarkable_read` | Read a document or notebook: highlights with colors, typed text, transcribed handwriting, optional underlying PDF text (`include_text`), `only_annotated` filter, and rendered page images |
| `remarkable_annotations` | Return every highlight, typed note, margin note, inserted page, and page tag across a whole document without fetching full page text |
| `remarkable_export` | Export a document or notebook into your vault or private path as `pdf` (annotated), `png` (rendered pages), `markdown` (notes), or `original` (source file) |
| `remarkable_upload` | Upload a `.pdf` or `.epub` (vault-relative or local path) into a tablet folder; auto-typesets EPUBs for `device` unless `typeset: false`, with optional `sync_to_vault` |
| `remarkable_mkdir` | Create a folder (and missing parent folders) on the tablet |
| `remarkable_rename` | Rename a document or folder |
| `remarkable_move` | Move a document or folder to another folder — including restoring an item from Trash |
| `remarkable_tag` | Add or remove document tags, add/remove per-page tags, or star/unstar (`pinned`) an item |
| `remarkable_set_page` | Jump a document's reading place (`cPages.lastOpened`) to a specific page |
| `remarkable_sync` | Run an incremental or forced sync right now, optionally syncing a single document to the vault |
| `remarkable_test_place` | Verify whether the live tablet honors cloud `cPages.lastOpened` reading-place writes |
| `remarkable_delete` | Move a document/folder to Trash (or permanently remove one created by Loam). **Safety guard:** items not created by Loam are refused unless `owner_approved: true` after the owner explicitly approves |

### CLI quick reference

```bash
./loam-remarkable status
./loam-remarkable list / --recursive
./loam-remarkable search "field notes"
./loam-remarkable annotations <doc-id>
./loam-remarkable export <doc-id> --format pdf --out Exports/annotated.pdf
./loam-remarkable prepare Books/sample.epub   # local dry-run typeset, no cloud call
./loam-remarkable upload Books/sample.epub --folder /Reading --sync-to-vault
./loam-remarkable sync
```

## System dependencies & memory behavior

- **`uv` (Python environment):** Loam creates `.venv` automatically using `pyproject.toml` and `uv.lock` (`uv sync --frozen --no-dev`). Core libraries include `pymupdf`, `pillow`, `rmscene`, `beautifulsoup4`, `lxml`, and `typst`.
- **Typst (bundled, no system install required):** `pyproject.toml` pins the `typst` Python wheel (`>=0.14.0,<0.15`), which ships prebuilt manylinux wheels and embeds `Libertinus Serif` and `DejaVu Sans Mono`. If a system `typst` binary is on `PATH`, the plugin uses it; otherwise it seamlessly uses the bundled Python package (`server/typst_worker.py`). If neither is available, PDF uploads and sync keep working and EPUB typesetting returns a clear HTTP 503 message.
- **Small-server memory safety:** Typst can spike to ~6 GB on unusually large, table-heavy EPUBs. Every Typst compile and query runs in its own transient `systemd-run --user --scope` subprocess so an out-of-memory kill **never crashes the plugin server** — instead it returns HTTP 413 with a plain per-document message: *"This EPUB is too large to typeset on this server."* On hosts with ≤ 5 GiB RAM (such as a 4 GB server), the scope automatically scales down (`MemoryMax` ≈ 50% of RAM, `MemorySwapMax` = 256M) so oversized EPUBs fail fast without thrashing swap; on ≥ 6 GiB servers it honors the manifest `memory_max: 8G`.

## For plugin builders (`remarkable.sync` v2)

When this plugin is running, Loam advertises `remarkable.sync` **version 2** over loopback at `/service`. Any plugin can register as a consumer without `remarkable` knowing anything about it:

- `GET /service/status` — service version (`2`), pairing state, device model, `revision`, pause state, and Typst availability.
- `POST /service/consumers/register` — register a `consumer` ID, optional loopback `callback_url` for push wakeups, and optional `claim_external_ids` for migrating existing records.
- **More than one tablet:** `status.devices` lists the owner's tablets (`id`, `name`, `short_name`, `text_size`). `send`, `place`, `move`, `remove` and `sync` take an optional `device`; each tablet's copy is its own document in the list, told apart by `device_model`. Without `device`, `send` uses the first tablet and the others act on every copy. `folder` and `finished_folder` stay plain (`Loam`, `Loam/Finished`); the plugin adds the tablet's own folder. `send` also takes `place: {para_id, updated_at}` to open at.
- `POST /service/documents/prepare` — dry-run typeset an EPUB or map a PDF with an optional `anchor_map`.
- `POST /service/documents/send` — send a file into a tablet folder (optionally async with an `anchor_map` of paragraph/sentence IDs so returned highlights map straight back to the caller's anchors).
- `GET /service/documents?consumer=<id>` & `GET /service/documents/<external_id>?consumer=<id>` — pull managed document status, reading `place`, `annotations_revision`, and extracted `annotations` (each carrying a stable `external_id` for idempotent deduplication). The tablet saves one piece per printed line; with an `anchor_map`, pieces that run on are returned as one highlight under the first piece's `external_id`, with the others in `joined_ids`.
- `POST /service/documents/<external_id>/anchors` — attach or update an `anchor_map` for a tracked document.
- `POST /service/documents/<external_id>/place` — push a new reading place (`page` or `para_id`).
- `POST /service/documents/<external_id>/move` — move a tracked document (e.g., to a finished folder).
- `POST /service/documents/<external_id>/remove` — move a plugin-sent document to Trash.

## Running tests

```bash
.venv/bin/python -m unittest discover -s tests -p 'test_*.py' -v
```

Two tests parse real `.rm` stroke files from [rmscene](https://github.com/ricklupton/rmscene)'s own test data, which is binary and so not shipped here. Clone rmscene and set `RMSCENE_FIXTURES=<rmscene>/tests/data` to run them; without it they are skipped.

## Made by

Michael Hejazi. Under the MIT license ([LICENSE](LICENSE)).
