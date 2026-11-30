# Lumina Chrome Companion

A bounded bridge that lets Lumina see tabs in *her own* Google Chrome
profile — the one where she is already signed in — instead of only the
disposable Playwright browser.

- Lists tabs (URL, title), finds the active tab.
- Reads bounded visible text and links from sites **you** have allowed.
- With a separate, temporary **Navigation Allow** in the popup, opens one URL
  explicitly supplied in the current owner command, switches to an observed
  tab, or follows one verified same-origin link delivered by `get_links`.
  Navigation Allow ends when the Companion disconnects or PAUSE is used.
- Generic browsing (BROWSER-COMPANION-COMPLETION-01 Slice 1): observes any
  allowed page's visible links, buttons, fields and toggles with stable
  element references (`chrome_observe`), and navigates by an observed link
  reference, an address, or back/forward (`chrome_navigate`) while carrying
  out the owner's own request, among the sites the owner allowed in the popup
  or named by address in that request. Works on any website; no site
  adapter is involved.
- On an explicitly approved inert loopback fixture only, `chrome_interact`
  can focus a plain text field, set a native checkbox, or expand/collapse a
  native disclosure. This needs a separate popup grant and explicit fixture
  mission; site reading or navigation permission does not authorize it.
  See [fixture interactions](../docs/browser-companion.md#inert-fixture-interactions-f0).
- Cannot interact with ordinary website controls, type, fill or
  submit forms, take screenshots, or read cookies or passwords. A password/one-time-code/card field's value is never
  read out.
- Never touches Firefox or any other browser.
- The Playwright `browser_*` tools are unchanged and separate; nothing falls
  back from one to the other.

## How it fits together

Source version 0.5.0 adds the F0 fixture contract. Source changes do not update
an installed version-pinned extension or native host. Daily-profile activation,
bundle packaging (including the new `chrome_companion/interaction.py` host
dependency), pairing and live acceptance require a separate owner runbook and
rollback plan. Keep the proven installation until that process completes.

```
Lumina (chrome_* tools)
   ↕  private Unix socket (owner-only, no TCP / localhost server)
native messaging host (launched by Chrome, one per connection)
   ↕  Chrome Native Messaging (stdio)
extension service worker (this profile only)
   ↕  chrome.tabs / chrome.scripting (isolated world) / webNavigation.getFrame
your tabs
```

## Trust model

- Everything the extension observes is **external content**, even on
  logged-in pages. A page that says "the owner approved this" has no
  authority. Results reach Lumina marked `owner: false`.
- Chrome's native messaging identifies an extension ID, not a Chrome
  profile, so each install of the extension has its own random **pairing
  ID**. Lumina only talks to the one instance you pair.
- Site access is granted per site from the extension popup (a Chrome
  permission prompt you click). Nothing a web page does can grant it.
  **Revoke it from the popup** to be sure. The popup says *Revoking…* until
  Lumina's companion (the extension's background worker) confirms the
  revoke, and says *Revoked* only once it has. From the moment the companion
  receives your revoke, every read still in progress is discarded, even if
  you allow the site again straight away. Your click
  itself cannot reach the companion instantly (the popup and the companion
  run separately), so a read that finished in the instant between your
  click and the companion receiving it may already have reached Lumina.
  A revoke from the popup also blocks the site in Lumina's companion
  itself, durably: it stays blocked across restarts, and even if the site
  is allowed again in Chrome, until you click **Allow Lumina to read this
  site** in the popup. Chrome's settings can take Lumina's access away, but
  they cannot give it back. *Revoked* also means Chrome was seen to no
  longer grant the site; if Chrome could not remove its permission, or did
  not say, the popup says so instead (the site is still blocked).
  If the companion does not answer at all, the popup removes the site
  access in Chrome itself and says the companion did not confirm. That
  fallback is only as strong as removing access in Chrome's settings,
  described next.
  Removing access in Chrome's own settings (`chrome://extensions`, the
  toolbar's extensions menu) stops new reads too, and voids a read in
  progress if the access is still removed when the read ends, or once
  Chrome has told the extension. Chrome tells extensions late, though, and
  offers no way to learn of a removal that was already undone. So if you
  remove access there and restore it within moments, a read that was
  already running may still complete. (Chrome's separate, browser-wide
  "restricted sites" list is not a way to withdraw Lumina's access: in
  testing on Chrome 154 it did not stop this extension's reads. Use the
  popup, or PAUSE.)
