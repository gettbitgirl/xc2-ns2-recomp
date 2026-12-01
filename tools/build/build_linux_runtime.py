#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Cross-compile the Windows x64 runtime (xc2_rt.dll + xc2_rt.lib + FFmpeg DLLs) on Linux for development.

    python3 tools/build/build_linux_runtime.py
    python3 tools/build/build_linux_runtime.py --out-dir ~/.local/share/xc2-ns2-recomp/repository/app/runtime

Build host prerequisites:
    clang-cl, lld-link, llvm-lib, llvm-mt, llvm-rc, llvm-nm, cmake, ninja, nasm, patch, git, xwin.
"""
import argparse
import concurrent.futures
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CACHE = ROOT / "xc2" / "build" / "release" / "linux-cache"

# Pinned third-party runtime & bundled tool versions
OGG_URL = "https://downloads.xiph.org/releases/ogg/libogg-1.3.5.tar.gz"
OGG_SHA256 = "0eb4b4b9420a0f51db142ba3f9c64b333f826532dc0f48c6410ae51f4799b664"

VORBIS_URL = "https://downloads.xiph.org/releases/vorbis/libvorbis-1.3.7.tar.gz"
VORBIS_SHA256 = "0e982409a9c3fc82ee06e08205b1355e5c6aa4c36bca58146ef399621b0ce5ab"

LIBVPX_URL = "https://github.com/webmproject/libvpx/archive/refs/tags/v1.16.0.tar.gz"
LIBVPX_SHA256 = "7a479a3c66b9f5d5542a4c6a1b7d3768a983b1e5c14c60a9396edc9b649e015c"

FFMPEG_URLS = [
    (
        "ffmpeg-master-latest-win64-gpl-shared.zip",
        "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-win64-gpl-shared.zip",
    ),
    (
        "ffmpeg-n8.1-latest-win64-gpl-shared-8.1.zip",
        "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-n8.1-latest-win64-gpl-shared-8.1.zip",
    ),
]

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
        "clang-cl",
        "lld-link",
        "llvm-lib",
        "llvm-mt",
        "llvm-rc",
        "llvm-nm",
        "cmake",
        "ninja",
        "nasm",
        "patch",
        "git",
        "xwin",
    ]
    missing = [t for t in needed if not shutil.which(t, path=env.get("PATH"))]
    if missing:
        raise RuntimeError("Missing build-host tool(s): " + ", ".join(missing))


def load_deps_lock():
    data = json.loads((ROOT / "tools" / "setup" / "deps.lock.json").read_text(encoding="utf-8"))
    return {s["name"]: s for s in data.get("sources", [])}




def stage_texture_sources(env, skip=False):
    if skip:
        say("\n[Stage 0] skipped (--skip-sources)")
        return
    say("\n[Stage 0] Staging texture third-party sources")
    deps = load_deps_lock()
    tex_tp = ROOT / "third_party" / "fefw-recomp" / "tools" / "textures" / "third_party"
    tex_tp.mkdir(parents=True, exist_ok=True)
    for key, dirname in (("astc-encoder", "astc-encoder"), ("bc7enc_rdo", "bc7enc_rdo")):
        spec = deps[key]
        dst = tex_tp / dirname
        if not dst.exists():
            run(["git", "clone", spec["url"], str(dst)], env=env)
            run(["git", "-C", str(dst), "checkout", spec["ref"]], env=env)
        say(f"  ok    {key} ({spec['ref']}) -> {dst}")


# ---- Stage 1: Cross-compile Windows x64 xc2_rt.dll + media deps ---------------------------------

def _ensure_xwin_case_symlinks(xwin_dir):
    """Add symlinks inside xwin include dirs for any mixed-case #include in xc2/ or third_party/."""
    inc_dirs = [
        xwin_dir / "crt" / "include",
        xwin_dir / "sdk" / "include" / "ucrt",
        xwin_dir / "sdk" / "include" / "um",
        xwin_dir / "sdk" / "include" / "shared",
        xwin_dir / "sdk" / "include" / "winrt",
        xwin_dir / "sdk" / "include" / "cppwinrt",
    ]
    by_low = {}
    for d in inc_dirs:
        if not d.is_dir():
            continue
        for p in d.rglob("*"):
            if p.is_file() or p.is_symlink():
                rel = p.relative_to(d).as_posix()
                by_low.setdefault(rel.lower(), []).append((d, rel, p))

    inc_re = re.compile(r'^\s*#\s*include\s*[<"]([^>"]+)[>"]', re.MULTILINE)
    added = 0
    for tree in (ROOT / "xc2", ROOT / "third_party" / "fefw-recomp"):
        if not tree.is_dir():
            continue
        for src in tree.rglob("*"):
            if src.suffix.lower() not in (".c", ".cpp", ".cc", ".h", ".hpp", ".rc"):
                continue
            try:
                txt = src.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            for m in inc_re.findall(txt):
                norm = m.replace("\\", "/")
                low = norm.lower()
                if low not in by_low:
                    continue
                if any((d / norm).exists() for d, _, _ in by_low[low]):
                    continue
                d, _, target = by_low[low][0]
                link = d / norm
                link.parent.mkdir(parents=True, exist_ok=True)
                if not link.exists():
                    os.symlink(os.path.relpath(target, link.parent), link)
                    by_low[low].append((d, norm, link))
                    added += 1
    if added:
        say(f"  ok    added {added} case-folding header symlink(s) in {xwin_dir}")


