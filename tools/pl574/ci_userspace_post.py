#!/usr/bin/env python3
"""Post-process macOS CI userland payloads for TB710FU (signature 4 KiB pages + CDHashes + tar).

Runs only on GitHub macOS runners after OPDTouchControl build_and_install.sh.
No hardware or device access.
"""
import argparse
import hashlib
import json
from pathlib import Path
import plistlib
import re
import subprocess
import tarfile

MACHO_MAGICS = (b"\xcf\xfa\xed\xfe", b"\xca\xfe\xba\xbe", b"\xbe\xba\xfe\xca", b"\xce\xfa\xed\xfe")
FW_URL = ("https://raw.githubusercontent.com/MeteoricmeteorLL/tb710fu-linux/"
          "16e800d4f6e5cf4a8517900a9e11eec0ebc91bd3/firmware/tb710fu-firmware-20261005.tar.gz")
FW_MD5 = "c29a0af246551ea07983cdcc5876315f"
ACF_MD5 = "7ba6173fedee5eaea1a1e41a2164bb88"


def run(args):
    try:
        return subprocess.run([str(a) for a in args], check=True, text=True, capture_output=True)
    except subprocess.CalledProcessError as e:
        raise RuntimeError(
            f"Command failed ({e.returncode}): {' '.join(str(a) for a in e.cmd)}\n"
            f"stdout:\n{e.stdout}\nstderr:\n{e.stderr}"
        )


def is_macho(path):
    if not path.is_file() or path.is_symlink():
        return False
    with path.open("rb") as f:
        head = f.read(4)
    return head in MACHO_MAGICS


def codesign_info(path):
    p = run(["codesign", "--display", "--verbose=4", str(path)])
    text = (p.stdout or "") + "\n" + (p.stderr or "")
    m = re.search(r"(?m)^CDHash=([0-9a-fA-F]{40})\s*$", text)
    if not m:
        raise SystemExit(f"No CDHash for {path}:\n{text}")
    ident = re.search(r"(?m)^Identifier=([^\r\n]+)$", text)
    pages = re.search(r"(?m)^Page size=(\d+)\s*$", text)
    return m.group(1).lower(), (ident.group(1).strip() if ident else None), (int(pages.group(1)) if pages else None)


