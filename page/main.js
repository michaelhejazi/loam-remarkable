// reMarkable plugin settings & folder-mirror section in Settings › Plugins › reMarkable.
// Uses Loam's own semantic design tokens and writes every preference through /x/remarkable/settings
// (which updates Loam's `plugin.remarkable.<key>` values.json so agents and this page stay in sync).

const BASE = '/x/remarkable/'
const CONNECT_URL = 'https://my.remarkable.com/device/desktop/connect'
const POLL_MS = 2500
const STALE_MS = 30000

const TABLETS = [
  { id: 'paper_pro', name: 'Paper Pro', sub: '11.8″ color' },
  { id: 'move', name: 'Paper Pro Move', sub: '7.3″ color' },
  { id: 'rm2', name: 'reMarkable 2', sub: '10.3″' },
]

const TEXT_SIZES = [
  ['small', 'Small text'],
  ['standard', 'Standard text'],
  ['large', 'Large text'],
]

const INTERVAL_CHOICES = [
  ['3m', 'Every 3 minutes'],
  ['5m', 'Every 5 minutes'],
  ['15m', 'Every 15 minutes'],
  ['30m', 'Every 30 minutes'],
]

const PLACE_MODE_CHOICES = [
  ['auto', 'Write to device (fall back if unverified)'],
  ['write', 'Always write to device'],
  ['fallback', 'Fallback only (“Pick up at p. N”)'],
]

const SYNC_REASON_LABELS = {
  managed: 'App-tracked',
  tag: 'Tagged loam',
  folder: 'Folder sync',
  item: 'Synced',
  off: 'Off',
}

const FOLDER_FIELDS = [
  {
    key: 'documents_folder',
    label: 'Documents folder',
    sub: 'One Markdown note per synced PDF or EPUB.',
    placeholder: 'reMarkable/Documents',
  },
  {
    key: 'notebooks_folder',
    label: 'Notebooks folder',
    sub: 'One Markdown note per synced handwritten notebook.',
    placeholder: 'reMarkable/Notebooks',
  },
  {
    key: 'attachments_folder',
    label: 'Ink attachments folder',
    sub: 'Rendered handwriting crops and inserted-page images.',
    placeholder: 'Attachments/remarkable',
  },
]