def ensure_xwin(env):
    xwin_dir = CACHE / "xwin"
    if not (xwin_dir / "crt" / "include").is_dir() or not (xwin_dir / "sdk" / "include" / "um").is_dir():
        say("  splatting Windows SDK / CRT with xwin...")
        xwin_cache = CACHE / "xwin-dl"
        xwin_cache.mkdir(parents=True, exist_ok=True)
        run(
            [
                "xwin",
                "--accept-license",
                "--arch",
                "x86_64",
                "--cache-dir",
                str(xwin_cache),
                "splat",
                "--include-debug-libs",
                "--output",
                str(xwin_dir),
            ],
            env=env,
        )
    _ensure_xwin_case_symlinks(xwin_dir)
    env["XWIN_DIR"] = str(xwin_dir)
    say(f"  ok    XWIN_DIR -> {xwin_dir}")
    return xwin_dir


def build_vorbis_static(env, toolchain_file, jobs):
    install = CACHE / "vorbis-install"
    if (install / "lib" / "vorbis.lib").is_file() and (install / "lib" / "ogg.lib").is_file():
        say(f"  ok    ogg.lib + vorbis.lib cached -> {install}")
        return install

    dl = CACHE / "downloads"
    ogg_tgz = download(OGG_URL, dl / "ogg-1.3.5.tar.gz", OGG_SHA256)
    vorbis_tgz = download(VORBIS_URL, dl / "vorbis-1.3.7.tar.gz", VORBIS_SHA256)

    ogg_src_wrap = CACHE / "src" / "ogg"
    extract_archive(ogg_tgz, ogg_src_wrap)
    ogg_src = find_single_root(ogg_src_wrap)
    ogg_bld = CACHE / "build" / "ogg"
    shutil.rmtree(ogg_bld, ignore_errors=True)
    run(
        [
            "cmake",
            "-S",
            str(ogg_src),
            "-B",
            str(ogg_bld),
            "-G",
            "Ninja",
            f"-DCMAKE_TOOLCHAIN_FILE={toolchain_file}",
            "-DCMAKE_BUILD_TYPE=Release",
            "-DBUILD_SHARED_LIBS=OFF",
            "-DBUILD_TESTING=OFF",
            "-DINSTALL_DOCS=OFF",
            "-DCMAKE_POLICY_VERSION_MINIMUM=3.5",
            "-DCMAKE_MSVC_RUNTIME_LIBRARY=MultiThreaded",
            f"-DCMAKE_INSTALL_PREFIX={install}",
        ],
        env=env,
    )
    run(["cmake", "--build", str(ogg_bld), "--parallel", str(jobs)], env=env)
    run(["cmake", "--install", str(ogg_bld)], env=env)

    vorbis_src_wrap = CACHE / "src" / "vorbis"
    extract_archive(vorbis_tgz, vorbis_src_wrap)
    vorbis_src = find_single_root(vorbis_src_wrap)
    vorbis_bld = CACHE / "build" / "vorbis"
    shutil.rmtree(vorbis_bld, ignore_errors=True)
    run(
        [
            "cmake",
            "-S",
            str(vorbis_src),
            "-B",
            str(vorbis_bld),
            "-G",
            "Ninja",
            f"-DCMAKE_TOOLCHAIN_FILE={toolchain_file}",
            "-DCMAKE_BUILD_TYPE=Release",
            "-DBUILD_SHARED_LIBS=OFF",
            "-DBUILD_TESTING=OFF",
            "-DCMAKE_POLICY_VERSION_MINIMUM=3.5",
            "-DCMAKE_MSVC_RUNTIME_LIBRARY=MultiThreaded",
            f"-DCMAKE_PREFIX_PATH={install}",
            f"-DOGG_INCLUDE_DIR={install / 'include'}",
            f"-DOGG_LIBRARY={install / 'lib' / 'ogg.lib'}",
            f"-DCMAKE_INSTALL_PREFIX={install}",
        ],
        env=env,
    )
    run(["cmake", "--build", str(vorbis_bld), "--parallel", str(jobs)], env=env)
    run(["cmake", "--install", str(vorbis_bld)], env=env)
    if not (install / "lib" / "vorbis.lib").is_file() or not (install / "lib" / "ogg.lib").is_file():
        raise RuntimeError("ogg/vorbis static build did not produce ogg.lib + vorbis.lib")
    say(f"  ok    ogg.lib + vorbis.lib built -> {install}")
    return install