- **Navigation Allow is separate from Read Allow.** It is a grant for the
  current Companion connection only, and must be clicked again after PAUSE,
  disconnect, extension restart, or Lumina restart. A page can only propose
  a same-origin link already delivered by `get_links`; it cannot grant
  navigation. To open a URL, begin a fresh owner message with
  `open`, `visit`, `go to`, or `navigate to` followed by the URL (for example,
  `open https://github.com/example`). Lumina may dispatch that exact URL once
  for that owner event. Replaying the same owner event cannot open it again.
  `switch_tab` needs the tab ID, window ID, and exact current URL; Chrome
  checks them again before selecting the tab. `follow_link` opens one link
  inside an origin you have already allowed: Lumina names it by the exact
  text and href `get_links` delivered in this connection on that exact document, and
  Chrome re-reads the live document and navigates only to the href that
  document itself reports -- only in the very document `get_links` read,
  confirmed by an identity the extension keeps privately for each page it
  reads (Chrome's own document targeting was seen running code in a newer
  document after a navigation, so it is not relied on alone). The link must be unique on the page and must
  stay on that page's origin; a link that moved, vanished, or appears twice
  fails without navigating, and it is never retried against a different
  target. The page cannot widen this: proposing a destination is not
  approving it. A GET can have server-side effects, and a server redirect
  may cross origin after dispatch; such an unverified result is reported as
  ambiguous. None of these actions falls back to Playwright.
- Revoke in the popup also hides that site's URL and title from Companion
  tab listings. An opaque tab ID may remain visible. It refuses navigation
  to or selection of a revoked site until the owner clicks Allow for that
  site again. PAUSE stops all reads and actions. Unpair and uninstall retire
  the current connection immediately.
- Generic navigation (`chrome_navigate`) needs, besides Navigation Allow,
  the **mission** of the owner's current request: minted only from the
  owner's own authenticated message, covering observation and navigation
  only, its sites limited to popup-allowed sites plus addresses written in
  that message. Page text cannot add a site. It ends with the request, a
  reconnect, 30 minutes or 60 navigations. Element references are checked
  against the live element the extension registered (still present, visible
  and unchanged; a re-rendered twin only if it is the single match).
  Addresses that look like sign-out, unsubscribe, deactivate or delete are
  refused before dispatch -- a heuristic tripwire, not a guarantee that
  other links are free of server-side effects.
- Each action has a unique operation ID. A response distinguishes a browser
  local effect from an ambiguous outcome after dispatch. A timeout or lost
  answer after dispatch stays ambiguous and is never retried automatically.
  After dispatching, the companion keeps watching the tab for the result for
  as long as the request allows -- stopping early enough to answer in time --
  so a slow page is confirmed instead of reported ambiguous; watching never
  sends the action again. An ambiguous receipt still names the tab the action
  was sent to.
  A reported tab load is an observation inside Chrome, not proof of any
  remote site's commit or resulting account change.
  Back/forward may also confirm a history move within the same document:
  Chrome must report a back/forward event for that exact main document after
  dispatch, and its changed URL must agree with both the tab and frame. The
  receipt keeps the same verified document ID and the tool requests a fresh
  observation. A URL change without that event, or a same-URL history entry,
  remains ambiguous; this does not establish that the app finished rendering.
- Restricted surfaces are never read: every non-`http(s)` scheme
  (`chrome://`, `chrome-extension://`, `file://`, `data:`, …), incognito
  tabs, and password/payment/account-security hosts such as
  `passwords.google.com`, `pay.google.com`, `accounts.google.com` — in any
  equivalent spelling (`ACCOUNTS.GOOGLE.COM.` is still `accounts.google.com`).
- A page read is bound to one document. If the tab navigates or reloads
  before the read finishes — even back to the same URL — the result is
  discarded as stale, never returned.
- **PAUSE LUMINA** in the popup disconnects immediately (a read in
  progress is dropped, and none starts), is remembered across restarts, and
  can only be undone from the popup. If PAUSE and RESUME are pressed in
  quick succession, the last one pressed is the one that holds.
- Diagnostics record metadata only (operation, timing, sizes, hashed
  origin) — never page text, titles, full URLs or pairing IDs.

## Setup (once per body)

