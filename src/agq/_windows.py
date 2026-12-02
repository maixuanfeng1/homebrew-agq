"""Win32 primitives for isolated credentials and subprocesses."""

from __future__ import annotations

import ctypes as ct
import msvcrt
import os
import shutil
from contextlib import ExitStack, contextmanager
from ctypes import wintypes as w
from pathlib import Path

_kernel = ct.WinDLL("kernel32", use_last_error=True)
_advapi = ct.WinDLL("advapi32", use_last_error=True)
_INVALID_HANDLE = ct.c_void_p(-1).value
CREATE_SUSPENDED = 0x00000004


def _bind(dll, name, result, *arguments):
    fn = getattr(dll, name)
    fn.restype = result
    fn.argtypes = arguments
    return fn


_close = _bind(_kernel, "CloseHandle", w.BOOL, w.HANDLE)
_free = _bind(_kernel, "LocalFree", w.HLOCAL, w.HLOCAL)


def _require(success):
    if not success:
        raise ct.WinError(ct.get_last_error())


def _open_checked(path: Path, *, directory: bool, read: bool = False, read_acl: bool = False) -> int:
    create_file = _bind(
        _kernel, "CreateFileW", w.HANDLE, w.LPCWSTR, w.DWORD, w.DWORD,
        w.LPVOID, w.DWORD, w.DWORD, w.HANDLE,
    )
    get_info = _bind(
        _kernel, "GetFileInformationByHandleEx", w.BOOL, w.HANDLE, ct.c_int, w.LPVOID, w.DWORD,
    )
    access = 0x80000000 if read else 0x80  # GENERIC_READ / FILE_READ_ATTRIBUTES
    if read_acl:
        access |= 0x00020000  # READ_CONTROL
    # Open the object itself, including directories. Omit FILE_SHARE_DELETE so
    # checked ancestors cannot be renamed while opening a descendant.
    handle = create_file(str(path), access, 1 if directory else 3, None, 3, 0x02200000, None)
    _require(handle != _INVALID_HANDLE)
    try:
        info = (w.DWORD * 2)()
        _require(get_info(handle, 9, info, ct.sizeof(info)))  # FileAttributeTagInfo
        if info[0] & 0x400 or bool(info[0] & 0x10) != directory:
            raise OSError("Unexpected file type or reparse point")
        return handle
    except BaseException:
        _close(handle)
        raise


@contextmanager
def checked_directory(path: Path):
    handle = _open_checked(path, directory=True)
    try:
        yield handle
    finally:
        _close(handle)


def open_trusted_file(anchor: Path, parts: tuple[str, ...]) -> int:
    with ExitStack() as stack:
        stack.enter_context(checked_directory(anchor))
        path = anchor
        for part in parts[:-1]:
            path /= part
            stack.enter_context(checked_directory(path))
        handle = _open_checked(path / parts[-1], directory=False, read=True)
        try:
            return msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
        except BaseException:
            _close(handle)
            raise


def _current_user_sid() -> str:
    get_process = _bind(_kernel, "GetCurrentProcess", w.HANDLE)
    open_token = _bind(_advapi, "OpenProcessToken", w.BOOL, w.HANDLE, w.DWORD, ct.POINTER(w.HANDLE))
    get_token_info = _bind(
        _advapi, "GetTokenInformation", w.BOOL, w.HANDLE, ct.c_int, w.LPVOID,
        w.DWORD, ct.POINTER(w.DWORD),
    )
    stringify_sid = _bind(
        _advapi, "ConvertSidToStringSidW", w.BOOL, w.LPVOID, ct.POINTER(w.LPWSTR),
    )
    token = w.HANDLE()
    _require(open_token(get_process(), 8, ct.byref(token)))  # TOKEN_QUERY
    try:
        size = w.DWORD()
        get_token_info(token, 1, None, 0, ct.byref(size))  # TokenUser
        _require(size.value > 0)
        info = ct.create_string_buffer(size.value)
        _require(get_token_info(token, 1, info, size, ct.byref(size)))
        sid = ct.cast(info, ct.POINTER(w.LPVOID)).contents  # TOKEN_USER starts with the SID pointer
        text = w.LPWSTR()
        _require(stringify_sid(sid, ct.byref(text)))
        try:
            return text.value
        finally:
            _free(ct.cast(text, w.HLOCAL))
    finally:
        _close(token)


