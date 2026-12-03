# Running on Linux & SteamOS (Proton)

Linux and SteamOS via **Proton** receive best-effort compatibility; the primary tested target remains native Windows 11 x64 (see [COMPATIBILITY.md](COMPATIBILITY.md)).

You can run the self-contained Windows release package (`xc2-launcher.exe` and the generated `xc2_boot.exe`) directly through Steam + Proton without building from source.

## Prerequisites

- **Steam** with a recent **Proton** or **GE-Proton** build (Proton 10+ / GE-Proton 10+ or newer, which support NTFS directory junctions via `mklink /J`).
- **Protontricks** (system package or Flatpak `com.github.Matoking.protontricks`) to install Edge WebView2 into the Proton prefix.
- **Vulkan 1.3 GPU** supporting `VK_EXT_external_memory_host`.
- **~60 GB free disk space** during setup (about 25.6 GB for `romfs`, plus lifted C++, objects, and shader cache).
- **Your own 3.0.1 dump** (`.nup` package or extracted `exefs/` + `romfs/`).

> [!NOTE]
> Release packages that bundle `app/tools/build/zig/crt/` automatically use `zig -cc1` + `lld-link` under Wine/Proton during setup, working around Wine's `NtLockFile` limitation (`manifest_create Unexpected`) when running `zig c++`.

---

## 1. Extract the release and add it to Steam

1. Download the latest Windows release archive from [GitHub Releases](https://github.com/weile10000/xc2-ns2-recomp/releases/latest) and extract it to a clean Linux directory (for example, `~/Games/xc2-ns2-recomp`).
2. In Steam, open **Games → Add a Non-Steam Game to My Library...**, browse to `xc2-launcher.exe` in that directory, and add it.
3. Open the shortcut's **Properties → Compatibility**, check **Force the use of a specific Steam Play compatibility tool**, and select a recent **Proton** or **GE-Proton** version.
4. Launch the shortcut once so Steam creates its Proton prefix, then close it (the launcher UI will not open properly until WebView2 is installed in step 3).

---

## 2. Make external files visible in the Proton prefix (`STEAM_COMPAT_MOUNTS`)

Steam runs Proton inside the Steam Linux Runtime container. By default, only `$HOME` and the shortcut's install folder are visible inside the prefix (mapped under `Z:\...` in Windows file dialogs).

If your dump, `.nup` file, DLC, or another data directory lives outside `$HOME` — such as on another drive, partition, or microSD card (`/mnt/...`, `/run/media/...`) — expose it with `STEAM_COMPAT_MOUNTS`.

### Option A — Mount directories with `STEAM_COMPAT_MOUNTS`

In Steam, open the shortcut's **Properties → Shortcut → Launch Options** and set:

```sh
STEAM_COMPAT_MOUNTS="/path/to/dump:/path/to/other" %command%
```

- Separate multiple directories with a colon (`:`), and keep quotes around paths that contain spaces.
- Inside `xc2-launcher.exe`, mounted Linux paths appear under `Z:\`, for example `Z:\path\to\dump`.

### Option B — Keep the dump inside `$HOME` or the install folder

Placing your dump under `$HOME` (for example `~/Games/xc2-dump`) or inside the extracted release folder makes it visible under `Z:\...` without needing `STEAM_COMPAT_MOUNTS`.

### Flatpak Steam

If Steam is installed as a Flatpak (`com.valvesoftware.Steam`), Flatpak's own sandbox also needs permission to read external directories before `STEAM_COMPAT_MOUNTS` can expose them:

```sh
flatpak override --user --filesystem=/path/to/dump com.valvesoftware.Steam
```

(Or add the path under **Steam → Filesystem → Other files** in Flatseal.)

### Custom prefix location (`STEAM_COMPAT_DATA_PATH`)

By default, Steam stores the shortcut's prefix under `~/.local/share/Steam/steamapps/compatdata/<APPID>`, which Protontricks discovers automatically. If you keep prefixes in a custom location, you can combine `STEAM_COMPAT_DATA_PATH` with `STEAM_COMPAT_MOUNTS`:

```sh
STEAM_COMPAT_DATA_PATH="/path/to/prefix" STEAM_COMPAT_MOUNTS="/path/to/dump" %command%
```

---

## 3. Install Edge WebView2 with Protontricks

`xc2-launcher.exe` is a Tauri 2 application and requires **Microsoft Edge WebView2**, which is not included in a fresh Proton prefix.

### Using the CLI

Find the numeric `<APPID>` Steam assigned to your non-Steam shortcut:

```sh
protontricks -l
# Flatpak:
flatpak run com.github.Matoking.protontricks -l
```

Install `webview2` into that prefix:

```sh
protontricks <APPID> webview2
# Flatpak:
flatpak run com.github.Matoking.protontricks <APPID> webview2
```

### Using the GUI

1. Launch Protontricks (`protontricks --gui`).
2. Select your non-Steam `xc2-launcher.exe` shortcut.
3. Choose **Select the default wineprefix** → **Install a Windows DLL or component**.
4. Check **`webview2`** and click **OK** to complete the installer.

---

## 4. Run Set up and Play

1. Launch the shortcut from Steam.
2. In **Game files**, browse via `Z:\...` to your 3.0.1 folder (`exefs/` + `romfs/`) or `.nup` package, then click **Use these game files**.
3. Click **Set up**. All stages (`ingest`, `lift`, `link`, `shaders`, and `prefill`) run inside Proton and build `xc2_boot.exe` and the shader cache locally.
4. Click **Play** once setup finishes.

> [!TIP]
> To launch directly into the game from Steam without clicking **Play** in the launcher UI, append `--play` after `%command%` in Launch Options (see [QUICKSTART.md](QUICKSTART.md#play-from-steam-link-on-windows)):
>
> ```sh
> STEAM_COMPAT_MOUNTS="/path/to/dump" %command% --play
> ```

---

## Troubleshooting (Proton)

| Symptom | Fix |
|---|---|
| **Blank or black launcher window** | Add `WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS="--disable-gpu"` before `%command%` in Steam Launch Options, or re-run `protontricks <APPID> webview2`. |
| **Dump directory not visible under `Z:\`** | Ensure the path is inside `$HOME`, the install directory, or listed in `STEAM_COMPAT_MOUNTS` (and granted in Flatpak if using Flatpak Steam), then restart the shortcut. |
| **`manifest_create Unexpected` / `NtLockFile` at `link`** | Your release package predates the bundled `app/tools/build/zig/crt/` toolchain; update to a release package that includes it. |
| **Junction (`mklink /J`) fails at `ingest`** | Switch to Proton 10+ / GE-Proton 10+ on a Linux filesystem that supports extended attributes (`user_xattr`, enabled by default on ext4 and btrfs). |
| **Duplicate controller inputs** | Disable **Steam Input** in the shortcut's Steam Controller settings if button presses register twice. |

For general Vulkan, GPU driver, or runtime log diagnostics (`work\logs\play-301-*.log`), see [TROUBLESHOOTING.md](TROUBLESHOOTING.md).
