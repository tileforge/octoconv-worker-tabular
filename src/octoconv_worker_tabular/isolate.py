"""Linux-only parser confinement. Install before loading spreadsheet or Parquet libraries."""

import ctypes as c
import errno
import os
import platform
import resource
from pathlib import Path


def confine():
    if platform.machine() not in ("x86_64", "aarch64") or platform.system() != "Linux":
        raise RuntimeError("unsupported platform")
    libc = c.CDLL(None, use_errno=True)

    def checked(result):
        if result < 0:
            raise OSError(c.get_errno(), "sandbox unavailable")
        return result

    checked(libc.prctl(38, 1, 0, 0, 0))  # PR_SET_NO_NEW_PRIVS
    # Landlock ABI 3 covers all filesystem actions through TRUNCATE.
    create, add, restrict = 444, 445, 446
    if checked(libc.syscall(create, None, 0, 1)) < 3:
        raise RuntimeError("Landlock ABI 3 required")
    actions = c.c_uint64((1 << 15) - 1)
    rules = checked(libc.syscall(create, c.byref(actions), c.sizeof(actions), 0))

    class Beneath(c.Structure):
        _pack_ = 1
        _fields_ = [("rights", c.c_uint64), ("fd", c.c_int32)]

    def grant(path, rights):
        fd = os.open(path, os.O_PATH | os.O_CLOEXEC)
        try:
            checked(libc.syscall(add, rules, 1, c.byref(Beneath(rights, fd)), 0))
        finally:
            os.close(fd)

    try:
        execute, read, listdir = 1, 4, 8
        for path in ("/usr", "/lib", "/lib64"):
            if Path(path).exists():
                grant(path, read | listdir | execute)
        for path in (Path(__file__).resolve().parent, "/sys/devices/system/cpu"):
            if Path(path).exists():
                grant(path, read | listdir)
        for path in (
            "/etc/ld.so.cache",
            "/etc/localtime",
            "/proc/cpuinfo",
            "/proc/meminfo",
            "/proc/stat",
            "/dev/urandom",
            "/dev/random",
        ):
            if Path(path).exists():
                grant(path, read)
        grant("/dev/null", read | 2)
        # Only regular files and directories in this job, never executable files.
        grant(".", read | listdir | 2 | 16 | 32 | 128 | 256 | 8192 | 16384)
        checked(libc.syscall(restrict, rules, 0))
    finally:
        os.close(rules)

    sec = c.CDLL("libseccomp.so.2", use_errno=True)
    sec.seccomp_init.restype = c.c_void_p
    filt = c.c_void_p(sec.seccomp_init(0x7FFF0000))  # SCMP_ACT_ALLOW
    if not filt.value:
        raise RuntimeError("seccomp unavailable")
    try:
        for name in (
            b"socket",
            b"connect",
            b"bind",
            b"listen",
            b"accept",
            b"accept4",
            b"ptrace",
            b"process_vm_readv",
            b"process_vm_writev",
            b"pidfd_getfd",
            b"io_uring_setup",
        ):
            nr = checked(sec.seccomp_syscall_resolve_name(name))
            checked(sec.seccomp_rule_add(filt, 0x50000 | errno.EPERM, nr, 0))
        checked(sec.seccomp_load(filt))
    finally:
        sec.seccomp_release(filt)
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    resource.setrlimit(resource.RLIMIT_FSIZE, (128 << 20, 128 << 20))
    resource.setrlimit(resource.RLIMIT_AS, (2 << 30, 2 << 30))
    resource.setrlimit(resource.RLIMIT_CPU, (90, 90))
