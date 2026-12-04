# -*- coding: utf-8 -*-
"""build_deb.py — 纯 Python 打出合法 rootless deb（Windows / macOS / Linux 通用）。

复刻原 swapfix.deb 的打包格式：
  ar:  debian-binary("2.0\\n") + control.tar.gz + data.tar.gz
  tar: 条目 "./var/jb/..."，目录 0755、脚本/二进制 0755、其余 0644，
       属主 uid=0/gid=0 uname=root gname=wheel（rootless 约定）。

用法:
  python build_deb.py                         # 纯 python 版 deb（不含原生二进制）
  python build_deb.py --native native/swapfixd.native -o xxx.deb   # 并入 CI 编译的原生版

包内容 = stage/ 目录 + native/ 源码（自动归入 /var/jb/usr/share/swapfix/src/）
        + 可选的 swapfixd.native（--native）。
"""

import gzip
import hashlib
import io
import os
import sys
import tarfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, ".."))
STAGE = os.path.join(ROOT, "stage")
NATIVE = os.path.join(ROOT, "native")

EXEC_NAMES = {"postinst", "prerm", "swapfixd", "swapfixd.py", "swapfixd.native", "SwapFix"}

# native/ 下随 deb 分发的源码文件 -> /var/jb/usr/share/swapfix/src/
NATIVE_SRC_FILES = ("swapfixd.m", "Makefile", "ent.plist")
SRC_ARC_DIR = "./var/jb/usr/share/swapfix/src"


def file_mode(name):
    if name in EXEC_NAMES:
        return 0o755
    return 0o644


def add_entry(tf, arcname, mode, data=None, filepath=None, is_dir=False):
    ti = tarfile.TarInfo(arcname)
    ti.uid = 0
    ti.gid = 0
    ti.uname = "root"
    ti.gname = "wheel"
    ti.mtime = int(os.path.getmtime(filepath)) if (filepath and os.path.exists(filepath)) else 0
    if is_dir:
        ti.type = tarfile.DIRTYPE
        ti.mode = 0o755
        ti.size = 0
        tf.addfile(ti)
        return
    ti.type = tarfile.REGTYPE
    ti.mode = mode
    if data is not None:
        ti.size = len(data)
    else:
        ti.size = os.path.getsize(filepath)
    if data is not None:
        tf.addfile(ti, io.BytesIO(data))
    else:
        with open(filepath, "rb") as f:
            tf.addfile(ti, f)


def collect_entries(native_bin):
    """返回 [(arcname, mode, filepath, is_dir)]。"""
    entries = []

    def add_file(arc, fp):
        entries.append((arc, file_mode(os.path.basename(arc)), fp, False))

    # 1) stage/ 树
    for dirpath, dirnames, filenames in os.walk(STAGE):
        dirnames[:] = [d for d in sorted(dirnames) if d != "__pycache__"]
        rel = os.path.relpath(dirpath, STAGE).replace(os.sep, "/")
        if rel != ".":
            entries.append(("./" + rel, None, dirpath, True))
        for fn in sorted(filenames):
            if fn.endswith(".pyc") or fn == ".DS_Store":
                continue
            fp = os.path.join(dirpath, fn)
            add_file("./" + os.path.relpath(fp, STAGE).replace(os.sep, "/"), fp)

    # 2) native/ 源码 -> /var/jb/usr/share/swapfix/src/
    for fn in NATIVE_SRC_FILES:
        fp = os.path.join(NATIVE, fn)
        if os.path.exists(fp):
            if not any(e[0] == SRC_ARC_DIR for e in entries):
                entries.append((SRC_ARC_DIR, None, os.path.join(STAGE, "var/jb/usr/share/swapfix"), True))
            add_file(SRC_ARC_DIR + "/" + fn, fp)

    # 3) CI 编译的原生二进制
    if native_bin:
        if not os.path.isfile(native_bin):
            raise SystemExit("native binary not found: %s" % native_bin)
        entries.append(("./var/jb/usr/local/bin/swapfixd.native", 0o755, native_bin, False))

    # 目录在前，其后按路径排序
    entries.sort(key=lambda e: (not e[3], e[0]))
    return entries


def tar_gz(entries, extra=()):
    buf = io.BytesIO()
    tf = tarfile.open(fileobj=buf, mode="w", format=tarfile.GNU_FORMAT)
    for arc, mode, fp, isdir in entries:
        add_entry(tf, arc, mode, filepath=fp, is_dir=isdir)
    for arc, mode, data in extra:
        add_entry(tf, arc, mode, data=data)
    tf.close()
    gz = io.BytesIO()
    with gzip.GzipFile(fileobj=gz, mode="wb", mtime=0) as g:
        g.write(buf.getvalue())
    return gz.getvalue()


def control_field(ctl, key):
    for line in ctl.splitlines():
        if line.startswith(key):
            return line.split(":", 1)[1].strip()
    return ""