def build_libvpx_static(env, xwin_dir, jobs):
    install = CACHE / "vpx-install"
    if (install / "lib" / "vpx.lib").is_file() and (install / "include" / "vpx" / "vpx_decoder.h").is_file():
        say(f"  ok    vpx.lib cached -> {install}")
        return install

    dl = CACHE / "downloads"
    vpx_tgz = download(LIBVPX_URL, dl / "libvpx-1.16.0.tar.gz", LIBVPX_SHA256)
    vpx_src_wrap = CACHE / "src" / "libvpx"
    extract_archive(vpx_tgz, vpx_src_wrap)
    vpx_src = find_single_root(vpx_src_wrap)
    vpx_bld = CACHE / "build" / "libvpx"
    shutil.rmtree(vpx_bld, ignore_errors=True)
    vpx_bld.mkdir(parents=True, exist_ok=True)

    cfg_env = env.copy()
    cfg_env["AS"] = "nasm"
    run(
        [
            str(vpx_src / "configure"),
            "--target=x86_64-win64-vs17",
            "--enable-static-msvcrt",
            "--disable-examples",
            "--disable-tools",
            "--disable-docs",
            "--disable-unit-tests",
            "--disable-vp8-encoder",
            "--disable-vp9-encoder",
        ],
        cwd=vpx_bld,
        env=cfg_env,
    )
    # Generate config headers + vpx.vcxproj without invoking MSBuild
    run(["make", "-j1", "vpx_config.h", "vpx_config.asm", "vpx_scale_rtcd.h", "vpx_dsp_rtcd.h", "vp8_rtcd.h", "vp9_rtcd.h", "vpx_version.h", "vpx.vcxproj"], cwd=vpx_bld, env=cfg_env)

    vcxproj = vpx_bld / "vpx.vcxproj"
    if not vcxproj.is_file():
        raise RuntimeError("libvpx configure/make did not generate vpx.vcxproj")

    tree = ET.parse(vcxproj)
    ns = {"ms": "http://schemas.microsoft.com/developer/msbuild/2003"}
    c_sources = []
    asm_sources = []
    for elem in tree.findall(".//ms:ClCompile", ns):
        inc = elem.attrib.get("Include", "").replace("\\", "/")
        if inc.endswith(".c"):
            c_sources.append(inc)
    for tag in ("YASM", "NASM", "CustomBuild"):
        for elem in tree.findall(f".//ms:{tag}", ns):
            inc = elem.attrib.get("Include", "").replace("\\", "/")
            if inc.endswith(".asm"):
                asm_sources.append(inc)
    if not c_sources:
        raise RuntimeError("vpx.vcxproj listed no C sources")

    xwin_inc = [
        f"-imsvc{xwin_dir / 'crt' / 'include'}",
        f"-imsvc{xwin_dir / 'sdk' / 'include' / 'ucrt'}",
        f"-imsvc{xwin_dir / 'sdk' / 'include' / 'um'}",
        f"-imsvc{xwin_dir / 'sdk' / 'include' / 'shared'}",
    ]
    common_inc = [f"-I{vpx_bld}", f"-I{vpx_src}"]
    obj_root = vpx_bld / "objs"
    obj_root.mkdir(parents=True, exist_ok=True)
    tasks = []
    objs = []

    def resolve_src(rel):
        p1 = vpx_bld / rel
        if p1.is_file():
            return p1
        p2 = vpx_src / rel
        if p2.is_file():
            return p2
        raise FileNotFoundError(f"libvpx source not found: {rel}")

    for rel in c_sources:
        src = resolve_src(rel)
        safe = rel.lstrip("./").replace("/", "__")
        obj = obj_root / (safe + ".obj")
        objs.append(obj)
        low = src.name.lower()
        isa = []
        if "avx512" in low:
            isa = ["-mavx512f", "-mavx512cd", "-mavx512bw", "-mavx512dq", "-mavx512vl"]
        elif "avx2" in low:
            isa = ["-mavx2"]
        elif "_avx" in low:
            isa = ["-mavx"]
        elif "sse4" in low:
            isa = ["-msse4.2"]
        elif "ssse3" in low:
            isa = ["-mssse3"]
        elif "sse3" in low:
            isa = ["-msse3"]
        cmd = [
            "clang-cl",
            "--target=x86_64-pc-windows-msvc",
            "-fms-compatibility-version=19.44",
            "/MT",
            "/O2",
            "/Brepro",
            "/nologo",
            "/W0",
            "-D_CRT_SECURE_NO_WARNINGS",
            *isa,
            *xwin_inc,
            *common_inc,
            "/c",
            str(src),
            f"/Fo{obj}",
        ]
        tasks.append(cmd)

    for rel in asm_sources:
        src = resolve_src(rel)
        safe = rel.lstrip("./").replace("/", "__")
        obj = obj_root / (safe + ".obj")
        objs.append(obj)
        cmd = [
            "nasm",
            "-f",
            "win64",
            "-I" + str(vpx_bld) + "/",
            "-I" + str(vpx_src) + "/",
            "-o",
            str(obj),
            str(src),
        ]
        tasks.append(cmd)

    say(f"  compiling {len(c_sources)} C + {len(asm_sources)} ASM units for vpx.lib ({jobs} jobs)...")

    def run_one(cmd):
        res = subprocess.run(cmd, env=env, capture_output=True, text=True)
        if res.returncode != 0:
            return res.returncode, " ".join(cmd) + "\n" + res.stdout + res.stderr
        return 0, ""

    with concurrent.futures.ThreadPoolExecutor(max_workers=jobs) as ex:
        for rc, err in ex.map(run_one, tasks):
            if rc != 0:
                raise RuntimeError("libvpx compile failed:\n" + err)

    (install / "lib").mkdir(parents=True, exist_ok=True)
    (install / "include" / "vpx").mkdir(parents=True, exist_ok=True)
    vpx_lib = install / "lib" / "vpx.lib"
    vpx_lib.unlink(missing_ok=True)
    rsp = vpx_bld / "vpx_lib.rsp"
    rsp.write_text("\n".join(f'"{o}"' for o in objs) + "\n", encoding="utf-8")
    run(["llvm-lib", "/nologo", f"/OUT:{vpx_lib}", f"@{rsp}"], env=env)
    for h in (vpx_src / "vpx").glob("*.h"):
        shutil.copy2(h, install / "include" / "vpx" / h.name)
    for h in ("vpx_config.h", "vpx_version.h"):
        if (vpx_bld / h).is_file():
            shutil.copy2(vpx_bld / h, install / "include" / "vpx" / h)
    say(f"  ok    vpx.lib built ({vpx_lib.stat().st_size / 1048576:.1f} MB) -> {install}")
    return install


