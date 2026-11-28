#!/usr/bin/env python3
"""
Usage: slim-release.py RELEASE_TARBALL OUTPUT.tar.zst

Repackages one of LLVM's official Linux release tarballs (LLVM-<version>-Linux-<arch>.tar.xz) into
a zstd-compressed tarball holding only the files that workerd's Linux toolchain uses (workerd's
build/deps/llvm.MODULE.bazel). The release has ~170 programs and every LLVM, Clang, MLIR and Flang
library and header, ~12 GB extracted, of which the build runs seven programs and reads the libc++
headers and libraries and Clang's resource directory. Bazel unpacks the whole archive before it can
use any of it, and decompresses zstd much faster than xz. .github/workflows/llvm-slim.yml publishes
the archives.

The archive holds a single top-level directory named after OUTPUT, without its extension, which is
the strip_prefix to give toolchains_llvm. It records nothing about when, where or by whom it was
made: entries keep the release's order, modes and times, with the owner cleared. Needs zstd on PATH.
"""

import fnmatch
import os
import subprocess
import sys
import tarfile

# Programs in bin/, with the reason each is kept. bin/clang-<major>, the file that bin/clang links
# to, is kept too. Links whose target isn't kept are dropped. The tool paths and file groups that
# toolchains_llvm sets up (BUILD.llvm_repo.tpl and cc_toolchain_config.bzl) also name llvm-dwp,
# llvm-nm, llvm-objdump and llvm-symbolizer, which the build never runs: Bazel runs llvm-dwp only
# for --fission, and nothing runs the others. Add a program here before using it. clang-tidy and
# clang-format come from this repository's own LLVM builds (llvm.yml).
BIN = {
    # Compile and link actions.
    "clang",
    "clang++",
    "clang-cpp",
    # The linker, under each of the names toolchains_llvm's `ld` file group gives it.
    "lld",
    "ld.lld",
    "ld64.lld",
    "wasm-ld",
    # Archive actions, and ranlib, a link to llvm-ar.
    "llvm-ar",
    "llvm-ranlib",
    # The `as` file group, which assemble actions take.
    "llvm-as",
    # Objcopy and strip actions; llvm-strip is a link to llvm-objcopy.
    "llvm-objcopy",
    "llvm-strip",
    # Coverage (the toolchain's gcov and llvm-cov tool paths, and workerd's build/tools/llvm), and
    # PGO profile merging (workerd's build/pgo).
    "llvm-cov",
    "llvm-profdata",
}

# Everything else the toolchain reads, as glob patterns matched against each path relative to the
# release's top-level directory. A pattern matches a directory's whole contents too.
OTHER = [
    # Clang's resource directory: its builtin headers, the sanitizer and profile runtimes,
    # compiler-rt's builtins and crt objects, and the sanitizer ignorelists. Link actions take its
    # lib/ directory whole.
    "lib/clang",
    # libc++'s headers, and the target's __config_site.
    "include/c++",
    "include/*/c++",
    # libc++, libc++abi and libunwind, which link actions take from lib/<target triple>/.
    "lib/*/libc++.a",
    "lib/*/libc++abi.a",
    "lib/*/libc++experimental.a",
    "lib/*/libunwind.a",
]

# Files under OTHER that are left out all the same: the runtimes of Flang and of LLVM's JIT.
EXCEPT = [
    "lib/clang/*/lib/*/libflang_rt.*",
    "lib/clang/*/lib/*/liborc_rt.*",
]

# Long-distance matching finds the redundancy between the programs, which statically link the same
# LLVM libraries. Bazel decompresses windows up to 2^27 bytes, zstd's default decompression limit.
ZSTD = ["zstd", "-19", "--long=27", "-T0", "-q", "-f"]


def keep(path, clang_major):
    parts = path.split("/")
    if len(parts) == 2 and parts[0] == "bin":
        return parts[1] in BIN or parts[1] == f"clang-{clang_major}"
    return matches(path, OTHER) and not matches(path, EXCEPT)


def matches(path, patterns):
    return any(
        fnmatch.fnmatchcase(path, pattern) or fnmatch.fnmatchcase(path, pattern + "/*")
        for pattern in patterns
    )


def major_version(release):
    # LLVM-22.1.8-Linux-X64 -> 22
    try:
        return int(release.split("-")[1].split(".")[0])
    except (IndexError, ValueError):
        sys.exit(f"Can't tell the LLVM version from the release's directory {release!r}.")


def main():
    if len(sys.argv) != 3 or not sys.argv[2].endswith(".tar.zst"):
        sys.exit(__doc__.strip())
    source, output = sys.argv[1], sys.argv[2]
    prefix = os.path.basename(output).removesuffix(".tar.zst")

    kept, kept_size, dropped_size = [], 0, 0
    zstd = subprocess.Popen(ZSTD + ["-o", output, "-"], stdin=subprocess.PIPE)
    with (
        tarfile.open(source, "r|*") as src,
        tarfile.open(fileobj=zstd.stdin, mode="w|", format=tarfile.GNU_FORMAT) as dst,
    ):
        release = clang_major = None
        for member in src:
            top, _, path = member.name.partition("/")
            if release is None:
                release, clang_major = top, major_version(top)
            elif top != release:
                sys.exit(f"{member.name} is outside the release's directory {release}.")
            if not path or not keep(path.rstrip("/"), clang_major):
                dropped_size += member.size
                continue
            member.name = f"{prefix}/{path}"
            if member.islnk():
                member.linkname = f"{prefix}/{member.linkname.partition('/')[2]}"
            member.uid = member.gid = 0
            member.uname = member.gname = ""
            kept.append(member)
            kept_size += member.size
            dst.addfile(member, src.extractfile(member) if member.isreg() else None)
    zstd.stdin.close()
    if zstd.wait() != 0:
        sys.exit("zstd failed.")

    # Every link must point at something kept, or Bazel's toolchain would find a dangling file.
    names = {m.name for m in kept}
    for member in kept:
        if member.issym():
            target = os.path.normpath(os.path.join(os.path.dirname(member.name), member.linkname))
        elif member.islnk():
            target = member.linkname
        else:
            continue
        if target not in names:
            os.remove(output)
            sys.exit(f"{member.name} links to {member.linkname}, which isn't kept.")

    missing = [b for b in sorted(BIN) if f"{prefix}/bin/{b}" not in names]
    if missing:
        os.remove(output)
        sys.exit(f"The release has no {', '.join('bin/' + b for b in missing)}.")

    print(
        f"{output}: kept {len(kept)} entries, {kept_size / 2**20:.0f} MiB, of {release}; "
        f"dropped {dropped_size / 2**20:.0f} MiB; compressed to "
        f"{os.path.getsize(output) / 2**20:.0f} MiB"
    )


if __name__ == "__main__":
    main()