class _SecurityAttributes(ct.Structure):
    _fields_ = [("length", w.DWORD), ("descriptor", w.LPVOID), ("inherit_handle", w.BOOL)]


def _owner_and_dacl_string(descriptor) -> str:
    stringify = _bind(
        _advapi, "ConvertSecurityDescriptorToStringSecurityDescriptorW", w.BOOL,
        w.LPVOID, w.DWORD, w.DWORD, ct.POINTER(w.LPWSTR), ct.POINTER(w.DWORD),
    )
    output = w.LPWSTR()
    _require(stringify(descriptor, 1, 5, ct.byref(output), None))  # OWNER + DACL
    try:
        return output.value
    finally:
        _free(ct.cast(output, w.HLOCAL))


def _read_owner_and_dacl(handle: int) -> str:
    get_security = _bind(
        _advapi, "GetSecurityInfo", w.DWORD, w.HANDLE, ct.c_int, w.DWORD,
        w.LPVOID, w.LPVOID, w.LPVOID, w.LPVOID, ct.POINTER(w.LPVOID),
    )
    descriptor = w.LPVOID()
    error = get_security(handle, 1, 5, None, None, None, None, ct.byref(descriptor))
    if error:
        raise ct.WinError(error)
    try:
        return _owner_and_dacl_string(descriptor)
    finally:
        _free(descriptor)


def _verify_private_directory(handle: int, expected: str) -> None:
    actual = _read_owner_and_dacl(handle).replace("D:PAI(", "D:P(", 1)
    if actual != expected:
        raise OSError("Credential staging directory does not have the required private ACL")


@contextmanager
def private_directory(path: Path, parent_handle: int):
    volume_flags = _bind(
        _kernel, "GetVolumeInformationByHandleW", w.BOOL, w.HANDLE, w.LPWSTR, w.DWORD,
        ct.POINTER(w.DWORD), ct.POINTER(w.DWORD), ct.POINTER(w.DWORD), w.LPWSTR, w.DWORD,
    )
    flags = w.DWORD()
    _require(volume_flags(parent_handle, None, 0, None, None, ct.byref(flags), None, 0))
    if not flags.value & 0x00000008:  # FILE_PERSISTENT_ACLS
        raise OSError("Credential staging requires a filesystem with Windows ACLs")
    convert_descriptor = _bind(
        _advapi, "ConvertStringSecurityDescriptorToSecurityDescriptorW", w.BOOL, w.LPCWSTR,
        w.DWORD, ct.POINTER(w.LPVOID), ct.POINTER(w.DWORD),
    )
    create_directory = _bind(_kernel, "CreateDirectoryW", w.BOOL, w.LPCWSTR, ct.POINTER(_SecurityAttributes))
    descriptor = w.LPVOID()
    sid = _current_user_sid()
    # Protect the DACL from the parent. Only the current user's SID gets access.
    _require(convert_descriptor(f"O:{sid}D:P(A;OICI;FA;;;{sid})", 1, ct.byref(descriptor), None))
    try:
        expected = _owner_and_dacl_string(descriptor)
        attributes = _SecurityAttributes(ct.sizeof(_SecurityAttributes), descriptor, False)
        _require(create_directory(str(path), ct.byref(attributes)))
    finally:
        _free(descriptor)
    try:
        handle = _open_checked(path, directory=True, read_acl=True)
        try:
            _verify_private_directory(handle, expected)
            yield
        finally:
            _close(handle)
    finally:
        shutil.rmtree(path)


_SIZE_T = ct.c_size_t