def ensure_ffmpeg(env, allow_no_ffmpeg=False):
    override = env.get("NXRT_FFMPEG_DIR", "").strip()
    if override and Path(override, "lib", "avcodec.lib").is_file():
        say(f"  ok    FFmpeg from NXRT_FFMPEG_DIR -> {override}")
        return Path(override)

    ff_root = CACHE / "ffmpeg"
    if ff_root.is_dir():
        existing = list(ff_root.glob("**/lib/avcodec.lib"))
        if existing:
            found = existing[0].parent.parent
            say(f"  ok    FFmpeg cached -> {found}")
            return found

    if allow_no_ffmpeg:
        say("  skip  FFmpeg (--allow-no-ffmpeg)")
        return None

    dl = CACHE / "downloads"
    last_err = None
    for fname, url in FFMPEG_URLS:
        try:
            z = download(url, dl / fname)
            tmp = CACHE / "ffmpeg"
            extract_archive(z, tmp)
            libs = list(tmp.glob("**/lib/avcodec.lib"))
            if not libs:
                raise RuntimeError(f"FFmpeg zip {fname} contains no lib/avcodec.lib")
            found = libs[0].parent.parent
            say(f"  ok    FFmpeg downloaded -> {found}")
            return found
        except Exception as exc:
            last_err = exc
    raise RuntimeError(f"Could not obtain FFmpeg Win64 GPL shared build: {last_err}")


