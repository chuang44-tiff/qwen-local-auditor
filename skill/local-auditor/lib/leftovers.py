"""What an agent leaves running (a dev server, a watcher) ends with its run, on Windows.

The stream driver puts claude into a Job Object, which every process claude starts joins.
A driver that is killed takes the job's members with it. One that ends normally leaves
them alive, since a review round, the checks or the next until-done round may need them,
and appends them to `<inbox>/.leftovers` as `PID START` lines. The run's owner calls
end() once the run is over (notes.close_inbox, the team relay's stop).

A pid is only ended when its start time matches too: Windows reuses the numbers. On other
systems nothing here does anything.

The job must not allow breakaway: Git Bash's runtime takes that offer for every program
it starts, so all of them would escape.
"""
import contextlib
import os

FILE = ".leftovers"

KILL_ON_JOB_CLOSE = 0x00002000
_EXTENDED_LIMITS = 9                    # JobObjectExtendedLimitInformation
_PID_LIST = 3                           # JobObjectBasicProcessIdList
_ACCESS = 0x1000 | 0x0001 | 0x100000    # QUERY_LIMITED_INFORMATION | TERMINATE | SYNCHRONIZE
_GONE_WAIT_MS = 2000                    # per process: its open files must be free again

if os.name == "nt":
    import ctypes
    from ctypes import wintypes

    class _BasicLimit(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64),
                    ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", ctypes.c_uint32),
                    ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t),
                    ("ActiveProcessLimit", ctypes.c_uint32),
                    ("Affinity", ctypes.c_size_t),
                    ("PriorityClass", ctypes.c_uint32),
                    ("SchedulingClass", ctypes.c_uint32)]

    class _ExtendedLimit(ctypes.Structure):
        _fields_ = [("BasicLimitInformation", _BasicLimit),
                    ("IoInfo", ctypes.c_uint64 * 6),
                    ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t)]

    class _PidList(ctypes.Structure):
        _fields_ = [("Assigned", wintypes.DWORD), ("Listed", wintypes.DWORD),
                    ("Pids", ctypes.c_size_t * 4096)]

    class _Entry(ctypes.Structure):
        _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
                    ("th32ProcessID", wintypes.DWORD), ("th32DefaultHeapID", ctypes.c_size_t),
                    ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
                    ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", wintypes.LONG),
                    ("dwFlags", wintypes.DWORD), ("szExeFile", wintypes.WCHAR * 260)]

    def _load():
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        handle, dword, ptr = wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p
        for name, result, args in (
                ("CreateJobObjectW", handle, (ptr, wintypes.LPCWSTR)),
                ("SetInformationJobObject", wintypes.BOOL, (handle, ctypes.c_int, ptr, dword)),
                ("QueryInformationJobObject", wintypes.BOOL,
                 (handle, ctypes.c_int, ptr, dword, ptr)),
                ("AssignProcessToJobObject", wintypes.BOOL, (handle, handle)),
                ("OpenProcess", handle, (dword, wintypes.BOOL, dword)),
                ("GetProcessTimes", wintypes.BOOL, (handle, ptr, ptr, ptr, ptr)),
                ("TerminateProcess", wintypes.BOOL, (handle, wintypes.UINT)),
                ("WaitForSingleObject", dword, (handle, dword)),
                ("CreateToolhelp32Snapshot", handle, (dword, dword)),
                ("Process32FirstW", wintypes.BOOL, (handle, ptr)),
                ("Process32NextW", wintypes.BOOL, (handle, ptr)),
                ("CloseHandle", wintypes.BOOL, (handle,))):
            fn = getattr(k, name)
            fn.restype, fn.argtypes = result, args
        return k

    _k32 = _load()


