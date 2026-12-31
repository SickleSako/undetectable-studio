"""Place each supervised Windows child in a job before it can start descendants."""

import ctypes
import os
import subprocess
from ctypes import wintypes as w


class Basic(ctypes.Structure):
    _fields_ = [
        ("process_time", ctypes.c_int64),
        ("job_time", ctypes.c_int64),
        ("flags", w.DWORD),
        ("min_ws", ctypes.c_size_t),
        ("max_ws", ctypes.c_size_t),
        ("processes", w.DWORD),
        ("affinity", ctypes.c_size_t),
        ("priority", w.DWORD),
        ("scheduling", w.DWORD),
    ]


class Limits(ctypes.Structure):
    _fields_ = [("basic", Basic), ("io", ctypes.c_uint64 * 6), ("memory", ctypes.c_size_t * 4)]


if os.name == "nt":
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.restype = w.HANDLE
    kernel.CreateJobObjectW.argtypes = [w.LPVOID, w.LPCWSTR]
    kernel.AssignProcessToJobObject.argtypes = [w.HANDLE, w.HANDLE]
    kernel.SetInformationJobObject.argtypes = [w.HANDLE, ctypes.c_int, w.LPVOID, w.DWORD]
    kernel.TerminateJobObject.argtypes = [w.HANDLE, w.UINT]
    kernel.CloseHandle.argtypes = [w.HANDLE]
    resume = ctypes.WinDLL("ntdll").NtResumeProcess
    resume.argtypes = [w.HANDLE]
    resume.restype = w.LONG


class OwnedProcess(subprocess.Popen):
    _job = None

    def __init__(self, *args, **kwargs):
        if os.name != "nt":
            super().__init__(*args, **kwargs)
            return
        kwargs["creationflags"] = kwargs.get("creationflags", 0) | 0x4  # CREATE_SUSPENDED
        super().__init__(*args, **kwargs)
        try:
            self._job = kernel.CreateJobObjectW(None, None)
            limits = Limits()
            limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if not self._job or not kernel.SetInformationJobObject(
                self._job, 9, ctypes.byref(limits), ctypes.sizeof(limits)
            ):
                raise ctypes.WinError(ctypes.get_last_error())
            if not kernel.AssignProcessToJobObject(self._job, int(self._handle)):
                raise ctypes.WinError(ctypes.get_last_error())
            if resume(int(self._handle)) < 0:
                raise OSError("Failed to resume supervised process")
        except BaseException:
            super().terminate()
            self.wait()
            raise

    def terminate(self):
        if self._job:
            if not kernel.TerminateJobObject(self._job, 1):
                super().terminate()
        else:
            super().terminate()

    def release(self):
        if self._job:
            handle, self._job = self._job, None
            kernel.CloseHandle(handle)

    def wait(self, *args, **kwargs):
        result = super().wait(*args, **kwargs)
        self.release()
        return result

    def __del__(self):
        self.release()
        super().__del__()