def stage_runtime_dll(env, jobs, allow_no_ffmpeg=False):
    say("\n[Stage 1] Cross-compiling xc2_rt.dll + xc2_rt.lib (Windows x64 MSVC via clang-cl + xwin)")
    xwin_dir = ensure_xwin(env)
    toolchain = ROOT / "tools" / "build" / "cmake" / "xwin-msvc.cmake"
    vorbis_dir = build_vorbis_static(env, toolchain, jobs)
    vpx_dir = build_libvpx_static(env, xwin_dir, jobs)
    ffmpeg_dir = ensure_ffmpeg(env, allow_no_ffmpeg=allow_no_ffmpeg)

    deps_dir = CACHE / "nxrt-deps"
    deps_dir.mkdir(parents=True, exist_ok=True)
    bld = ROOT / "xc2" / "build" / "release" / "dll"
    cfg_cmd = [
        "cmake",
        "-S",
        str(ROOT / "xc2" / "release"),
        "-B",
        str(bld),
        "-G",
        "Ninja",
        f"-DCMAKE_TOOLCHAIN_FILE={toolchain}",
        "-DCMAKE_BUILD_TYPE=Release",
        f"-DNXRT_DEPS_DIR={deps_dir}",
        f"-DNXRT_VORBIS_ROOT={vorbis_dir}",
        f"-DNXRT_LIBVPX_ROOT={vpx_dir}",
    ]
    if ffmpeg_dir:
        cfg_cmd.append(f"-DNXRT_FFMPEG_DIR={ffmpeg_dir}")
    cfg_res = run(cfg_cmd, env=env, capture=True)
    print(cfg_res.stdout, end="", flush=True)
    if "nxrt: libvpx " not in cfg_res.stdout or "nxrt: libvorbis " not in cfg_res.stdout:
        raise RuntimeError("CMake configure did not detect both libvpx and libvorbis!")
    if ffmpeg_dir and "nxrt: hardware movie decoder from FFmpeg" not in cfg_res.stdout:
        raise RuntimeError("CMake configure did not detect FFmpeg!")
    run(["cmake", "--build", str(bld), "--target", "xc2_rt", "--parallel", str(jobs)], env=env)

    dll = bld / "xc2_rt.dll"
    lib = bld / "xc2_rt.lib"
    if not dll.is_file() or not lib.is_file():
        raise RuntimeError(f"xc2_rt.dll / xc2_rt.lib missing after build in {bld}")
    say(f"  ok    xc2_rt.dll ({dll.stat().st_size / 1048576:.1f} MB) + xc2_rt.lib")
    return dll, lib, ffmpeg_dir


def main():
    ap = argparse.ArgumentParser(description="Cross-compile Windows x64 xc2_rt.dll + xc2_rt.lib on Linux.")
    ap.add_argument("--jobs", type=int, default=max(2, (os.cpu_count() or 4) - 1), help="parallel build jobs")
    ap.add_argument("--skip-sources", action="store_true", help="skip staging astc-encoder / bc7enc_rdo")
    ap.add_argument("--allow-no-ffmpeg", action="store_true", help="allow building without FFmpeg shared DLLs")
    ap.add_argument(
        "--out-dir",
        type=Path,
        default=ROOT / "xc2" / "build" / "release" / "runtime-win64",
        help="directory to copy xc2_rt.dll, xc2_rt.lib, and FFmpeg DLLs into",
    )
    a = ap.parse_args()

    env = build_env()
    require_tools(env)
    CACHE.mkdir(parents=True, exist_ok=True)

    stage_texture_sources(env, skip=a.skip_sources)
    dll, lib, ffmpeg_dir = stage_runtime_dll(env, a.jobs, allow_no_ffmpeg=a.allow_no_ffmpeg)

    out_dir = a.out_dir.expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(dll, out_dir / "xc2_rt.dll")
    shutil.copy2(lib, out_dir / "xc2_rt.lib")
    if ffmpeg_dir:
        for pat in ("avcodec-*.dll", "avformat-*.dll", "avutil-*.dll", "swresample-*.dll", "swscale-*.dll"):
            for f in (ffmpeg_dir / "bin").glob(pat):
                shutil.copy2(f, out_dir / f.name)

    say(f"\nWindows runtime ready -> {out_dir}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