export function activate(loam) {
  const { h, icon } = loam.ui
  const host = loam.ui.host
  loam.ui.styles?.add?.('page/style.css')

  const st = {
    status: null,
    tree: null,
    vaultFolders: [],
    vaultFoldersLoaded: false,
    folderDraft: null,
    folderNotice: null,
    error: '',
    loading: false,
    treeLoading: false,
    at: 0,
    code: '',
    pairing: false,
    pairNotice: null,
    rePairOpen: false,
    unpairConfirm: false,
    busy: {},
    expanded: new Set(),
    advancedOpen: false,
  }
  let disposed = false
  let timer = null

  const redraw = () => { if (!disposed) host?.schedule?.() }

  async function call(method, path, body) {
    const res = await fetch(BASE + path, {
      method,
      credentials: 'same-origin',
      headers: body ? { 'content-type': 'application/json' } : {},
      body: body ? JSON.stringify(body) : undefined,
    })
    let out = null
    try { out = await res.json() } catch { out = null }
    if (!res.ok || !out) {
      throw new Error(out?.error || (res.status === 502 ? 'reMarkable plugin is starting. Try again in a moment.' : `The plugin answered ${res.status}.`))
    }
    if (out.status) takeStatus(out.status)
    return out
  }

  function syncFolderDraft(status, force = false) {
    const cur = {
      documents_folder: status?.settings?.documents_folder || 'reMarkable/Documents',
      notebooks_folder: status?.settings?.notebooks_folder || 'reMarkable/Notebooks',
      attachments_folder: status?.settings?.attachments_folder || 'Attachments/remarkable',
    }
    if (force || !st.folderDraft) {
      st.folderDraft = cur
    }
  }

  function takeStatus(status) {
    st.status = status
    st.at = Date.now()
    st.error = ''
    syncFolderDraft(status, false)
    schedulePoll()
  }

  function schedulePoll() {
    clearTimeout(timer)
    if (st.status?.syncing && !disposed) {
      timer = setTimeout(() => refresh({ withTree: true }), POLL_MS)
    }
  }

  async function loadVaultFolders() {
    if (st.vaultFoldersLoaded) return
    st.vaultFoldersLoaded = true
    try {
      const out = await call('GET', 'folders')
      if (Array.isArray(out.folders)) {
        st.vaultFolders = out.folders.map(f => f.path).filter(Boolean)
        redraw()
      }
    } catch {
      st.vaultFoldersLoaded = false
    }
  }

  async function refresh({ withTree = false } = {}) {
    if (st.loading) return
    st.loading = true
    try {
      const s = await call('GET', 'status')
      takeStatus(s)
      loadVaultFolders()
      if (s.paired && (withTree || !st.tree)) {
        await loadTree(false)
      } else if (!s.paired) {
        st.tree = { paired: false, nodes: [] }
      }
    } catch (e) {
      st.error = e.message
    } finally {
      st.loading = false
      redraw()
    }
  }

  async function loadTree(forceRefresh = false) {
    if (st.treeLoading) return
    st.treeLoading = true
    redraw()
    try {
      const out = await call('GET', forceRefresh ? 'tree?refresh=1' : 'tree')
      st.tree = out
      if (st.expanded.size === 0 && Array.isArray(out.nodes)) {
        for (const n of out.nodes) {
          if (n.type === 'folder') st.expanded.add(n.id)
        }
      }
    } catch (e) {
      st.error = e.message
    } finally {
      st.treeLoading = false
      redraw()
    }
  }

  async function saveSetting(key, value) {
    if (st.busy[key]) return
    st.busy[key] = true
    st.error = ''
    redraw()
    try {
      await call('POST', 'settings', { values: { [key]: value } })
      if (st.status?.paired && ['sync_sent_docs', 'sync_loam_tag'].includes(key)) {
        await loadTree(false)
      }
    } catch (e) {
      st.error = e.message
    } finally {
      st.busy[key] = false
      redraw()
    }
  }

  async function saveFolders(e) {
    e?.preventDefault?.()
    if (st.busy.folders || !st.status || !st.folderDraft) return
    const patch = {}
    for (const f of FOLDER_FIELDS) {
      const locked = Boolean(st.status.folders?.[f.key]?.from_env)
      if (locked) continue
      const next = (st.folderDraft[f.key] || '').trim()
      const cur = st.status.settings?.[f.key] || ''
      if (next !== cur) patch[f.key] = next
    }
    if (!Object.keys(patch).length) return
    st.busy.folders = true
    st.folderNotice = null
    st.error = ''
    redraw()
    try {
      const out = await call('POST', 'settings', { values: patch })
      syncFolderDraft(out.status || st.status, true)
      st.folderNotice = { ok: true, text: 'Saved. Folders are created automatically when the first note syncs.' }
    } catch (err) {
      st.folderNotice = { ok: false, text: err.message }
    } finally {
      st.busy.folders = false
      redraw()
    }
  }

  async function submitPair(e) {
    e?.preventDefault?.()
    const code = (st.code || '').replace(/\s+/g, '')
    if (code.length < 6) {
      st.pairNotice = { ok: false, text: 'Paste the 8-character code from my.remarkable.com first.' }
      redraw()
      return
    }
    st.pairing = true
    st.pairNotice = null
    st.error = ''
    redraw()
    try {
      await call('POST', 'pair', { code })
      st.code = ''
      st.rePairOpen = false
      st.pairNotice = { ok: true, text: 'Paired. Reading your reMarkable library…' }
      await loadTree(true)
    } catch (err) {
      st.pairNotice = { ok: false, text: err.message }
    } finally {
      st.pairing = false
      redraw()
    }
  }

  async function doUnpair() {
    st.busy.unpair = true
    st.error = ''
    redraw()
    try {
      await call('POST', 'unpair', {})
      st.unpairConfirm = false
      st.rePairOpen = false
      st.tree = { paired: false, nodes: [] }
      st.pairNotice = { ok: true, text: 'Disconnected. Your vault notes and device files were kept.' }
    } catch (e) {
      st.error = e.message
    } finally {
      st.busy.unpair = false
      redraw()
    }
  }

  async function triggerSync() {
    if (st.busy.sync) return
    st.busy.sync = true
    st.error = ''
    redraw()
    try {
      await call('POST', 'sync', { force: true })
      setTimeout(() => refresh({ withTree: true }), 1200)
    } catch (e) {
      st.error = e.message
    } finally {
      st.busy.sync = false
      redraw()
    }
  }

  async function toggleNode(node, enabled) {
    const key = `node:${node.id}`
    if (st.busy[key]) return
    st.busy[key] = true
    st.error = ''
    redraw()
    try {
      const out = await call('POST', 'tree/toggle', { id: node.id, kind: node.type === 'folder' ? 'folder' : 'item', sync: enabled })
      if (out.tree) st.tree = out.tree
    } catch (e) {
      st.error = e.message
    } finally {
      st.busy[key] = false
      redraw()
    }
  }

  function openApiKeys(e) {
    if (typeof host?.goSettings === 'function') {
      e.preventDefault()
      host.goSettings('api-keys')
    }
  }

  const glyph = (name, size = 16) => (icon[name] ?? icon.folder ?? (() => null))(size)
  const fmtWhen = iso => {
    if (!iso) return ''
    const d = new Date(iso)
    return isNaN(d) ? iso : d.toLocaleString([], { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' })
  }
  const fmtPausedDuration = iso => {
    if (!iso) return ''
    const d = new Date(iso)
    if (isNaN(d)) return `since ${iso}`
    const secs = Math.max(0, Math.floor((Date.now() - d.getTime()) / 1000))
    if (secs < 60) return 'just now'
    const mins = Math.floor(secs / 60)
    if (mins < 60) return `for ${mins} min`
    const hrs = Math.floor(mins / 60)
    if (hrs < 48) return `for ${hrs} ${hrs === 1 ? 'hour' : 'hours'}`
    return `since ${fmtWhen(iso)}`
  }

  function hero(s) {
    const level = !s.paired ? 'wait' : s.paused_since ? 'fail' : 'ok'
    const headline = !s.paired
      ? 'Connect your reMarkable'
      : s.paused_since
        ? `reMarkable sync paused ${fmtPausedDuration(s.paused_since)}`
        : `Connected · ${(s.devices || []).map(d => d.short_name).join(' and ') || 'reMarkable'}`

    let sub = ''
    if (!s.paired) {
      sub = 'Link your tablet so Loam can sync chosen annotations and notebooks into your vault, typeset EPUBs to fit your screen, and give your agents full access to read, upload, export, and organize your library.'
    } else if (s.paused_since) {
      sub = s.paused_reason || 'Check your connection or pair again below. Existing vault notes remain untouched.'
    } else if (s.last_sync_at) {
      const bits = [`Last synced ${fmtWhen(s.last_sync_at)}`]
      const docsOnTablet = Number(s.tree_docs_count || 0)
      if (docsOnTablet > 0) bits.push(`${docsOnTablet} ${docsOnTablet === 1 ? 'item' : 'items'} on tablet`)
      const managedCount = Number(s.managed_docs_count || 0)
      if (managedCount > 0) bits.push(`${managedCount} app-tracked`)
      const vaultCount = Number(s.synced_docs_count || 0)
      if (vaultCount > 0) bits.push(`${vaultCount} in vault`)
      sub = bits.join(' · ')
    } else {
      sub = 'Paired and ready to sync.'
    }

    return h('div', { class: `rm-hero rm-hero-${level}` },
      h('span', { class: `rm-orb${s.syncing ? ' rm-moving' : ''}`, 'aria-hidden': 'true' }, h('span')),
      h('div', { class: 'rm-hero-copy' },
        h('p', { class: 'rm-hero-words', text: headline }),
        h('p', { class: 'note', text: sub }),
        !s.paired
          ? h('div', { class: 'rm-caps', 'aria-label': 'Capabilities' },
              h('div', { class: 'rm-cap' },
                h('strong', { text: 'Read & search' }),
                h('span', { text: 'Exact highlights, typed notes, handwriting & page images.' }),
              ),
              h('div', { class: 'rm-cap' },
                h('strong', { text: 'Typeset & upload' }),
                h('span', { text: 'EPUBs formatted to Paper Pro or rM2; PDFs sent untouched.' }),
              ),
              h('div', { class: 'rm-cap' },
                h('strong', { text: 'Opt-in vault sync' }),
                h('span', { text: 'One Markdown note per chosen document or notebook.' }),
              ),
            )
          : null,
        s.paused_since && s.paused_detail
          ? h('details', { class: 'rm-advanced rm-error-details' },
              h('summary', { text: 'Details' }),
              h('pre', { class: 'rm-mono rm-error-pre', text: s.paused_detail }),
            )
          : null,
        s.paired ? h('div', { class: 'rm-hero-actions' },
          h('button', {
            type: 'button',
            class: 'pillbtn content-mark',
            disabled: Boolean(st.busy.sync || s.syncing),
            onclick: triggerSync,
          }, s.syncing || st.busy.sync ? 'Syncing…' : s.paused_since ? 'Try syncing again' : 'Sync now'),
        ) : null,
      ),
    )
  }

  function pairingCard(s) {
    const showForm = !s.paired || st.rePairOpen
    const connectHref = s.connect_url || CONNECT_URL
    return h('section', { class: 'rm-card', 'aria-label': 'Pairing' },
      h('header', { class: 'rm-card-head' },
        h('h4', { class: 'rm-card-title', text: 'Pairing' }),
        h('span', { class: `rm-pill ${s.paired ? 'rm-ok' : 'rm-wait'}` },
          h('span', { class: 'rm-dot', 'aria-hidden': 'true' }),
          s.paired ? 'Paired' : 'Not paired',
        ),
      ),
      showForm
        ? h('form', { class: 'rm-form', onsubmit: submitPair },
            h('ol', { class: 'rm-steps' },
              h('li', {}, 'Open reMarkable’s pairing page and sign in to get an 8-character one-time code.'),
              h('li', {}, 'Paste the code below and press ', h('strong', { text: 'Pair device' }), '.'),
            ),
            h('div', { class: 'rm-actions' },
              h('a', {
                class: 'pillbtn content-mark',
                href: connectHref,
                target: '_blank',
                rel: 'noopener noreferrer',
              }, 'Get one-time code on my.remarkable.com', glyph('external', 14)),
            ),
            h('div', { class: 'rm-code-row' },
              h('label', { for: 'rm-pair-code', class: 'rm-label', text: 'One-time code' }),
              h('div', { class: 'rm-code-inputs' },
                h('input', {
                  id: 'rm-pair-code',
                  class: 'field-input rm-mono rm-code-input',
                  type: 'text',
                  autocomplete: 'off',
                  autocapitalize: 'off',
                  spellcheck: 'false',
                  placeholder: 'e.g. abcd1234',
                  value: st.code,
                  disabled: st.pairing,
                  oninput: e => { st.code = e.currentTarget.value },
                }),
                h('button', {
                  type: 'submit',
                  class: 'pillbtn primary rm-pair-btn',
                  disabled: st.pairing,
                }, st.pairing ? 'Pairing…' : 'Pair device'),
                s.paired ? h('button', {
                  type: 'button',
                  class: 'pillbtn content-mark',
                  disabled: st.pairing,
                  onclick: () => { st.rePairOpen = false; st.pairNotice = null; redraw() },
                }, 'Cancel') : null,
              ),
            ),
            st.pairNotice ? h('p', {
              class: `rm-said ${st.pairNotice.ok ? 'rm-said-ok' : 'rm-said-bad'}`,
              role: st.pairNotice.ok ? 'status' : 'alert',
              text: st.pairNotice.text,
            }) : null,
            h('p', {
              class: 'note rm-quiet-note',
              text: 'Connects directly via reMarkable’s unofficial cloud sync API (no paid subscription required for basic sync). Your device token stays in private local storage (0600) and is never printed or synced to git.',
            }),
          )
        : h('div', { class: 'rm-body' },
            h('p', { class: 'note', text: `Paired ${s.auth?.paired_at ? fmtWhen(s.auth.paired_at) : 'with reMarkable Cloud'}. Token held in private local storage (0600) and never printed.` }),
            st.pairNotice ? h('p', { class: `rm-said ${st.pairNotice.ok ? 'rm-said-ok' : 'rm-said-bad'}`, role: 'status', text: st.pairNotice.text }) : null,
            st.unpairConfirm
              ? h('div', { class: 'rm-confirm' },
                  h('p', { text: 'Disconnect this reMarkable account? Your vault notes and device files stay untouched.' }),
                  h('div', { class: 'rm-actions' },
                    h('button', { type: 'button', class: 'pillbtn content-mark', onclick: () => { st.unpairConfirm = false; redraw() } }, 'Keep paired'),
                    h('button', { type: 'button', class: 'pillbtn primary danger rm-pair-btn', disabled: Boolean(st.busy.unpair), onclick: doUnpair }, st.busy.unpair ? 'Disconnecting…' : 'Disconnect'),
                  ),
                )
              : h('div', { class: 'rm-actions' },
                  h('button', { type: 'button', class: 'pillbtn content-mark', onclick: () => { st.rePairOpen = true; st.pairNotice = null; redraw() } }, 'Pair with a new code'),
                  h('button', { type: 'button', class: 'rm-quiet', onclick: () => { st.unpairConfirm = true; redraw() } }, 'Disconnect'),
                ),
          ),
    )
  }

  function tabletsCard(s) {
    const mine = (s.devices || []).map(d => d.id)
    const typstMissing = s.typst && s.typst.available === false
    const toggle = id => {
      const next = TABLETS.map(t => t.id).filter(x => (x === id ? !mine.includes(x) : mine.includes(x)))
      if (next.length) saveSetting('devices', next.join(','))
    }
    return h('section', { class: 'rm-card', 'aria-label': 'Your tablets' },
      h('header', { class: 'rm-card-head' },
        h('h4', { class: 'rm-card-title', text: 'Your tablets' }),
      ),
      h('p', { class: 'note', text: 'Each EPUB you send is set for that tablet’s own screen.' }),
      h('div', { class: 'rm-tablets' },
        ...TABLETS.map(t => {
          const on = mine.includes(t.id)
          const only = on && mine.length === 1
          const sizeKey = `text_size_${t.id}`
          const size = s.settings?.[sizeKey] || 'standard'
          return h('div', { class: `rm-tablet${on ? ' on' : ''}`, key: t.id },
            h('div', { class: 'rm-tablet-who' },
              h('div', { class: 'setrow-title', id: `rm-tab-${t.id}`, text: t.name }),
              h('div', { class: 'setrow-sub', text: t.sub }),
            ),
            on ? h('select', {
              class: 'field-input rm-tablet-size',
              'aria-label': `Text size on ${t.name}`,
              value: size,
              disabled: Boolean(st.busy[sizeKey]),
              onchange: e => saveSetting(sizeKey, e.currentTarget.value),
            }, ...TEXT_SIZES.map(([v, lbl]) => h('option', { value: v, text: lbl, selected: v === size }))) : null,
            h('button', {
              type: 'button',
              class: 'schedule-switch',
              role: 'switch',
              'aria-checked': String(on),
              'aria-labelledby': `rm-tab-${t.id}`,
              disabled: only || Boolean(st.busy.devices),
              title: only ? 'Turn another tablet on first' : null,
              onclick: () => toggle(t.id),
            }, h('span', { 'aria-hidden': 'true' })),
          )
        }),
      ),
      h('p', { class: 'note rm-spec-line', text: mine.length > 1
        ? 'Each tablet has its own folder inside Loam. A new text size applies to books you send from now on.'
        : 'A new text size applies to books you send from now on.' }),
      typstMissing
        ? h('p', { class: 'note rm-warn-line', role: 'status', text: 'Typst is not available on this server yet. PDFs and raw EPUBs still upload cleanly; install Typst or rebuild the plugin’s uv environment to set EPUBs for your screen.' })
        : null,
    )
  }

  function foldersCard(s) {
    const draft = st.folderDraft || {}
    const dirty = FOLDER_FIELDS.some(f => {
      if (s.folders?.[f.key]?.from_env) return false
      return (draft[f.key] || '').trim() !== (s.settings?.[f.key] || '')
    })
    return h('section', { class: 'rm-card', 'aria-label': 'Vault folders' },
      h('header', { class: 'rm-card-head' },
        h('h4', { class: 'rm-card-title', text: 'Vault folders' }),
      ),
      h('p', { class: 'note', text: 'Where synced annotations and handwriting images land inside your vault. Changing a folder never moves or deletes existing notes; new folders are created on first sync.' }),
      h('datalist', { id: 'rm-vault-folders' },
        ...st.vaultFolders.map(p => h('option', { value: p })),
      ),
      h('form', { class: 'rm-folder-form', onsubmit: saveFolders },
        ...FOLDER_FIELDS.map(f => {
          const info = s.folders?.[f.key] || {}
          const locked = Boolean(info.from_env)
          const badgeText = locked ? 'Set by environment' : info.exists ? 'Exists in vault' : 'Created on first sync'
          return h('div', { class: 'rm-folder-row', key: f.key },
            h('div', { class: 'rm-folder-meta' },
              h('label', { for: `rm-folder-${f.key}`, class: 'rm-label', text: f.label }),
              h('span', { class: 'rm-folder-hint', text: badgeText }),
            ),
            h('input', {
              id: `rm-folder-${f.key}`,
              class: 'field-input rm-mono rm-folder-input',
              type: 'text',
              list: 'rm-vault-folders',
              spellcheck: 'false',
              autocomplete: 'off',
              placeholder: f.placeholder,
              value: draft[f.key] ?? (s.settings?.[f.key] || f.placeholder),
              disabled: locked || Boolean(st.busy.folders),
              oninput: e => {
                st.folderDraft = { ...(st.folderDraft || {}), [f.key]: e.currentTarget.value }
                st.folderNotice = null
                redraw()
              },
            }),
            h('p', { class: 'note rm-folder-sub', text: f.sub }),
          )
        }),
        h('div', { class: 'rm-actions' },
          h('button', {
            type: 'submit',
            class: 'pillbtn content-mark',
            disabled: !dirty || Boolean(st.busy.folders),
          }, st.busy.folders ? 'Saving…' : 'Save folders'),
          dirty ? h('button', {
            type: 'button',
            class: 'rm-quiet',
            disabled: Boolean(st.busy.folders),
            onclick: () => { syncFolderDraft(s, true); st.folderNotice = null; redraw() },
          }, 'Reset') : null,
        ),
        st.folderNotice ? h('p', {
          class: `rm-said ${st.folderNotice.ok ? 'rm-said-ok' : 'rm-said-bad'}`,
          role: st.folderNotice.ok ? 'status' : 'alert',
          text: st.folderNotice.text,
        }) : null,
      ),
    )
  }

  function switchRow(s, key, title, sub) {
    const on = (s.settings?.[key] || 'on') === 'on'
    const id = `rm-set-${key}`
    return h('div', { class: 'setrow rm-setrow', key },
      h('div', { class: 'setrow-who' },
        h('div', { class: 'setrow-title', id: `${id}-l`, text: title }),
        h('div', { class: 'setrow-sub', id: `${id}-n` }, sub),
      ),
      h('button', {
        type: 'button',
        id,
        class: 'schedule-switch',
        role: 'switch',
        'aria-checked': String(on),
        'aria-labelledby': `${id}-l`,
        'aria-describedby': `${id}-n`,
        disabled: Boolean(st.busy[key]),
        onclick: () => saveSetting(key, on ? 'off' : 'on'),
      }, h('span', { 'aria-hidden': 'true' })),
    )
  }

  function syncChoicesCard(s) {
    const visionSub = s.vision?.available
      ? `Using ${s.vision.provider === 'google' ? 'Google Gemini' : 'OpenAI'} (${s.vision.model}). Uncertain words are flagged for review.`
      : h('span', {},
          'No Google Gemini or OpenAI key saved — strokes still save as PNG images without text transcription. ',
          h('a', {
            class: 'rm-inline-link',
            href: '/?modal=settings&section=api-keys',
            onclick: openApiKeys,
            text: 'Add a key in Settings',
          }),
        )
    const typstDiag = s.typst?.available
      ? `${s.typst.version || 'Typst'} (${s.typst.backend})${s.typst.memory_limit ? ` · memory limit ${s.typst.memory_limit}` : ''}`
      : 'Not available'
    return h('section', { class: 'rm-card', 'aria-label': 'Sync choices' },
      h('header', { class: 'rm-card-head' },
        h('h4', { class: 'rm-card-title', text: 'Sync choices' }),
      ),
      h('div', { class: 'rows rm-rows' },
        switchRow(s, 'sync_enabled', 'Automatic sync', 'Checks your reMarkable cloud every 3 minutes by default using its lightweight root hash.'),
        h('div', { class: 'setrow rm-setrow' },
          h('label', { class: 'setrow-who', for: 'rm-set-sync_interval' },
            h('div', { class: 'setrow-title', text: 'Check interval' }),
            h('div', { class: 'setrow-sub', text: 'Background timer wakes every 3 minutes; unchanged checks cost one small root-hash request.' }),
          ),
          h('select', {
            id: 'rm-set-sync_interval',
            class: 'field-input rm-select',
            value: s.settings?.sync_interval || '3m',
            disabled: Boolean(st.busy.sync_interval),
            onchange: e => saveSetting('sync_interval', e.currentTarget.value),
          }, ...INTERVAL_CHOICES.map(([v, lbl]) => h('option', { value: v, text: lbl, selected: v === (s.settings?.sync_interval || '3m') }))),
        ),
        switchRow(s, 'sync_loam_tag', 'Sync documents tagged loam', 'Tag any PDF, EPUB, or notebook with loam on your tablet to save its Markdown note into your vault.'),
        switchRow(s, 'sync_sent_docs', 'Track app-sent documents', 'Automatically pull highlights, handwriting, inserted pages, page tags, and reading place for documents sent by other Loam plugins.'),
        switchRow(s, 'auto_move_finished', 'Move finished documents', 'Allow connected plugins to move completed documents into their finished folder on your tablet.'),
        switchRow(s, 'write_place', 'Update tablet reading place', 'Allow tools and connected plugins to write cPages.lastOpened so your tablet opens on the latest page.'),
        switchRow(s, 'transcribe_handwriting', 'Transcribe handwriting', visionSub),
      ),
      h('details', {
        class: 'rm-advanced',
        open: st.advancedOpen,
        ontoggle: e => { st.advancedOpen = e.currentTarget.open },
      },
        h('summary', { text: 'Advanced · Reading place & diagnostics' }),
        h('div', { class: 'rows rm-rows rm-adv-body' },
          h('div', { class: 'setrow rm-setrow' },
            h('label', { class: 'setrow-who', for: 'rm-set-place_mode' },
              h('div', { class: 'setrow-title', text: 'Reading place mode' }),
              h('div', { class: 'setrow-sub', text: s.place_test?.verdict || 'Live lastOpened write check has not been run yet.' }),
            ),
            h('select', {
              id: 'rm-set-place_mode',
              class: 'field-input rm-select',
              value: s.settings?.place_mode || 'auto',
              disabled: Boolean(st.busy.place_mode),
              onchange: e => saveSetting('place_mode', e.currentTarget.value),
            }, ...PLACE_MODE_CHOICES.map(([v, lbl]) => h('option', { value: v, text: lbl, selected: v === (s.settings?.place_mode || 'auto') }))),
          ),
          h('div', { class: 'setrow rm-setrow' },
            h('div', { class: 'setrow-who' },
              h('div', { class: 'setrow-title', text: 'EPUB typesetter' }),
              h('div', { class: 'setrow-sub', text: typstDiag }),
            ),
            h('span', { class: 'rm-pill' }, s.typst?.available ? 'Ready' : 'Missing'),
          ),
        ),
      ),
    )
  }

  function renderTreeNodes(nodes, depth = 0) {
    const out = []
    for (const node of nodes || []) {
      const isFolder = node.type === 'folder'
      const open = isFolder && st.expanded.has(node.id)
      const inherited = !isFolder && ['managed', 'tag', 'folder'].includes(node.sync_reason) && !node.explicit_switch
      const badge = SYNC_REASON_LABELS[node.sync_reason] || 'Off'
      out.push(
        h('div', {
          class: `rm-tree-row${isFolder ? ' is-folder' : ''}`,
          style: { '--depth': String(depth) },
          key: `n:${node.id}`,
        },
          h('div', { class: 'rm-tree-main' },
            isFolder
              ? h('button', {
                  type: 'button',
                  class: 'rm-tree-expand',
                  'aria-expanded': String(open),
                  'aria-label': `${open ? 'Collapse' : 'Expand'} ${node.name}`,
                  onclick: () => {
                    if (open) st.expanded.delete(node.id)
                    else st.expanded.add(node.id)
                    redraw()
                  },
                }, glyph(open ? 'chevronDown' : 'chevronRight', 13))
              : h('span', { class: 'rm-tree-spacer', 'aria-hidden': 'true' }),
            h('span', { class: 'rm-tree-icon', 'aria-hidden': 'true' }, glyph(isFolder ? 'folder' : 'file', 15)),
            h('div', { class: 'rm-tree-meta' },
              h('div', { class: 'rm-tree-name', text: node.name }),
              h('div', { class: 'rm-tree-sub' },
                h('span', { class: `rm-tag-badge rm-reason-${node.sync_reason}`, text: badge }),
                !isFolder && node.file_type ? h('span', { class: 'rm-tree-fmt', text: node.file_type.toUpperCase() }) : null,
                ...(node.tags || []).map(t => h('span', { class: 'rm-doc-tag', text: `#${t}` })),
              ),
            ),
          ),
          h('button', {
            type: 'button',
            class: 'schedule-switch rm-tree-sw',
            role: 'switch',
            'aria-checked': String(Boolean(node.switch_on)),
            'aria-label': `Sync ${node.name}`,
            disabled: Boolean(st.busy[`node:${node.id}`] || inherited),
            title: inherited ? `Synced via ${badge}` : (isFolder ? 'Sync everything in this folder (including future items)' : 'Sync this item into your vault'),
            onclick: () => toggleNode(node, !node.explicit_switch),
          }, h('span', { 'aria-hidden': 'true' })),
        ),
      )
      if (isFolder && open && Array.isArray(node.children)) {
        out.push(...renderTreeNodes(node.children, depth + 1))
      }
    }
    return out
  }

  function folderMirrorCard(s) {
    const nodes = st.tree?.nodes || []
    const docFolder = `${s.settings?.documents_folder || 'reMarkable/Documents'}/`
    const nbFolder = `${s.settings?.notebooks_folder || 'reMarkable/Notebooks'}/`
    return h('section', { class: 'rm-card', 'aria-label': 'Device folders' },
      h('header', { class: 'rm-card-head' },
        h('h4', { class: 'rm-card-title', text: 'Device folders (opt-in sync)' }),
        s.paired ? h('button', {
          type: 'button',
          class: 'pillbtn content-mark rm-mini-btn',
          disabled: st.treeLoading,
          onclick: () => loadTree(true),
        }, st.treeLoading ? 'Refreshing…' : 'Refresh') : null,
      ),
      h('p', { class: 'note', text: 'Nothing on your tablet enters your vault automatically until you tag it loam on the device or switch it on here. Turning on a folder also covers items added to it later.' }),
      !s.paired
        ? h('div', { class: 'rm-empty-mirror' },
            h('p', { class: 'rm-empty-title', text: 'Mirrors your reMarkable folders once paired' }),
            h('ul', { class: 'rm-empty-rules' },
              h('li', {}, h('strong', { text: 'PDFs & EPUBs' }), ' — off until tagged ', h('code', { text: 'loam' }), ' or switched on → one note per document in ', h('code', { text: docFolder }), '.'),
              h('li', {}, h('strong', { text: 'Notebooks' }), ' — off until tagged ', h('code', { text: 'loam' }), ' or switched on → one note per notebook in ', h('code', { text: nbFolder }), '.'),
              h('li', {}, h('strong', { text: 'Agents' }), ' — can browse, search, read, upload, export, and organize everything on the device directly. Deleting items an agent did not upload waits for your approval.'),
            ),
          )
        : st.treeLoading && !nodes.length
          ? h('p', { class: 'note', role: 'status', text: 'Reading your reMarkable folders…' })
          : !nodes.length
            ? h('p', { class: 'note', text: 'No folders or documents found yet. Press Sync now or Refresh after adding a file.' })
            : h('div', { class: 'rm-tree', role: 'tree', 'aria-label': 'reMarkable device folders' }, ...renderTreeNodes(nodes, 0)),
    )
  }

  function view() {
    if (!st.status && !st.loading && !st.error) refresh()
    else if (st.status && Date.now() - st.at > STALE_MS && !st.loading) refresh()

    if (!st.status) {
      return h('div', { class: 'rm' },
        st.error
          ? h('p', { class: 'note warn', role: 'alert', text: st.error })
          : h('p', { class: 'note', role: 'status', text: 'Loading reMarkable settings…' }),
        st.error
          ? h('button', { type: 'button', class: 'pillbtn content-mark', onclick: () => { st.error = ''; refresh() } }, 'Try again')
          : null,
      )
    }

    const s = st.status
    return h('div', { class: 'rm' },
      hero(s),
      st.error ? h('p', { class: 'rm-said rm-said-bad', role: 'alert', text: st.error }) : null,
      pairingCard(s),
      tabletsCard(s),
      foldersCard(s),
      syncChoicesCard(s),
      folderMirrorCard(s),
      h('p', { class: 'note rm-floor' }, 'Deleting a document on your reMarkable never deletes notes already saved in your vault. Any agent can read, upload, export, organize, or update these settings when you ask.'),
    )
  }

  loam.places.settings.section.add({
    id: 'remarkable',
    group: 'plugin',
    title: 'reMarkable',
    entries: 'own',
    worksWithoutKeys: true,
    render: () => view(),
  })

  loam.events?.on?.('page.visible', () => { if (st.status) refresh() })
  loam.events?.on?.('plugin.settings.opened', ({ id }) => { if (id === 'remarkable') refresh({ withTree: true }) })
  loam.events?.on?.('plugin.settings.changed', ({ id }) => { if (id === 'remarkable') refresh({ withTree: true }) })

  return () => {
    disposed = true
    clearTimeout(timer)
  }
}
