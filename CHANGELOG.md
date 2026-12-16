# Changelog

## 0.3.0

- **Nexus mods install themselves.** Download a mod in your browser and
  Beastfly installs it as soon as it lands, or the next time you open it. Only
  files your browser got from Nexus go in without a question; other mods found
  in Downloads are asked about first. Two switches in `/settings` control it.
- It checks which game a mod was built for, so Beastfly and Vengefly can share
  a Downloads folder.
- `.7z` and `.rar` mods work, using the system's own tools or 7-Zip.
- A renamed newer version of a Nexus mod replaces the old one instead of
  installing beside it.
- Fixed: an unzipped folder holding both `plugins` and `patchers` put the
  patcher inside `plugins`, where it never ran.

## 0.2.2

- **No Python needed.** If the computer has no Python 3.8+, the one-line
  installer downloads a private copy for Beastfly alone (about 20 MB, checked
  against its published checksum). On a Mac it never runs Apple's
  placeholder `python3`, so the developer-tools popup doesn't appear.
- **Homebrew:** `brew install faarisaahmed/tap/beastfly`, updated with
  `brew upgrade beastfly`. Beastfly points Homebrew and git users at those
  instead of updating itself.
- **A website** at https://faarisaahmed.github.io/Beastfly/ with the install
  command for your system and a copy button.

## 0.2.1

- **Beastfly updates itself.** `beastfly update` installs the newest Beastfly,
  then checks your mods. You're told at startup when a new version is out.
- **One-line install:** `curl -fsSL https://raw.githubusercontent.com/faarisaahmed/Beastfly/main/get.sh | sh`
  on Mac and Linux, `irm https://raw.githubusercontent.com/faarisaahmed/Beastfly/main/get.ps1 | iex`
  on Windows. Running it again also updates.

## 0.2.0

The Mac release. 0.1.1 only recognised the Windows `.exe`, so a native Mac
install was never found; that, and everything below, is fixed here.

**macOS**
- Native macOS builds (`Hollow Knight Silksong.app`) are found and managed.
- Apple Silicon: the Silksong BepInEx pack's `libdoorstop.dylib` is Intel-only,
  so mods silently never loaded on M-series Macs. `/launch` now runs the game
  under Rosetta, and the Steam launch options `/path` prints do the same.
- Wineskin and Porting Kit wrappers are found in Documents, Desktop, Downloads,
  Games and Applications, and one folder down; Spotlight covers the rest.
- Paths dragged into Terminal (`Hollow\ Knight\ Silksong.app`), `.app` and
  `.exe` files, and wrapper apps are all accepted wherever a path is asked for.
- If the game moves, Beastfly notices and finds it again.
- `install.sh` adds `~/.local/bin` to your PATH, so `beastfly` works in a new
  Terminal without editing `.zshrc` by hand.
- Quarantined loader files are cleared, and a game signature that blocks the
  loader is detected.

**Accuracy**
- BepInEx installs now use `silksong_modding-BepInExPack_Silksong`; the old
  `BepInEx-BepInExPack_Silksong` it picked before is deprecated.
- Dependencies are resolved as a whole tree, not one level deep.
- Updates download first and only then replace the old files; a failed update
  leaves the working version installed. Old files no longer linger beside new
  ones, and a disabled mod stays disabled.
- Versions compare as numbers (`1.10.0` > `1.9.9`); downgrades aren't offered.
- `/missing` also catches dependencies that are installed but switched off,
  or older than required.
- Wine launches set `WINEDLLOVERRIDES=winhttp=n,b`; Proton users get the
  matching launch options.
- Nexus zips installed from Downloads keep their Nexus id and version.
- Save slots from different accounts are no longer merged.
- "Is the game running?" matches the game itself, not any process that
  mentions Silksong.

**New**
- `/doctor` checks every step between the game and your mods and offers to
  fix what it can: the Wine winhttp override, Rosetta, run_bepinex.sh
  permissions, doorstop config, plugins that failed last run, duplicates and
  dependencies.
- `/search` is an installable Thunderstore browser.
- `/logs summary` (what loaded last run) and `/logs player` (Unity's log).
- `/open` opens the mods, game, saves or config folder.
- `/updates` also checks the BepInEx pack.

**Interface**
- Every list filters as you type after `/`, shows the highlighted item's
  description, and has section headings.
- `/settings` is an arrow-key list with a description for each setting.
- Tables size their columns to fit, including CJK text.
- Spinners while Thunderstore is fetched; download bars show sizes.