class Job:
    """A Job Object that kills its members when its handle closes: the driver's death --
    or kill() -- takes them along. Without one (it cannot be made) every call is a no-op."""

    def __init__(self):
        self.handle = None
        if os.name == "nt":
            self.handle = _k32.CreateJobObjectW(None, None)
            if self.handle and not self._limits(KILL_ON_JOB_CLOSE):
                self.kill()

    def _limits(self, flags):
        info = _ExtendedLimit()
        info.BasicLimitInformation.LimitFlags = flags
        return _k32.SetInformationJobObject(self.handle, _EXTENDED_LIMITS,
                                            ctypes.byref(info), ctypes.sizeof(info))

    def add(self, proc):
        """Put a Popen into the job; what it starts from now on joins by itself."""
        if self.handle:
            _k32.AssignProcessToJobObject(self.handle, int(proc._handle))

    def leave(self, folder):
        """The normal end: note the members in `folder` and let them live. Members that
        cannot be noted would never be ended, so then they end now."""
        if not self.handle:
            return
        info = _PidList()
        if _k32.QueryInformationJobObject(self.handle, _PID_LIST, ctypes.byref(info),
                                          ctypes.sizeof(info), None):
            members = [(pid, started(pid)) for pid in info.Pids[:info.Listed]]
            lines = ["%d %d\n" % member for member in members if member[1]]
            with contextlib.suppress(OSError):
                if lines:
                    with open(os.path.join(folder, FILE), "a", encoding="ascii") as fh:
                        fh.writelines(lines)
                self._limits(0)
        self.kill()

    def kill(self):
        if self.handle:
            _k32.CloseHandle(self.handle)
        self.handle = None


def _times(handle):
    times = [ctypes.c_uint64() for _ in range(4)]
    ok = _k32.GetProcessTimes(handle, *[ctypes.byref(t) for t in times])
    return times[0].value if ok else None


def started(pid):
    """When the process with this pid started (100 ns ticks); None when it is gone."""
    handle = _k32.OpenProcess(0x1000, False, pid)
    if not handle:
        return None
    try:
        return _times(handle)
    finally:
        _k32.CloseHandle(handle)


def _table():
    """(pid, parent pid, start) of every process that can be asked."""
    snapshot = _k32.CreateToolhelp32Snapshot(0x2, 0)          # TH32CS_SNAPPROCESS
    entry, rows = _Entry(), []
    entry.dwSize = ctypes.sizeof(entry)
    more = _k32.Process32FirstW(snapshot, ctypes.byref(entry))
    while more:
        rows.append((entry.th32ProcessID, entry.th32ParentProcessID))
        more = _k32.Process32NextW(snapshot, ctypes.byref(entry))
    _k32.CloseHandle(snapshot)
    timed = [(pid, parent, started(pid)) for pid, parent in rows if pid]
    return [row for row in timed if row[2]]


def tree(roots, table):
    """{pid: start} of `roots` and all they started. A process older than its "parent"
    is no child: its real parent is dead and the number was given out again."""
    found, size = dict(roots), -1
    while size != len(found):
        size = len(found)
        for pid, parent, start in table:
            if pid not in found and parent in found and start >= found[parent]:
                found[pid] = start
    return found


def end(folder):
    """The run is over: end what its agents left running, and what that has started
    since. Never raises; a second call finds nothing to do."""
    if os.name != "nt":
        return
    path, roots = os.path.join(folder, FILE), {}
    try:
        with open(path, encoding="ascii", errors="replace") as fh:
            for line in fh:
                with contextlib.suppress(ValueError):
                    pid, start = map(int, line.split())
                    if 0 < pid < 1 << 32 and started(pid) == start:
                        roots[pid] = start
    except OSError:
        return
    if roots:
        for pid, start in tree(roots, _table()).items():
            handle = _k32.OpenProcess(_ACCESS, False, pid)
            if handle:
                if pid != os.getpid() and _times(handle) == start \
                        and _k32.TerminateProcess(handle, 1):
                    _k32.WaitForSingleObject(handle, _GONE_WAIT_MS)
                _k32.CloseHandle(handle)
    with contextlib.suppress(OSError):
        os.unlink(path)
