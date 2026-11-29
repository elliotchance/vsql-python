# setup.py builds the vsql._libvsql extension module, which compiles libvsql
# from the amalgamation in internal/amalgamation (see
# scripts/update-amalgamation.sh) with the libraries that V used for each OS
# and architecture (libvsql_flags.json).

import hashlib
import json
import os
import platform
import shutil
import sys
import sysconfig
from pathlib import Path

from setuptools import Extension, setup
from setuptools.command.build_ext import build_ext

root = Path(__file__).parent


def os_arch():
    os = {"darwin": "macos", "linux": "linux", "win32": "windows"}.get(sys.platform)
    machine = platform.machine().lower()
    arch = {"x86_64": "amd64", "amd64": "amd64", "arm64": "arm64", "aarch64": "arm64"}.get(machine)
    if os is None or arch is None:
        raise RuntimeError(f"vsql isn't supported on {sys.platform} ({machine})")

    return f"{os}_{arch}"


flags = json.loads((root / "libvsql_flags.json").read_text())[os_arch()]

# One file for every OS and architecture, with the garbage collector and V's
# helpers.
AMALGAMATION = "internal/amalgamation/libvsql.c"


class BuildExt(build_ext):
    """On Windows, the C that V generates uses GNU C (such as statement
    expressions), which MSVC can't compile, so it's compiled with clang-cl
    instead (CC, or clang-cl from the PATH or LLVM's default folder). The rest
    of MSVC (the linker and the headers) is still used."""

    def build_extensions(self):
        if self.compiler.compiler_type == "msvc":
            clang_cl = (os.environ.get("CC") or shutil.which("clang-cl")
                        or shutil.which(r"C:\Program Files\LLVM\bin\clang-cl.exe"))
            if clang_cl is None:
                raise RuntimeError("vsql must be compiled with clang-cl on Windows (see the README)")
            if not self.compiler.initialized:
                self.compiler.initialize()
            self.compiler.cc = clang_cl
        super().build_extensions()

    def build_extension(self, ext):
        """The amalgamation is compiled to an object in build/libvsql that's
        linked into the module, rather than compiled with the module's other
        sources, so that it's compiled once rather than for every Python (such
        as when cibuildwheel builds a wheel for each one, from the same folder).
        It takes minutes to compile, and doesn't include Python.h, so its object
        doesn't depend on the Python."""

        ext.sources = [source for source in ext.sources if source != AMALGAMATION]
        ext.extra_objects = [self.amalgamation_object(ext)]
        super().build_extension(ext)

    def amalgamation_object(self, ext):
        """The object of the amalgamation, which is compiled if there isn't one
        for the same source, compiler and options."""

        key = hashlib.sha256()
        for path in [AMALGAMATION, "internal/amalgamation/libvsql.h"]:
            key.update((root / path).read_bytes())
        # Only the compiler itself and the options from CFLAGS and CPPFLAGS,
        # since each Python's own options (from sysconfig) differ only in ways
        # that don't matter to the object (such as warnings and frame
        # pointers). The macOS version it's built for does
        # (it's the Python's unless MACOSX_DEPLOYMENT_TARGET is set, which
        # cibuildwheel does).
        compiler = getattr(self.compiler, "cc", None) or self.compiler.compiler_so[0]
        macos = (os.environ.get("MACOSX_DEPLOYMENT_TARGET")
                 or sysconfig.get_config_var("MACOSX_DEPLOYMENT_TARGET"))
        # HOST_GNU_TYPE tells glibc from musl (platform.libc_ver() only knows
        # musl from Python 3.10). It's None on Windows.
        host = sysconfig.get_config_var("HOST_GNU_TYPE")
        key.update(repr([compiler, ext.extra_compile_args, sys.platform, platform.machine(),
                         host, macos, os.environ.get("ARCHFLAGS"), os.environ.get("CFLAGS"),
                         os.environ.get("CPPFLAGS"), self.debug]).encode())

        folder = root / "build" / "libvsql" / key.hexdigest()[:16]
        obj = folder / Path(self.compiler.object_filenames([AMALGAMATION])[0])
        if not obj.exists():
            # It's compiled to another folder that's then renamed, so that a
            # build that's stopped doesn't leave part of an object.
            partial = folder.with_name(folder.name + f".{os.getpid()}")
            shutil.rmtree(partial, ignore_errors=True)
            self.compiler.compile([AMALGAMATION], output_dir=str(partial),
                                  include_dirs=ext.include_dirs,
                                  extra_postargs=ext.extra_compile_args, debug=self.debug)
            shutil.rmtree(folder, ignore_errors=True)
            os.replace(partial, folder)
        return str(obj)


libraries = flags["libraries"]
if sys.platform == "win32":
    # libvsql.c is compiled with -std=gnu11 -fwrapv -w (see the amalgamation's
    # Makefile), since V generates C that relies on signed overflow wrapping and
    # causes many warnings. clang-cl takes clang's own options with /clang:.
    extra_compile_args = ["/w", "/clang:-std=gnu11", "/clang:-fwrapv"]
    # The C that V generates for clang on Windows doesn't include stdio.h. It
    # declares the printf functions (such as fprintf and snprintf) itself, which
    # the Universal CRT defines inline, so they're linked from
    # legacy_stdio_definitions.
    libraries = libraries + ["legacy_stdio_definitions"]
else:
    # V generates C that relies on signed overflow wrapping and causes many
    # warnings (see the amalgamation's Makefile). The C that V has generated for
    # Linux passed a pthread_t as a void*, which is an error from GCC 14 (that
    # -w doesn't turn off) unless -Wno-int-conversion is given.
    extra_compile_args = ["-std=gnu11", "-fwrapv", "-w", "-Wno-int-conversion"]

if sys.platform == "linux":
    # The garbage collector finds the data of the program and its libraries
    # with dl_iterate_phdr, but it only knows that the C library has it for
    # glibc. On musl (Alpine and musllinux) it falls back to the program's own
    # data segment, from the start of libvsql's to the end of Python's, and
    # aborts with "Wrong DATASTART/END pair" (or crashes later). musl has had
    # dl_iterate_phdr since 1.0, and it must be a strong reference since musl
    # leaves a weak one NULL.
    extra_compile_args += ["-DHAVE_DL_ITERATE_PHDR", "-DDL_ITERATE_PHDR_STRONG"]

setup(
    cmdclass={"build_ext": BuildExt},
    ext_modules=[
        Extension(
            "vsql._libvsql",
            sources=["src/vsql/_libvsql.c", AMALGAMATION],
            include_dirs=["internal/amalgamation"],
            libraries=libraries,
            extra_compile_args=extra_compile_args,
        )
    ],
)
