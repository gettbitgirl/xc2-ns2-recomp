#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Build the standalone Linux AppImage with bundled native recomp/shader tools.

    python3 tools/build/make_linux_package.py

Outputs under <repo>/xc2/build/release/ (all git-ignored):
    xc2-launcher-<version>-x86_64.AppImage
    xc2-launcher-<version>-x86_64.AppImage.sha256

The AppImage stores game data, saves, shader cache, and downloaded upstream runtime/recomp
payload (`XC2-package-dist-*.zip`) under `$XDG_DATA_HOME/xc2-ns2-recomp`
(`~/.local/share/xc2-ns2-recomp`).

Build host prerequisites (checked upfront; only required at build time):
    cargo/rustc, node/npm, dotnet, patch, patchelf, spirv-val, c++filt, fuse2, gtk/webkit2gtk.
"""
import argparse
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CACHE = ROOT / "xc2" / "build" / "release" / "linux-cache"

# Pinned bundled tool versions
ZIG_URL = "https://ziglang.org/download/0.17.0/zig-x86_64-linux-0.17.0.tar.xz"
ZIG_SHA256 = "1cbe9df9f27e6b78d14ccbca43b6703a404ef79ef1c463de901d7f088d4e2026"

PYTHON_STANDALONE_URL = (
    "https://github.com/astral-sh/python-build-standalone/releases/download/20261124/"
    "cpython-3.13.18%2B20261124-x86_64-unknown-linux-gnu-install_only_stripped.tar.gz"
)
PYTHON_STANDALONE_SHA256 = "b56ceb4fc1d8f0c49b7bd4dc91cd176bad7b86a88b9fc509bae6b10b3ee36692"


def say(msg):
    print(msg, flush=True)


def run(cmd, cwd=None, env=None, check=True, capture=False):
    say("  $ " + " ".join(str(c) for c in cmd))
    res = subprocess.run(
        [str(c) for c in cmd],
        cwd=str(cwd) if cwd else None,
        env=env,
        text=capture,
        stdout=subprocess.PIPE if capture else None,
        stderr=subprocess.STDOUT if capture else None,
    )
    if check and res.returncode != 0:
        if capture and res.stdout:
            print(res.stdout)
        raise RuntimeError(f"command exited {res.returncode}: {cmd[0]}")
    return res


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest().lower()


def download(url, dest, expected_sha256=None):
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.is_file():
        if not expected_sha256 or sha256_file(dest) == expected_sha256.lower():
            return dest
        dest.unlink()
    say(f"downloading {url}")
    tmp = dest.with_suffix(dest.suffix + ".part")
    req = urllib.request.Request(url, headers={"User-Agent": "xc2-ns2-recomp-builder/1.0"})
    with urllib.request.urlopen(req, timeout=180) as resp, open(tmp, "wb") as out:
        shutil.copyfileobj(resp, out)
    if expected_sha256:
        got = sha256_file(tmp)
        if got != expected_sha256.lower():
            tmp.unlink(missing_ok=True)
            raise RuntimeError(f"SHA-256 mismatch for {url}: got {got}, expected {expected_sha256}")
    tmp.replace(dest)
    return dest


def extract_archive(archive, dest_dir):
    archive = Path(archive)
    dest_dir = Path(dest_dir)
    if dest_dir.exists():
        shutil.rmtree(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    name = archive.name.lower()
    if name.endswith(".zip"):
        with zipfile.ZipFile(archive, "r") as z:
            z.extractall(dest_dir)
    else:
        with tarfile.open(archive, "r:*") as t:
            t.extractall(dest_dir, filter="tar")


def find_single_root(parent):
    kids = [p for p in Path(parent).iterdir() if p.is_dir()]
    return kids[0] if len(kids) == 1 else Path(parent)


def build_env():
    env = os.environ.copy()
    cargo_bin = str(Path.home() / ".cargo" / "bin")
    env["PATH"] = cargo_bin + os.pathsep + env.get("PATH", "")
    # Avoid inheriting AppImage vars if run inside another AppImage shell
    for k in ("APPDIR", "APPIMAGE", "PYTHONHOME"):
        env.pop(k, None)
    return env


def require_tools(env):
    needed = [
        "patch",
        "patchelf",
        "git",
        "dotnet",
        "npm",
        "cargo",
        "spirv-val",
        "c++filt",
    ]
    missing = [t for t in needed if not shutil.which(t, path=env.get("PATH"))]
    if missing:
        raise RuntimeError("Missing build-host tool(s): " + ", ".join(missing))


def load_deps_lock():
    data = json.loads((ROOT / "tools" / "setup" / "deps.lock.json").read_text(encoding="utf-8"))
    return {s["name"]: s for s in data.get("sources", [])}


# ---- Stage 0: Third-party sources ----------------------------------------------------------------

def stage_sources(env, skip=False):
    if skip:
        say("\n[Stage 0] skipped (--skip-sources)")
        return
    say("\n[Stage 0] Staging third-party build sources")
    deps = load_deps_lock()
    dl = CACHE / "downloads"

    # 1. nxrecomp (with xc2ns2 profile + patches)
    nx_dst = ROOT / "third_party" / "nxrecomp"
    if not (nx_dst / "recomp" / "include" / "nxrecomp" / "ctx.h").is_file():
        spec = deps["nxrecomp"]
        tgz = download(spec["url"], dl / "nxrecomp.tar.gz", spec["sha256"])
        tmp = CACHE / "tmp_nxrecomp"
        extract_archive(tgz, tmp)
        src_root = find_single_root(tmp)
        if not (src_root / "recomp" / "include" / "nxrecomp" / "ctx.h").is_file():
            src_root = tmp
        if nx_dst.exists():
            shutil.rmtree(nx_dst)
        shutil.copytree(src_root, nx_dst, symlinks=True)
        shutil.rmtree(tmp, ignore_errors=True)
    say(f"  ok    nxrecomp -> {nx_dst}")

    # 2. Ryubing sources -> third_party/fefw-recomp/tools/shaders/third_party/ryubing
    ryu_dst = ROOT / "third_party" / "fefw-recomp" / "tools" / "shaders" / "third_party" / "ryubing"
    if not (ryu_dst / "src" / "Ryujinx.Graphics.Shader" / "Ryujinx.Graphics.Shader.csproj").is_file():
        spec = deps["ryubing"]
        tgz = download(spec["url"], dl / "ryubing.tar.gz", spec["sha256"])
        tmp = CACHE / "tmp_ryubing"
        extract_archive(tgz, tmp)
        ryu_src = find_single_root(tmp)
        if not (ryu_src / "src" / "Ryujinx.Common").is_dir():
            ryu_src = tmp / "ryubing"
        if ryu_dst.exists():
            shutil.rmtree(ryu_dst)
        (ryu_dst / "src").mkdir(parents=True, exist_ok=True)
        for proj in ("Ryujinx.Common", "Spv.Generator", "Ryujinx.Graphics.Shader"):
            shutil.copytree(
                ryu_src / "src" / proj,
                ryu_dst / "src" / proj,
                ignore=shutil.ignore_patterns("obj", "bin"),
            )
        for fname in ("Directory.Build.props", "Directory.Packages.props", "global.json", "nuget.config", "LICENSE.txt"):
            if (ryu_src / fname).is_file():
                shutil.copy2(ryu_src / fname, ryu_dst / fname)
        shutil.rmtree(tmp, ignore_errors=True)
    say(f"  ok    ryubing -> {ryu_dst}")


# ---- Stage 1: Native Linux spirv_harness ---------------------------------------------------------


def stage_harness(env):
    say("\n[Stage 2] Publishing native Linux self-contained spirv_harness")
    csproj = ROOT / "third_party" / "fefw-recomp" / "tools" / "shaders" / "harness" / "SpirvHarness.csproj"
    pub = CACHE / "spirv_harness"
    shutil.rmtree(pub, ignore_errors=True)
    run(
        [
            "dotnet",
            "publish",
            str(csproj),
            "-c",
            "Release",
            "-r",
            "linux-x64",
            "--self-contained",
            "true",
            "-p:PublishSingleFile=false",
            "-o",
            str(pub),
        ],
        env=env,
    )
    exe = pub / "spirv_harness"
    if not exe.is_file():
        raise RuntimeError(f"dotnet publish produced no {exe}")
    say(f"  ok    spirv_harness published -> {pub}")
    return pub


# ---- Stage 3: Build AppImage ---------------------------------------------------------------------

def stage_appimage(env, skip=False):
    launcher_dir = ROOT / "launcher"
    bundle_dir = launcher_dir / "src-tauri" / "target" / "release" / "bundle" / "appimage"
    if skip:
        imgs = sorted(bundle_dir.glob("*.AppImage"))
        if imgs:
            say(f"\n[Stage 3] reused AppImage (--skip-appimage): {imgs[-1]}")
            return imgs[-1]
        raise RuntimeError("--skip-appimage set, but no *.AppImage found")

    say("\n[Stage 3] Building xc2-launcher.AppImage")
    app_env = env.copy()
    app_env["NO_STRIP"] = "true"
    app_env["APPIMAGE_EXTRACT_AND_RUN"] = "1"
    run(["npm", "ci"], cwd=launcher_dir, env=app_env)
    run(["npx", "tauri", "build", "--bundles", "appimage"], cwd=launcher_dir, env=app_env)

    imgs = sorted(bundle_dir.glob("*.AppImage"), key=lambda p: p.stat().st_mtime)
    if not imgs:
        raise RuntimeError(f"tauri build produced no .AppImage in {bundle_dir}")
    img = imgs[-1]
    say(f"  ok    AppImage built ({img.stat().st_size / 1048576:.1f} MB) -> {img}")
    return img


# ---- Stage 4: Assemble package tree --------------------------------------------------------------

def copy_spirv_val(out_dir, env):
    src = Path(shutil.which("spirv-val", path=env.get("PATH")) or "")
    if not src.is_file():
        raise RuntimeError("spirv-val not found on PATH")
    dst_dir = out_dir / "tools" / "spirv-val"
    dst_dir.mkdir(parents=True, exist_ok=True)
    dst_bin = dst_dir / "spirv-val"
    shutil.copy2(src, dst_bin)
    os.chmod(dst_bin, 0o755)

    ldd = run(["ldd", str(src)], env=env, capture=True)
    copied_libs = []
    for line in ldd.stdout.splitlines():
        if "=>" not in line:
            continue
        left, right = line.split("=>", 1)
        soname = left.strip()
        target = right.strip().split(" ")[0]
        if "SPIRV-Tools" in soname and target.startswith("/") and Path(target).is_file():
            dst_lib = dst_dir / Path(target).name
            shutil.copy2(target, dst_lib)
            os.chmod(dst_lib, 0o755)
            copied_libs.append(dst_lib)
            # Ensure DT_NEEDED soname symlink exists if different from file name
            need_path = dst_dir / soname
            if not need_path.exists():
                os.symlink(dst_lib.name, need_path)

    run(["patchelf", "--set-rpath", "$ORIGIN", str(dst_bin)], env=env)
    for lib in copied_libs:
        run(["patchelf", "--set-rpath", "$ORIGIN", str(lib)], env=env)

    apache = ROOT / "licenses" / "Apache-2.0.txt"
    if not apache.is_file():
        raise RuntimeError(f"missing {apache}")
    head = (
        "spirv-val - part of SPIRV-Tools, https://github.com/KhronosGroup/SPIRV-Tools\n"
        "Copyright (c) The Khronos Group Inc. Licensed under the Apache License, Version 2.0.\n"
        "Redistributed with its SPIRV-Tools shared library so spirv_harness can validate\n"
        "translated shaders on systems without a Vulkan SDK installed.\n"
        "The full licence text follows.\n\n"
        + "-" * 80
        + "\n\n"
    )
    (dst_dir / "LICENSE.txt").write_text(head + apache.read_text(encoding="utf-8"), encoding="utf-8")
    say(f"  ok    spirv-val + {len(copied_libs)} SPIRV-Tools lib(s) -> {dst_dir}")


def copy_cxxfilt(out_dir, env):
    """Bundle GNU binutils c++filt and its private binutils shared libraries into tools/cxxfilt/."""
    src = Path(shutil.which("c++filt", path=env.get("PATH")) or "")
    if not src.is_file():
        raise RuntimeError("c++filt not found on PATH")
    dst_dir = out_dir / "tools" / "cxxfilt"
    dst_dir.mkdir(parents=True, exist_ok=True)
    dst_bin = dst_dir / "c++filt"
    shutil.copy2(src, dst_bin)
    os.chmod(dst_bin, 0o755)

    priv_prefixes = ("libbfd", "libsframe", "libctf", "libiberty", "libopcodes")
    ldd = run(["ldd", str(src)], env=env, capture=True)
    copied_libs = []
    for line in ldd.stdout.splitlines():
        if "=>" not in line:
            continue
        left, right = line.split("=>", 1)
        soname = left.strip()
        target = right.strip().split(" ")[0]
        if soname.startswith(priv_prefixes) and target.startswith("/") and Path(target).is_file():
            dst_lib = dst_dir / Path(target).name
            shutil.copy2(target, dst_lib)
            os.chmod(dst_lib, 0o755)
            copied_libs.append(dst_lib)
            need_path = dst_dir / soname
            if not need_path.exists():
                os.symlink(dst_lib.name, need_path)

    run(["patchelf", "--set-rpath", "$ORIGIN", str(dst_bin)], env=env)
    for lib in copied_libs:
        run(["patchelf", "--set-rpath", "$ORIGIN", str(lib)], env=env)

    gpl = ROOT / "LICENSE"
    if not gpl.is_file():
        raise RuntimeError(f"missing {gpl}")
    head = (
        "c++filt - part of GNU Binutils, https://www.gnu.org/software/binutils/\n"
        "Copyright (C) Free Software Foundation, Inc. Licensed under the GNU General Public License v3 or later.\n"
        "Redistributed with its private binutils shared libraries so setup can demangle\n"
        "C++ guest symbol names into xc2_boot.names without requiring binutils installed.\n"
        "The full licence text follows.\n\n"
        + "-" * 80
        + "\n\n"
    )
    (dst_dir / "LICENSE.txt").write_text(head + gpl.read_text(encoding="utf-8"), encoding="utf-8")
    say(f"  ok    c++filt + {len(copied_libs)} binutils lib(s) -> {dst_dir}")


def bundle_python(out_dir, env):
    dl = CACHE / "downloads"
    py_tgz = download(PYTHON_STANDALONE_URL, dl / "python-standalone-3.13.18-linux-x64.tar.gz", PYTHON_STANDALONE_SHA256)
    py_dir = out_dir / "tools" / "python"
    tmp = CACHE / "tmp_py"
    extract_archive(py_tgz, tmp)
    src_root = tmp / "python" if (tmp / "python" / "bin").is_dir() else find_single_root(tmp)
    if py_dir.exists():
        shutil.rmtree(py_dir)
    shutil.copytree(src_root, py_dir, symlinks=True)
    shutil.rmtree(tmp, ignore_errors=True)

    py_bin = py_dir / "bin" / "python3"
    if not py_bin.is_file():
        raise RuntimeError(f"relocatable python3 not found at {py_bin}")

    run([str(py_bin), "-m", "pip", "install", "--no-compile", "--no-warn-script-location", "capstone", "lz4", "zstandard"], env=env)

    site_cands = list((py_dir / "lib").glob("python*/site-packages"))
    if not site_cands:
        raise RuntimeError(f"site-packages missing under {py_dir / 'lib'}")
    site = site_cands[0]
    nxsrc = ROOT / "third_party" / "nxrecomp" / "recomp"
    for part in ("nxrecomp", "games"):
        src = nxsrc / part
        if not src.is_dir():
            raise RuntimeError(f"missing {src}")
        dst = site / part
        if dst.exists():
            shutil.rmtree(dst)
        shutil.copytree(src, dst)
    say(f"  ok    bundled Python 3.13 + wheels + nxrecomp -> {py_dir}")


def bundle_zig(out_dir):
    dl = CACHE / "downloads"
    zig_txz = download(ZIG_URL, dl / "zig-x86_64-linux-0.17.0.tar.xz", ZIG_SHA256)
    tmp = CACHE / "tmp_zig"
    extract_archive(zig_txz, tmp)
    src_root = find_single_root(tmp)
    zig_dst = out_dir / "tools" / "build" / "zig"
    if zig_dst.exists():
        shutil.rmtree(zig_dst)
    shutil.copytree(src_root, zig_dst, symlinks=True, ignore=shutil.ignore_patterns("doc"))
    shutil.rmtree(tmp, ignore_errors=True)
    os.chmod(zig_dst / "zig", 0o755)
    say(f"  ok    bundled Zig 0.17.0 -> {zig_dst}")


def find_appimagetool(env):
    hit = shutil.which("appimagetool", path=env.get("PATH"))
    if hit:
        return Path(hit), False
    plugin = Path.home() / ".cache" / "tauri" / "linuxdeploy-plugin-appimage.AppImage"
    if not plugin.is_file():
        raise RuntimeError(f"appimagetool not found on PATH and {plugin} is missing")
    extracted = CACHE / "linuxdeploy-plugin-appimage"
    tool = extracted / "usr" / "bin" / "appimagetool"
    if not tool.is_file():
        if extracted.exists():
            shutil.rmtree(extracted)
        tmp = CACHE / "tmp_ldpa"
        if tmp.exists():
            shutil.rmtree(tmp)
        tmp.mkdir(parents=True, exist_ok=True)
        run([str(plugin), "--appimage-extract"], cwd=tmp, env=env)
        shutil.move(str(tmp / "squashfs-root"), str(extracted))
        shutil.rmtree(tmp, ignore_errors=True)
    if not tool.is_file():
        raise RuntimeError(f"extracted {plugin} has no usr/bin/appimagetool")
    return tool, True


def assemble_appimage(env, appimage, harness_dir):
    conf = json.loads((ROOT / "launcher" / "src-tauri" / "tauri.conf.json").read_text(encoding="utf-8"))
    version = str(conf.get("version", "")).strip()
    if not version:
        raise RuntimeError("tauri.conf.json has no version")

    release_dir = ROOT / "xc2" / "build" / "release"
    release_dir.mkdir(parents=True, exist_ok=True)
    out_img = release_dir / f"xc2-launcher-{version}-x86_64.AppImage"
    say(f"\n[Stage 4] Bundling native tools into standalone AppImage -> {out_img}")

    extract_work = CACHE / "appdir_work"
    if extract_work.exists():
        shutil.rmtree(extract_work)
    extract_work.mkdir(parents=True, exist_ok=True)
    run([str(appimage), "--appimage-extract"], cwd=extract_work, env=env)
    appdir = extract_work / "squashfs-root"
    if not appdir.is_dir():
        raise RuntimeError(f"--appimage-extract did not create {appdir}")

    tools_root = appdir / "usr" / "share" / "xc2-tools"
    tools_root.mkdir(parents=True, exist_ok=True)

    # 1. Bundled native Linux tools (Python, Zig, spirv_harness, spirv-val, c++filt)
    bundle_python(tools_root, env)
    bundle_zig(tools_root)

    har_out = tools_root / "tools" / "spirv_harness"
    shutil.copytree(harness_dir, har_out, ignore=shutil.ignore_patterns("*.pdb"))
    os.chmod(har_out / "spirv_harness", 0o755)
    copy_spirv_val(tools_root, env)
    copy_cxxfilt(tools_root, env)

    # 2. Engine + support scripts + licences + optional shipped locales
    (tools_root / "engine").mkdir(parents=True, exist_ok=True)
    shutil.copy2(ROOT / "tools" / "setup" / "xc2_setup.py", tools_root / "engine" / "xc2_setup.py")
    shutil.copy2(ROOT / "config" / "nxrt.ini.in", tools_root / "engine" / "nxrt.ini.in")

    shutil.copy2(ROOT / "tools" / "report.py", tools_root / "tools" / "report.py")
    sc_out = tools_root / "tools" / "shader-cache"
    sc_out.mkdir(parents=True, exist_ok=True)
    for pyf in (ROOT / "tools" / "shader" / "cache").glob("*.py"):
        shutil.copy2(pyf, sc_out / pyf.name)

    (tools_root / "tools" / "shader").mkdir(parents=True, exist_ok=True)
    shutil.copy2(ROOT / "tools" / "shader" / "patch_ds_samplers.py", tools_root / "tools" / "shader" / "patch_ds_samplers.py")
    (tools_root / "tools" / "analysis").mkdir(parents=True, exist_ok=True)
    shutil.copy2(ROOT / "tools" / "analysis" / "nup_extract.py", tools_root / "tools" / "analysis" / "nup_extract.py")
    (tools_root / "tools" / "mods").mkdir(parents=True, exist_ok=True)
    shutil.copy2(ROOT / "tools" / "mods" / "exefs_patch.py", tools_root / "tools" / "mods" / "exefs_patch.py")

    loc_src = ROOT / "launcher" / "locales"
    if loc_src.is_dir():
        shutil.copytree(loc_src, tools_root / "locales", dirs_exist_ok=True)

    lic_dir = tools_root / "licenses"
    lic_dir.mkdir(parents=True, exist_ok=True)
    for rel in ("LICENSE", "THIRD_PARTY_NOTICES.md", "licenses/OFL-1.1.txt"):
        s = ROOT / rel
        if s.is_file():
            shutil.copy2(s, lic_dir / s.name)
    bundled_txt = (
        "XC2 NS2 recomp - standalone Linux AppImage\n"
        "==========================================\n\n"
        "Bundled native tools (usr/share/xc2-tools/tools):\n"
        "  tools/python         Python 3.13.18 (PSF) with capstone, lz4, zstandard, nxrecomp\n"
        "  tools/spirv_harness  Ryujinx's shader translator (MIT) on self-contained .NET 10\n"
        "  tools/spirv-val      SPIRV-Tools validator (Apache-2.0)\n"
        "  tools/cxxfilt        GNU binutils c++filt (GPL-3.0-or-later): demangles the lift's symbol names\n"
        "  tools/build/zig      Zig 0.17.0 (MIT) + bundled LLVM/lld/libc++ (Apache-2.0 WITH LLVM-exception)\n\n"
        "Runtime DLLs and recomp sources are fetched from GitHub Releases into\n"
        "$XDG_DATA_HOME/xc2-ns2-recomp (~/.local/share/xc2-ns2-recomp).\n"
    )
    (lic_dir / "BUNDLED_TOOLS.txt").write_text(bundled_txt, encoding="utf-8")

    # 3. Repack AppDir into standalone AppImage
    if out_img.exists():
        out_img.unlink()
    tool, _ = find_appimagetool(env)
    pack_env = env.copy()
    pack_env["ARCH"] = "x86_64"
    pack_env["APPIMAGE_EXTRACT_AND_RUN"] = "1"
    run([str(tool), str(appdir), str(out_img)], env=pack_env)
    if not out_img.is_file():
        raise RuntimeError(f"appimagetool did not produce {out_img}")
    os.chmod(out_img, 0o755)
    digest = sha256_file(out_img)
    (release_dir / (out_img.name + ".sha256")).write_text(f"{digest}  {out_img.name}\n", encoding="utf-8")
    say(f"  ok    AppImage {out_img.name} ({out_img.stat().st_size / 1048576:.1f} MB) sha256={digest}")
    return out_img


# ---- Stage 5: Verify standalone AppImage ---------------------------------------------------------

def verify_linux_appimage(appimage_path, env):
    say(f"\n[Stage 5] Verifying standalone AppImage: {appimage_path}")
    with tempfile.TemporaryDirectory(prefix="xc2-appimage-verify-") as td:
        td_path = Path(td)
        run([str(appimage_path), "--appimage-extract"], cwd=td_path, env=env)
        appdir = td_path / "squashfs-root"
        tools_root = appdir / "usr" / "share" / "xc2-tools"

        sentinels = [
            "engine/xc2_setup.py",
            "engine/nxrt.ini.in",
            "tools/python/bin/python3",
            "tools/build/zig/zig",
            "tools/spirv_harness/spirv_harness",
            "tools/spirv-val/spirv-val",
            "tools/cxxfilt/c++filt",
            "tools/report.py",
            "tools/shader-cache/build_cache.py",
            "tools/shader/patch_ds_samplers.py",
            "tools/analysis/nup_extract.py",
            "tools/mods/exefs_patch.py",
        ]
        for rel in sentinels:
            p = tools_root / rel
            if not p.is_file():
                raise RuntimeError(f"AppImage verification failed: missing usr/share/xc2-tools/{rel}")
        for exe in ("tools/python/bin/python3", "tools/build/zig/zig", "tools/spirv_harness/spirv_harness", "tools/spirv-val/spirv-val", "tools/cxxfilt/c++filt"):
            if not os.access(tools_root / exe, os.X_OK):
                raise RuntimeError(f"AppImage verification failed: {exe} is not executable")

        clean_env = {
            "PATH": "/usr/bin:/bin",
            "HOME": env.get("HOME", "/tmp"),
            "XC2_TOOLS_DIR": str(tools_root / "tools"),
        }
        py = tools_root / "tools" / "python" / "bin" / "python3"
        run([str(py), "-c", "import capstone, lz4.block, zstandard, nxrecomp; print('py ok')"], env=clean_env)
        run([str(tools_root / "tools" / "spirv-val" / "spirv-val"), "--version"], env=clean_env)
        cxx_res = subprocess.run(
            [str(tools_root / "tools" / "cxxfilt" / "c++filt"), "-p"],
            input="_ZN5movie12MediaDecoder4StopEv\n",
            env=clean_env,
            capture_output=True,
            text=True,
        )
        if cxx_res.returncode != 0 or cxx_res.stdout.strip() != "movie::MediaDecoder::Stop":
            raise RuntimeError(
                f"c++filt smoke test failed (rc={cxx_res.returncode}): {cxx_res.stdout!r} {cxx_res.stderr!r}"
            )
        say("  ok    c++filt demangle check")
        har_res = run([str(tools_root / "tools" / "spirv_harness" / "spirv_harness"), "--help"], env=clean_env, check=False, capture=True)
        if har_res.returncode not in (0, 2) or "usage: spirv_harness" not in (har_res.stdout or ""):
            raise RuntimeError(f"spirv_harness smoke test failed (rc={har_res.returncode}): {har_res.stdout}")
        say("  ok    spirv_harness usage check")

        # Verify Zig compiles a minimal Windows C++ object
        zig = tools_root / "tools" / "build" / "zig" / "zig"
        stub_cpp = td_path / "smoke.cpp"
        stub_cpp.write_text("extern \"C\" int xc2_smoke(int x) { return x + 1; }\n", encoding="ascii")
        run([str(zig), "c++", "-target", "x86_64-windows-gnu", "-std=c++20", "-c", str(stub_cpp), "-o", str(td_path / "smoke.o")], env=clean_env)
        say("  ok    zig x86_64-windows-gnu compile check")

        # Verify xc2_setup.py --check-manifest --package detects XC2_TOOLS_DIR + fake upstream runtime payload
        fake_repo = td_path / "app"
        (fake_repo / "runtime").mkdir(parents=True)
        (fake_repo / "runtime" / "xc2_rt.dll").write_bytes(b"MZ")
        (fake_repo / "runtime" / "xc2_rt.lib").write_bytes(b"!<arch>\n")
        res = run(
            [
                str(py),
                str(tools_root / "engine" / "xc2_setup.py"),
                "--check-manifest",
                "--repo",
                str(fake_repo),
                "--install",
                str(td_path / "inst"),
                "--package",
            ],
            env=clean_env,
            capture=True,
        )
        manifest = json.loads(res.stdout)
        if manifest.get("mode") != "package":
            raise RuntimeError(f"xc2_setup.py --check-manifest did not report package mode: {manifest}")
        say("  ok    xc2_setup.py --check-manifest with XC2_TOOLS_DIR")


def main():
    ap = argparse.ArgumentParser(description="Build the standalone Linux AppImage.")
    ap.add_argument("--skip-sources", action="store_true", help="skip Stage 0 third-party source staging")
    ap.add_argument("--skip-appimage", action="store_true", help="reuse an existing AppImage from bundle/appimage")
    a = ap.parse_args()

    env = build_env()
    require_tools(env)
    CACHE.mkdir(parents=True, exist_ok=True)

    stage_sources(env, skip=a.skip_sources)
    harness_dir = stage_harness(env)
    appimage = stage_appimage(env, skip=a.skip_appimage)
    out_img = assemble_appimage(env, appimage, harness_dir)
    verify_linux_appimage(out_img, env)
    say(f"\nStandalone Linux AppImage ready: {out_img}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