class _BasicJobLimits(ct.Structure):
    _fields_ = [
        ("process_time", ct.c_longlong), ("job_time", ct.c_longlong), ("flags", w.DWORD),
        ("min_working_set", _SIZE_T), ("max_working_set", _SIZE_T), ("active_processes", w.DWORD),
        ("affinity", _SIZE_T), ("priority", w.DWORD), ("scheduling", w.DWORD),
    ]


class _ExtendedJobLimits(ct.Structure):
    _fields_ = [
        ("basic", _BasicJobLimits), ("io_counters", ct.c_ulonglong * 6),
        ("process_memory", _SIZE_T), ("job_memory", _SIZE_T),
        ("peak_process_memory", _SIZE_T), ("peak_job_memory", _SIZE_T),
    ]


class _ThreadEntry(ct.Structure):
    _fields_ = [
        ("size", w.DWORD), ("usage", w.DWORD), ("id", w.DWORD), ("pid", w.DWORD),
        ("base_priority", w.LONG), ("delta_priority", w.LONG), ("flags", w.DWORD),
    ]


def _resume_primary_thread(pid: int) -> None:
    snapshot_threads = _bind(_kernel, "CreateToolhelp32Snapshot", w.HANDLE, w.DWORD, w.DWORD)
    first = _bind(_kernel, "Thread32First", w.BOOL, w.HANDLE, ct.POINTER(_ThreadEntry))
    next_thread = _bind(_kernel, "Thread32Next", w.BOOL, w.HANDLE, ct.POINTER(_ThreadEntry))
    open_thread = _bind(_kernel, "OpenThread", w.HANDLE, w.DWORD, w.BOOL, w.DWORD)
    resume = _bind(_kernel, "ResumeThread", w.DWORD, w.HANDLE)
    # Popen closes the initial thread handle. The suspended process has a
    # single thread until we resume it, so recover that handle by its PID.
    snapshot = snapshot_threads(4, 0)  # TH32CS_SNAPTHREAD
    _require(snapshot != _INVALID_HANDLE)
    try:
        entry = _ThreadEntry(size=ct.sizeof(_ThreadEntry))
        have_entry = first(snapshot, ct.byref(entry))
        while have_entry:
            if entry.pid == pid:
                thread = open_thread(2, False, entry.id)  # THREAD_SUSPEND_RESUME
                _require(thread)
                try:
                    _require(resume(thread) != 0xFFFFFFFF)
                finally:
                    _close(thread)
                return
            entry.size = ct.sizeof(_ThreadEntry)
            have_entry = next_thread(snapshot, ct.byref(entry))
        raise OSError("Could not find the suspended Antigravity CLI thread")
    finally:
        _close(snapshot)


class ProcessJob:
    def __init__(self) -> None:
        create_job = _bind(_kernel, "CreateJobObjectW", w.HANDLE, w.LPVOID, w.LPCWSTR)
        set_info = _bind(_kernel, "SetInformationJobObject", w.BOOL, w.HANDLE, ct.c_int, w.LPVOID, w.DWORD)
        self.handle = create_job(None, None)
        _require(self.handle)
        try:
            limits = _ExtendedJobLimits()
            limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            _require(set_info(self.handle, 9, ct.byref(limits), ct.sizeof(limits)))
        except BaseException:
            self.close()
            raise

    def start(self, pid: int) -> None:
        open_process = _bind(_kernel, "OpenProcess", w.HANDLE, w.DWORD, w.BOOL, w.DWORD)
        assign = _bind(_kernel, "AssignProcessToJobObject", w.BOOL, w.HANDLE, w.HANDLE)
        process = open_process(0x0101, False, pid)  # PROCESS_SET_QUOTA | PROCESS_TERMINATE
        _require(process)
        try:
            _require(assign(self.handle, process))
            _resume_primary_thread(pid)
        finally:
            _close(process)

    def close(self) -> None:
        if self.handle:
            _require(_close(self.handle))
            self.handle = None
