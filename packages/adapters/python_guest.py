"""Entrypoint mounted inside the disposable filesystem. No application imports."""

import ctypes
import errno
import json
import os
import resource
import shutil
import sys
import termios
import traceback
from pathlib import Path


def restrict(cfg):
    for key, value in (
        (resource.RLIMIT_CORE, 0),
        (resource.RLIMIT_CPU, cfg["seconds"]),
        (resource.RLIMIT_AS, cfg["memory_bytes"]),
        (resource.RLIMIT_FSIZE, cfg["file_bytes"]),
        (resource.RLIMIT_NOFILE, 512),
    ):
        resource.setrlimit(key, (value, value))
    # A single interpreter. New processes, sockets, mounts, namespace manipulation,
    # kernel control and executable launches are absent from the allow list.
    lib = ctypes.CDLL("/libseccomp.so.2")
    lib.seccomp_init.restype = ctypes.c_void_p
    ctx = ctypes.c_void_p(lib.seccomp_init(0x00050000 | errno.EPERM))
    if not ctx:
        raise RuntimeError("seccomp_init")
    calls = """
        read write readv writev pread64 pwrite64 preadv pwritev close lseek
        fstat stat lstat newfstatat statx statfs fstatfs access faccessat faccessat2
        open openat getdents getdents64 readlink readlinkat fcntl dup dup2 dup3
        mkdir mkdirat rmdir unlink unlinkat rename renameat renameat2 chdir fchdir getcwd
        truncate ftruncate fallocate fsync fdatasync flock chmod fchmod fchmodat
        utime utimes utimensat umask sendfile copy_file_range
        brk mmap mprotect mremap munmap madvise msync
        rt_sigaction rt_sigprocmask rt_sigreturn sigaltstack restart_syscall
        getpid getppid gettid getuid geteuid getgid getegid getgroups uname
        clock_gettime clock_getres clock_nanosleep gettimeofday time nanosleep times
        futex getrusage getrlimit prlimit64 sched_getaffinity sched_yield getcpu
        getrandom sysinfo poll ppoll select pselect6 exit exit_group
    """
    for name in calls.split():
        number = lib.seccomp_syscall_resolve_name(name.encode())
        if number >= 0 and lib.seccomp_rule_add(ctx, 0x7FFF0000, number, 0):
            raise RuntimeError("seccomp_rule_add")

    # CPython marks descriptors returned by a custom opener close-on-exec,
    # including the worksheet temporary files made by openpyxl.
    class Argument(ctypes.Structure):
        _fields_ = [
            ("index", ctypes.c_uint),
            ("op", ctypes.c_int),
            ("value", ctypes.c_uint64),
            ("mask", ctypes.c_uint64),
        ]

    close_on_exec = Argument(1, 4, termios.FIOCLEX, 0)  # SCMP_CMP_EQ
    if lib.seccomp_rule_add_array(
        ctx, 0x7FFF0000, lib.seccomp_syscall_resolve_name(b"ioctl"), 1, ctypes.byref(close_on_exec)
    ):
        raise RuntimeError("seccomp_rule_add_array")
    if lib.seccomp_load(ctx):
        raise RuntimeError("seccomp_load")
    lib.seccomp_release(ctx)


def main():
    request = json.load(sys.stdin)
    cfg = request["limits"]
    sys.path.extend(["/extras", "/addons", "/helpers"])
    shutil.copytree("/mpl-config", "/work/mpl", dirs_exist_ok=True)
    restrict(cfg)
    # stdout is a framed, untrusted results channel. Send all Python and native
    # library diagnostics to stderr, drained separately by the parent.
    wire = os.fdopen(os.dup(1), "wb")
    os.dup2(2, 1)
    output = Path("/output")
    scope = {"__name__": "__main__", "inputs": request["inputs"], "output_dir": output}
    try:
        if request.get("preset"):
            from workpal import run_preset
            name, options = request["preset"]
            print(run_preset(name, request["inputs"], options))
        else:
            exec(compile(request["code"], "<workpal>", "exec"), scope)
        sys.stdout.flush()
        products = []
        total = 0
        for path in output.iterdir():
            if path.is_symlink() or not path.is_file():
                raise ValueError("请把普通文件直接保存到 /output，临时目录请放在 /tmp。")
            size = path.stat().st_size
            total += size
            if size == 0:
                raise ValueError(f"{path.name} 是空文件，请先关闭或保存文件。")
            if total > cfg["output_bytes"] or len(products) >= cfg["output_files"]:
                raise ValueError("产物总大小或文件数量超出配置。请精简输出。")
            products.append([path.name, size])
        products.sort()
    except BaseException as exc:
        detail = "".join(traceback.format_exception(exc, limit=-8))[-4096:]
        wire.write(json.dumps({"error": detail}).encode() + b"\n")
    else:
        wire.write(json.dumps({"files": products}, ensure_ascii=False).encode() + b"\n")
        for name, _ in products:
            with (output / name).open("rb") as stream:
                shutil.copyfileobj(stream, wire)
    wire.close()


if __name__ == "__main__":
    main()
