Use the `remarkable` tools to inspect and manage the owner's reMarkable tablets (sync rules gate automatic vault notes only; agents can read everything on the device):
- `remarkable_status`: pairing state, model, vault folders, Typst/vision status, sync health, and `lastOpened` check.
- `remarkable_list` / `remarkable_search`: browse folders and search documents or notebooks by name, path, tag, or format.
- `remarkable_read`: open any document or notebook (highlights with color, typed text, transcribed handwriting, page tags, optional `include_text` / `only_annotated`, and PNG page paths).
- `remarkable_annotations`: extract all annotations across an entire document of any length in one call.
- `remarkable_export`: export as annotated `pdf`, rendered `png` pages, `markdown` note, or `original` PDF/EPUB.
- `remarkable_upload`: send a vault-relative or absolute `.pdf`/`.epub` (EPUBs typeset for `device`: `paper_pro`, `move` or `rm2`, default the first in `devices`; `typeset: false` for raw EPUB; `sync_to_vault: true` for automatic notes).
- `remarkable_mkdir`, `remarkable_rename`, `remarkable_move` (also restores from Trash), `remarkable_tag` (doc/page tags and `starred`), `remarkable_set_page`, `remarkable_sync` (full sync or one `doc` to the vault), and `remarkable_test_place` (verify `cPages.lastOpened` or toggle fallback mode).
- `remarkable_delete`: moves to Trash (`permanent: true` removes from index). **Deleting anything you did not put on the tablet waits for the owner's direct yes** (`owner_approved: true`).
- Never print or expose any reMarkable token. Update settings on request via `settings` (`plugin.remarkable.*`: `devices`, `text_size_<device>`, `sync_enabled`, `sync_interval`, `documents_folder`, `notebooks_folder`, `attachments_folder`, `sync_loam_tag`, `sync_sent_docs`, `auto_move_finished`, `write_place`, `place_mode`, `transcribe_handwriting`, `sync_folders`, `sync_items`). CLI fallback: `loam remarkable <subcommand>`.