def build_deb(out_path, native_bin=None):
    entries = collect_entries(native_bin)
    # 版本标记：启动器据此判断 swapfixd.native 是否与本次安装的 deb 同版本。
    # 否则只装 python 版 deb 时，上一版遗留的 native 仍会被优先执行，修复等于没生效。
    ctl_txt = open(os.path.join(ROOT, "control"), encoding="utf-8").read()
    version = control_field(ctl_txt, "Version:") or "0"
    extra_data = [("./var/jb/usr/local/etc/swapfix.version", 0o644,
                   (version + "\n").encode("utf-8"))]
    if native_bin:
        extra_data.append(("./var/jb/usr/local/etc/swapfix.native.version", 0o644,
                           (version + "\n").encode("utf-8")))
    data_tar = tar_gz(entries, extra=extra_data)
    md5_lines = []
    for arc, mode, fp, isdir in entries:
        if isdir:
            continue
        with open(fp, "rb") as f:
            md5_lines.append("%s  %s" % (hashlib.md5(f.read()).hexdigest(), arc[2:]))
    md5data = ("\n".join(md5_lines) + "\n").encode()
    ctl_entries = [
        ("./control", 0o644, os.path.join(ROOT, "control"), False),
        ("./postinst", 0o755, os.path.join(ROOT, "postinst"), False),
        ("./prerm", 0o755, os.path.join(ROOT, "prerm"), False),
    ]
    control_tar = tar_gz(ctl_entries, extra=[("./md5sums", 0o644, md5data)])
    with open(out_path, "wb") as f:
        f.write(b"!<arch>\n")
        f.write(ar_member("debian-binary", b"2.0\n"))
        f.write(ar_member("control.tar.gz", control_tar))
        f.write(ar_member("data.tar.gz", data_tar))
    return out_path, entries


def ar_member(name, data):
    hdr = name.ljust(16)
    hdr += "0".ljust(12)            # date
    hdr += "0".ljust(6)             # uid
    hdr += "0".ljust(6)             # gid
    hdr += "100644".ljust(8)        # mode
    hdr += str(len(data)).ljust(10)
    hdr += "`\n"
    out = hdr.encode() + data
    if len(out) % 2:
        out += b"\n"
    return out


def verify(path):
    data = open(path, "rb").read()
    assert data[:8] == b"!<arch>\n", "bad ar magic"
    off = 8
    members = {}
    while off < len(data):
        hdr = data[off:off + 60]
        if len(hdr) < 60:
            break
        name = hdr[0:16].decode().strip()
        size = int(hdr[48:58].decode().strip())
        members[name] = data[off + 60:off + 60 + size]
        off += 60 + size
        if off % 2:
            off += 1
    assert members["debian-binary"] == b"2.0\n"
    files = []
    for m in ("control.tar.gz", "data.tar.gz"):
        tf = tarfile.open(fileobj=io.BytesIO(members[m]), mode="r:gz")
        for ti in tf.getmembers():
            assert ti.uname == "root" and ti.gname == "wheel", "%s owner" % ti.name
            assert not ti.name.startswith("/") and ".." not in ti.name, "bad path %s" % ti.name
            files.append((m, ti.name, oct(ti.mode), ti.size))
    tf = tarfile.open(fileobj=io.BytesIO(members["control.tar.gz"]), mode="r:gz")
    ctl = tf.extractfile("./control").read().decode()
    for key in ("Package:", "Version:", "Architecture:"):
        assert key in ctl, "control missing %s" % key
    return files, ctl


def main():
    out = None
    native_bin = None
    args = sys.argv[1:]
    i = 0
    while i < len(args):
        if args[i] == "-o" and i + 1 < len(args):
            out = args[i + 1]
            i += 2
            continue
        if args[i] == "--native" and i + 1 < len(args):
            native_bin = args[i + 1]
            i += 2
            continue
        i += 1
    with open(os.path.join(ROOT, "control")) as f:
        version = control_field(f.read(), "Version:") or "0"
    if not out:
        out = os.path.join(ROOT, "com.gavin.swapfix_%s_iphoneos-arm64e.deb" % version)
    outdir = os.path.dirname(os.path.abspath(out))
    if outdir and not os.path.isdir(outdir):
        os.makedirs(outdir)
    path, entries = build_deb(out, native_bin)
    print("built: %s  (%.1f KB, %d entries, native=%s)"
          % (path, os.path.getsize(path) / 1024.0, len(entries),
             "yes" if native_bin else "no"))
    files, ctl = verify(path)
    for m, name, mode, size in files:
        if m == "data.tar.gz" and not name.endswith("/"):
            print("  %-72s %s %8d" % (name, mode, size))
    print("control: Version=%s  Depends=%s" % (control_field(ctl, "Version:"),
                                               control_field(ctl, "Depends:")))
    print("VERIFY OK (%d tar members)" % len(files))


if __name__ == "__main__":
    main()