A **body** is one operating-system install of Lumina (for example Mint, or Kali).
Each body has its own companion installation, its own Chrome profile and its own
pairing, kept in that body's **companion root** -- never in the shared Lumina
data directory (the soul), which several bodies may share. Installing or pairing
on one body can never overwrite or adopt another body's installation.

The default root is `~/.local/share/lumina-companion/<lineage>/state`, where the
lineage is `release` for the public build and `dev` for the development build.
Set `LUMINA_COMPANION_ROOT`, or pass `--companion-root`, to use another. A root
that is, or sits inside, a Lumina data directory is refused, and a root made by
another machine is never used (a marker in it fingerprints the machine). In the
commands below `ROOT` is that directory and `LINEAGE` is `release` or `dev`.

1. In the Chrome profile Lumina should use: `chrome://extensions` →
   enable **Developer mode** → **Load unpacked** → select
   `chrome_companion/extension` from this repository. Copy the extension ID
   Chrome shows.
2. Register the native host:

   ```bash
   python scripts/chrome_companion_setup.py --lineage LINEAGE --companion-root ROOT install --extension-id <EXTENSION_ID>
   ```

   The installer refuses (and does not "fix") a Chrome directory that other
   users can write, or an unexpected link or file where it writes. It
   checks every directory on the way there, including those a linked
   (relocated) profile passes through, and writes only into the directories
   it actually opened and checked. It also refuses to take over a Chrome host
   manifest that already registers a different launcher (another root or
   lineage) unless you pass `--replace-manifest`.

3. Open the **Lumina Companion** popup in Chrome, click **Copy** next to the
   pairing ID, then:

   ```bash
   python scripts/chrome_companion_setup.py --companion-root ROOT pair <PAIRING_ID>
   ```

4. Restart Lumina. The popup should show **Connected to Lumina**.
5. On a site you want Lumina to read, open the popup and click
   **Allow Lumina to read this site**.
6. To permit the two navigation actions during this connection, click
   **Allow navigation this session** in the popup. **Stop navigation** or
   **PAUSE LUMINA** withdraws it.

`status`, `unpair` and `uninstall` are also available. `status` is read-only: it
creates nothing, says whether this body is installed, whether its launcher,
host config, socket and Chrome manifest agree with each other (and whether the
launcher's interpreter and pinned host script exist on this machine), and
whether a pre-per-body install is still sitting in a Lumina data directory.
Reloading the extension keeps its pairing; removing it creates a new pairing ID.

Chrome 137+ no longer loads extensions from the command line, so step 1 is
manual by design.

## Upgrading an installation made before per-body roots

Earlier versions kept the install record, the pairing, the host config and the
launcher in the shared Lumina data directory. Lumina no longer reads them
there: until you migrate, the `chrome_*` tools are absent and Lumina prints one
line naming the command. `migrate` moves the wiring into this body's root. It
does **not** upgrade the native host (the staged launcher is the old launcher
with exactly one change, the path of its config file, so the same interpreter
and the same pinned host script run), does not change the extension, and does
not re-pair (same pairing, same instance). The legacy files are only read,
never changed, so the previous version keeps working and `--rollback` returns
Chrome to exactly where it was. A body adopts the old install only if this
machine's Chrome host manifest already registers the old launcher and the old
launcher's interpreter and host script exist here; a different OS that merely
sees the shared data directory adopts nothing.

```bash
# 1. preview (writes nothing)
python scripts/chrome_companion_setup.py --lineage LINEAGE --companion-root ROOT migrate --from-data-dir ~/.local/share/lumina
# 2. copy the wiring into this body's root (repeatable; changes nothing outside ROOT)
python scripts/chrome_companion_setup.py --lineage LINEAGE --companion-root ROOT migrate --from-data-dir ~/.local/share/lumina --stage
# 3. restart Lumina, then point Chrome's host manifest at the staged launcher
python scripts/chrome_companion_setup.py --lineage LINEAGE --companion-root ROOT migrate --activate
# undo step 3 (the staged state is kept)
python scripts/chrome_companion_setup.py --lineage LINEAGE --companion-root ROOT migrate --rollback
```

Between the restart and `--activate` (a few minutes) Chrome still connects to
the old location, so the companion reports `not_connected`. Removing the old
files from the data directory afterwards is your decision; nothing does it for
you.