def sha256_file(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--work", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    args = ap.parse_args()
    work = args.work.resolve()
    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=True)

    app = work / "OPDTouchControl.app"
    assert app.is_dir(), f"missing built app: {app}"

    appex = app / "Contents/PlugIns/OPDTouchControlWidget.appex"
    appex_exe = appex / "Contents/MacOS/OPDTouchControlWidget"
    guard = app / "Contents/MacOS/tb710fu-audiomxd-guard"
    app_exe = app / "Contents/MacOS/OPDTouchControl"
    widget_ent = work / "widget.entitlements"
    assert widget_ent.is_file(), f"missing widget entitlements: {widget_ent}"

    print("==> Re-signing nested binaries inside-out with 4096-byte code signature pages")

    # 1) Standalone nested helper daemon inside Contents/MacOS
    if guard.is_file():
        run(["codesign", "--force", "--sign", "-", "--pagesize", "4096",
             "--identifier", "org.unixnu.opd-audio-idle", str(guard)])
        run(["codesign", "--verify", "--strict", str(guard)])

    # 2) Widget .appex bundle (re-signs its Mach-O + regenerates its CodeResources)
    assert appex.is_dir() and appex_exe.is_file()
    run(["codesign", "--force", "--sign", "-", "--pagesize", "4096",
         "--identifier", "org.unixnu.OPDTouchControl.Widget",
         "--entitlements", str(widget_ent), str(appex)])
    run(["codesign", "--verify", "--strict", str(appex)])

    # 3) Outer .app bundle LAST (signs main Mach-O with 4096 pages + regenerates outer CodeResources)
    run(["codesign", "--force", "--sign", "-", "--pagesize", "4096",
         "--identifier", "org.unixnu.OPDTouchControl", str(app)])
    run(["codesign", "--verify", "--deep", "--strict", "--verbose=4", str(app)])

    # Collect CDHashes of all Mach-Os and assert 4 KiB page size on the 3 executable binaries
    machos = sorted((p for p in app.rglob("*") if is_macho(p)),
                    key=lambda p: p.as_posix())
    assert machos, "no Mach-O files found in OPDTouchControl.app"

    entries = {}
    all_hashes = set()
    for mpath in machos:
        rel = mpath.relative_to(app).as_posix()
        cdhash, ident, page_size = codesign_info(mpath)
        if mpath in (guard, appex_exe, app_exe):
            assert page_size == 4096, f"Expected 4096 page size for {rel}, got {page_size}"
        entries[rel] = {"cdhash": cdhash, "sha256": sha256_file(mpath), "identifier": ident, "page_size": page_size}
        all_hashes.add(cdhash)
        print(f"  {rel}: cdhash={cdhash} page_size={page_size} id={ident}")

    # Power mode governor bridge daemon
    power_bin = out / "power-mode"
    run(["clang", "-Wall", "-Wextra", "-Werror", "-O2", "-fblocks",
         "-framework", "IOKit", "-framework", "CoreFoundation",
         "tools/tb710fu-controls/power-mode.c", "-o", str(power_bin)])
    run(["codesign", "--force", "--sign", "-", "--pagesize", "4096",
         "--identifier", "org.unixnu.tb710fu.power-mode", str(power_bin)])
    run(["codesign", "--verify", "--strict", str(power_bin)])
    power_cdhash, _, power_pages = codesign_info(power_bin)
    entries["__power_mode__"] = {"cdhash": power_cdhash, "sha256": sha256_file(power_bin),
                                 "identifier": "org.unixnu.tb710fu.power-mode", "page_size": power_pages}
    all_hashes.add(power_cdhash)

    # Pack .app contents (Contents/... at tar root, matching opd-setup.sh's -C /Applications/OPDTouchControl.app).
    app_tar = out / "OPDTouchControl.app.tar"
    run(["tar", "-cf", str(app_tar), "-C", str(work / "OPDTouchControl.app"), "Contents"])

    # Fetch vendor ACF calibration profile (MD5-pinned; never committed to git).
    fw_tgz = work / "firmware.tar.gz"
    run(["curl", "-fsSL", "--retry", "3", "--retry-delay", "3", "-o", str(fw_tgz), FW_URL])
    fw_md5 = hashlib.md5(fw_tgz.read_bytes()).hexdigest()
    if fw_md5 != FW_MD5:
        raise SystemExit(f"firmware tar md5 mismatch: {fw_md5}")
    acf_bytes = None
    with tarfile.open(fw_tgz, "r:gz") as tf:
        member = next((m for m in tf.getmembers() if m.name.endswith("awinic/aw88461_tb710fu.bin") and m.isfile()), None)
        if member is not None:
            acf_bytes = tf.extractfile(member).read()
    assert acf_bytes is not None and len(acf_bytes) == 3504
    acf_md5 = hashlib.md5(acf_bytes).hexdigest()
    if acf_md5 != ACF_MD5:
        raise SystemExit(f"ACF md5 mismatch: {acf_md5}")
    (out / "aw88461_tb710fu.bin").write_bytes(acf_bytes)

    summary = {
        "cdhashes": sorted(all_hashes),
        "files": entries,
        "app_tar_sha256": sha256_file(app_tar),
        "power_binary_sha256": sha256_file(power_bin),
        "acf_md5": acf_md5,
        "hardware_tested": False,
    }
    (out / "cdhashes.json").write_text(json.dumps(summary, indent=2) + "\n")
    print(json.dumps({k: (v if k != "files" else len(v)) for k, v in summary.items()}, indent=2))


if __name__ == "__main__":
    main()
