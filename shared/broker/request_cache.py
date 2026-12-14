"""Per-page-request cache of #hub reads: one page asks for the same read once.

Why: a dashboard runs several reports and panels, each in its own process,
and each asks #filter, #tasks, and #tables for the same rows again (the
same window, the same reference tables). On a site with a few thousand
task records every repeat reads and decodes the whole task table, about a
second each. Within one page request the answer does not change unless
something is written, so the second ask can reuse the first answer.

How: the webapp gives every page request its own empty, private directory
(`JEMS_HUB_REQUEST_CACHE`, mode 0700, removed when the request ends;
partials/py_runner.php). Every process of that request inherits the
variable, so the broker in each of them shares the directory.

- **Only plain reads.** A capability is cached when the manifest marks it
  `"effect": "read"`, it does not stream, it is not in `_NEVER` (reads with
  side effects: sweeps, sign-in steps, the assistant, conversions, health),
  and #hub does not audit it (`audit_capture.capture_mode()`, decided by the
  broker before this is asked). An audited read always runs, so the audit
  log is unchanged. A write's dry run that only reads (`_DRY_RUN_READS`,
  `commit` false) is passed through as an #iam check is: it runs, and
  neither keeps, uses, nor empties an entry.
- **After the checks.** The broker validates the envelope, resolves the
  route (the caller check), and runs the permission gate before it looks
  here, so a cached answer is only ever given to a call that would have
  been allowed to run.
- **Keyed on everything the answer depends on:** client, caller,
  capability, input, the resolved target tool and instance, and the actor,
  on_behalf_of, and via the target would have seen. A capability whose
  answer does not depend on who calls it (`_CALLER_FREE`: #tasks' records,
  which its handler reads without the caller) leaves the caller out, so
  #filter's and #schedule's reads of one window are one entry and one read;
  each call still passes its own route and permission checks first.
- **Any write empties it.** A write (any capability that is not cached)
  starts a new generation and deletes every entry; the write's own process
  tree runs without the cache, so a read-modify-write under a lock reads
  what is stored. A read whose run saw a generation change (it or a call it
  made wrote something) is not kept, so a repeat runs again. An #audit
  event (`audit.record_event`, an append to a log only #audit's own reads
  show) is the exception: it changes only the log's generation (`log`), so
  it empties only the reads bound to the log, those whose run read the log
  or added to it (`mark_log`: every call of an `audit.` capability marks
  the reads its process tree runs for, the held keys, and its own). A read
  whose own run recorded an event is so never kept, and a repeat runs again
  and records again; every other read is kept through it. An #iam access
  check that records its grant mid-page (Manage's and Analyze's alerts do,
  for the human-only `alerts.acknowledge`) so no longer makes the page's
  reports, beside it, run twice. #tasks' reads of its own tables (caller
  `tasks`, `tables.read_table`) have a generation of their own
  (`store-generation`), and so do #iam's reads of who someone is (caller
  `iam`: identities, contacts, memberships, and confirmed grants, not
  #audit's log) and people's access as #iam looked it up
  (tools/iam/access_cache.py), `iam` entries; any write but an #audit event
  starts them again.
- **#iam's checks are never kept here** (`keeps_answer`): an
  `iam.check_permission` may record a denial or a human-only use in
  #audit, which a kept answer would skip, so every check runs, without
  using or emptying the cache; #iam reuses the person's look-up instead.
- **The grant epoch.** Every write through any broker of this host user,
  with or without a request cache, changes a random token beside the
  request folders (`note_write`, before and after it runs; not for an
  #audit event). #iam keeps a person's access only while the token is the
  one it saw, so a role changed in another request is seen at once. That
  includes the look-ups #iam keeps for a few seconds across requests in a
  folder beside the request folders (`host_folder`, `iam-lookups`).
- **One read at a time per key.** A dashboard's widgets, reports, and
  alerts run side by side, so the same read is often asked by several
  processes before the first answer is kept. The first to ask holds a lock
  on the key (`<key>.lock`, an advisory `flock` the system lets go of when
  the process ends) while it runs; the others wait for it and then take
  its answer, so the store is read once. A waiter whose leader kept no
  answer (it failed, or saw a write) runs the read itself. The keys a
  process holds travel to the processes it starts (`JEMS_HUB_REQUEST_HELD`),
  so a read never waits for itself, and no one waits longer than
  `WAIT_SECONDS`. #iam reads never wait (`_NO_WAIT`): #iam keeps a
  person's access itself (tools/iam/access_cache.py), and a check that
  records an #audit event must run every time anyway. Where `fcntl` is
  missing (Windows), reads do not wait, as before.
- **Private folders only.** The request folder, the folder that holds it,
  and the host folders beside it must be real folders of this user's own
  that no one else can open, so no one else can read or plant answers. On
  POSIX: owned by this user, no group or other bits. On Windows (no
  owners and modes as POSIX has): owned by this user and an access list
  that lets in only this user, SYSTEM, and the Administrators, read with
  the Windows API through ctypes. Where that cannot be told, the folder is
  not used (fail closed). `python request_cache.py <folder>` says whether
  a folder counts as private and why not.
- **Off** when the variable is unset, empty, or `off`, or the directory is
  missing or not private: every call then runs as before.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, Optional

try:
    import fcntl
except ImportError:  # Windows: reads do not wait for each other
    fcntl = None

CACHE_ENV = "JEMS_HUB_REQUEST_CACHE"
HELD_ENV = "JEMS_HUB_REQUEST_HELD"
# The longest a read waits for the same read in another process; after it,
# it runs its own (a slow leader, never a wrong answer).
WAIT_SECONDS = 60.0
# A waiter looks again every few milliseconds, at most 10 ms apart, so it
# takes the answer soon after its leader keeps it (a dashboard has a few).
_POLL_SECONDS = (0.002, 0.01)
# Tools whose reads never wait for each other: #iam keeps a person's
# access itself, per request (tools/iam/access_cache.py).
_NO_WAIT = ("iam.",)

# Reads that change something or depend on more than their input.
_NEVER = frozenset({
    "messages.sweep_messages", "files.sweep_new_files", "files.convert_markdown_to_docx",
    "iam.microsoft_login_start", "iam.microsoft_login_complete", "aide.ask", "tasks.health",
})
# Reads whose answer does not depend on the caller: the target's handler
# is not told who called (tools/tasks/record_handler.py), so the same input
# on the same target instance, for the same actor, is the same answer.
_CALLER_FREE = frozenset({"tasks.list_task_records"})
# Writes whose dry run (`commit` false) is a plain read: the handler reads,
# works out what it would change, and writes nothing. Manage's live gantt
# asks "which Automatic steps are due?" that way on every render
# (tools/widgets/views_factory.py _start_due_steps); as a write it emptied
# the page's cache, and the host's grant epoch, while the dashboard's other
# reads were under way, so they were read again. Such a dry run neither
# uses, keeps, nor empties the cache, and changes no epoch; its own reads may
# use the cache. A commit is a write as before.
_DRY_RUN_READS = frozenset({"tasks.start_automatic_steps"})
_MAX_ENTRY_BYTES = 32 * 1024 * 1024
ALL, STORE, IAM, LOG = "all", "store", "iam", "log"
# Each kind of entry has its own generation: `all` (every read the broker
# keeps), `store` (#tasks' own table reads), and `iam` (a person's access
# as #iam looked it up, tools/iam/access_cache.py). `log` counts every
# write, an #audit event included: an `all` entry whose run read or added
# to the #audit log (`mark_log`) is kept only while it is unchanged.
_GENERATIONS = {ALL: "generation", STORE: "store-generation", IAM: "iam-generation", LOG: "log-generation"}
# Beside an entry: its run read or added to the #audit log (`mark_log`).
_LOG_MARK = ".log-bound"
# Kinds a log-only write (an #audit event) leaves in place.
_KEPT_BY_LOG_ONLY = (STORE, IAM)
# The host's grant epoch: a random token every write through any broker of
# this host user changes, before and after it runs (`note_write`), in the
# folder that holds the request folders. A person's cached access is kept
# only while the token is unchanged, so a role changed by another request
# (another admin, a sweep) is seen at once, not at the end of this one.
_EPOCH = "grant-epoch"
# The host's data epoch: the same kind of token, changed only by a write the
# manifest declares (`"effect": "write"`, not an #audit event), so a page can
# tell, from one small file, whether anything a dashboard shows may have
# changed since it last drew it (the webapp's cached dashboards,
# tools/webapp/partials/view_cache.php reads it without Python).
_DATA_EPOCH = "data-epoch"
# #tasks' reads of its own tables (the task store, comments, drafts, and
# the rest) through #tables.
_STORE_READ = ("tasks", "tables.read_table")
# Writes that only append to the #audit log (an access check's or a
# tool's event), which #tasks never reads: they leave #tasks' table reads
# in place. Every other write empties every entry.
_LOG_ONLY_WRITES = frozenset({"audit.record_event"})
_IAM_CAPABILITIES = ("iam.",)
# Capabilities that read or add to the #audit log: the reads a run of
# these is part of are bound to the log (`mark_log`).
_LOG_CAPABILITIES = ("audit.",)
# #iam's reads of #audit's log (approvals) are emptied by an #audit event.
_IAM_LOG_READS = ("audit.",)


# Windows has no owners and modes as POSIX has: a folder there is this
# user's own when its owner is this user and its access list lets in no one
# else (`_windows_not_private`).
_WINDOWS = os.name == "nt"
# Who may be let in besides the user on Windows: the system itself and the
# machine's administrators (as every folder in a user's profile does), and
# the placeholders that stand for a folder's owner (CREATOR OWNER, for what
# is made inside it, and OWNER RIGHTS), who must be this user.
_WINDOWS_ALSO_ALLOWED = frozenset({"S-1-5-18", "S-1-5-32-544", "S-1-3-0", "S-1-3-4"})
# Owners besides the user: an elevated administrator's folders may be owned
# by the Administrators group.
_WINDOWS_OWNERS_ALSO = frozenset({"S-1-5-32-544"})
_ACCESS_ALLOWED, _ACCESS_DENIED = 0, 1
_REPARSE_POINT = 0x400  # FILE_ATTRIBUTE_REPARSE_POINT: a link or a junction


def _private(*folders: Path) -> bool:
    """Every folder is a real directory of this user's own, closed to
    everyone else. Where that cannot be told, it is not (fail closed)."""
    for folder in folders:
        if not folder.is_dir() or folder.is_symlink():
            return False
        if _WINDOWS:
            if _windows_not_private(folder) is not None:
                return False
            continue
        if not hasattr(os, "getuid"):
            return False
        try:
            info = folder.lstat()
        except OSError:
            return False
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            return False
    return True


def _windows_not_private(folder: Path) -> Optional[str]:
    """Why a Windows folder is not this user's own and closed to everyone
    else, or None when it is: no link or junction, owned by this user, and
    an access list that lets in only this user, the system, and the
    administrators, on the folder and on what is made in it. Anything it
    cannot read or does not know (no access list, a kind of entry it does
    not check) counts against the folder."""
    try:
        if getattr(folder.lstat(), "st_file_attributes", 0) & _REPARSE_POINT:
            return "a link or junction"
        security = _windows_security(folder)
    except Exception as error:  # noqa: BLE001 - any failure fails closed
        return f"its security could not be read ({type(error).__name__}: {error})"
    if security is None:
        return "its security could not be read"
    user, owner, entries = security
    if not user:
        return "this user could not be told"
    if owner != user and owner not in _WINDOWS_OWNERS_ALSO:
        return f"owned by {owner}, not this user ({user})"
    if entries is None:
        return "it has no access list (open to everyone)"
    for kind, sid in entries:
        if kind == _ACCESS_DENIED:
            continue
        if kind != _ACCESS_ALLOWED or sid is None:
            return f"an access entry of a kind not checked ({kind})"
        if sid != user and sid not in _WINDOWS_ALSO_ALLOWED:
            return f"its access list lets in {sid}"
    return None


def _windows_security(folder: Path):
    """(this process's user, the folder's owner, its access list as
    [(entry kind, who)] or None when it has none), as string SIDs, read
    with the Windows API through ctypes; None when it cannot be read."""
    import ctypes
    from ctypes import wintypes

    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    p_void = ctypes.c_void_p
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.LocalFree.argtypes = [p_void]
    kernel32.LocalFree.restype = p_void
    advapi32.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    advapi32.OpenProcessToken.restype = wintypes.BOOL
    advapi32.GetTokenInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, p_void, wintypes.DWORD,
                                             ctypes.POINTER(wintypes.DWORD)]
    advapi32.GetTokenInformation.restype = wintypes.BOOL
    advapi32.ConvertSidToStringSidW.argtypes = [p_void, ctypes.POINTER(wintypes.LPWSTR)]
    advapi32.ConvertSidToStringSidW.restype = wintypes.BOOL
    advapi32.GetNamedSecurityInfoW.argtypes = [wintypes.LPCWSTR, ctypes.c_int, wintypes.DWORD,
                                               ctypes.POINTER(p_void), ctypes.POINTER(p_void),
                                               ctypes.POINTER(p_void), ctypes.POINTER(p_void),
                                               ctypes.POINTER(p_void)]
    advapi32.GetNamedSecurityInfoW.restype = wintypes.DWORD
    advapi32.GetAce.argtypes = [p_void, wintypes.DWORD, ctypes.POINTER(p_void)]
    advapi32.GetAce.restype = wintypes.BOOL

    class AclHeader(ctypes.Structure):
        _fields_ = [("revision", ctypes.c_ubyte), ("sbz1", ctypes.c_ubyte), ("size", ctypes.c_ushort),
                    ("count", ctypes.c_ushort), ("sbz2", ctypes.c_ushort)]

    class AceHeader(ctypes.Structure):
        _fields_ = [("kind", ctypes.c_ubyte), ("flags", ctypes.c_ubyte), ("size", ctypes.c_ushort)]

    def sid_string(sid) -> Optional[str]:
        text = wintypes.LPWSTR()
        if not sid or not advapi32.ConvertSidToStringSidW(sid, ctypes.byref(text)):
            return None
        try:
            return text.value
        finally:
            kernel32.LocalFree(ctypes.cast(text, p_void))

    token = wintypes.HANDLE()
    if not advapi32.OpenProcessToken(kernel32.GetCurrentProcess(), 0x0008, ctypes.byref(token)):  # TOKEN_QUERY
        return None
    try:
        size = wintypes.DWORD()
        advapi32.GetTokenInformation(token, 1, None, 0, ctypes.byref(size))  # TokenUser
        if not size.value:
            return None
        buffer = ctypes.create_string_buffer(size.value)
        if not advapi32.GetTokenInformation(token, 1, ctypes.cast(buffer, p_void), size, ctypes.byref(size)):
            return None
        # TOKEN_USER starts with a pointer to the user's SID.
        user = sid_string(ctypes.cast(buffer, ctypes.POINTER(p_void))[0])
    finally:
        kernel32.CloseHandle(token)

    owner, dacl, descriptor = p_void(), p_void(), p_void()
    # SE_FILE_OBJECT; OWNER_SECURITY_INFORMATION | DACL_SECURITY_INFORMATION
    if advapi32.GetNamedSecurityInfoW(str(folder), 1, 0x1 | 0x4, ctypes.byref(owner), None,
                                      ctypes.byref(dacl), None, ctypes.byref(descriptor)) != 0:
        return None
    try:
        owner_sid = sid_string(owner)
        if not dacl.value:
            return user, owner_sid, None
        entries = []
        for index in range(AclHeader.from_address(dacl.value).count):
            ace = p_void()
            if not advapi32.GetAce(dacl, index, ctypes.byref(ace)):
                return None
            kind = AceHeader.from_address(ace.value).kind
            # An allowed or denied entry: its header, its access mask, then
            # the SID.
            sid = sid_string(p_void(ace.value + 8)) if kind in (_ACCESS_ALLOWED, _ACCESS_DENIED) else None
            entries.append((kind, sid))
        return user, owner_sid, entries
    finally:
        kernel32.LocalFree(descriptor)


def directory() -> Optional[Path]:
    """This request's cache directory, or None when the cache is off or the
    directory is not private (it and its parent must be this user's own
    and closed to everyone else, so no one else can read or plant answers)."""
    value = os.environ.get(CACHE_ENV, "").strip()
    if not value or value.lower() == "off":
        return None
    path = Path(value)
    if not _private(path, path.parent):
        return None
    return path


def cacheable(capability: Dict[str, Any]) -> bool:
    return (capability.get("effect") == "read" and capability.get("stream") is not True
            and capability.get("name") not in _NEVER)


def dry_run_read(envelope: Dict[str, Any]) -> bool:
    """Whether this call is a dry run that only reads (`_DRY_RUN_READS`,
    with `commit` false in its input)."""
    data = envelope.get("input")
    return (envelope.get("capability") in _DRY_RUN_READS and isinstance(data, dict)
            and data.get("commit") is False)


def key(envelope: Dict[str, Any], route: Dict[str, Any], ctx: Dict[str, Any]) -> str:
    caller = None if envelope.get("capability") in _CALLER_FREE else envelope.get("caller")
    material = json.dumps({
        "client": envelope.get("client"), "caller": caller,
        "capability": envelope.get("capability"), "input": envelope.get("input"),
        "tool": route.get("target_tool"), "instance": route.get("target_instance"),
        "actor": ctx.get("actor"), "on_behalf_of": ctx.get("on_behalf_of"), "via": ctx.get("via"),
    }, sort_keys=True, separators=(",", ":"), ensure_ascii=True, default=str)
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def keeps_answer(capability: str) -> bool:
    """Whether the broker keeps this read's answer. Not for #iam's own
    capabilities: a check may record an #audit event (a denial, a
    human-only use) that a kept answer would skip, so every check runs.
    #iam keeps the person's look-up itself (tools/iam/access_cache.py), so
    a check costs one run, not the three to five reads of a look-up."""
    return not capability.startswith(_IAM_CAPABILITIES)


def scope(envelope: Dict[str, Any]) -> str:
    """Which writes empty this read's entry: `store` for #tasks' own table
    reads (the task store), `iam` for #iam's reads of who someone is (its
    identities, contacts, and memberships, caller `iam`; not #audit's
    log), `all` for every other read."""
    caller, capability = envelope.get("caller"), str(envelope.get("capability") or "")
    if (caller, capability) == _STORE_READ:
        return STORE
    if caller == "iam" and not capability.startswith(_IAM_LOG_READS):
        return IAM
    return ALL


def _generation_file(kind: str) -> str:
    return _GENERATIONS[kind]


def _entry_file(entry: str, kind: str) -> str:
    return f"{entry}.json" if kind == ALL else f"{entry}.{kind}.json"


def _number(cache: Path, kind: str) -> int:
    try:
        return int((cache / _generation_file(kind)).read_text(encoding="ascii").strip() or 0)
    except (OSError, ValueError):
        return 0


def generation(cache: Path, kind: str = ALL) -> Any:
    """The kind's generation in this request. For `iam` entries it also
    carries the host's grant epoch (`gen:epoch`), so a write in any request
    empties them; None when the epoch cannot be read (nothing is kept). For
    `all` entries it also carries the log's (`all/log`): an #audit event
    changes only that part, which only a log-bound entry minds."""
    number = _number(cache, kind)
    if kind == ALL:
        return f"{number}/{_number(cache, LOG)}"
    if kind != IAM:
        return number
    epoch = grant_epoch(cache)
    return None if epoch is None else f"{number}:{epoch}"


def generation_epoch(started: Any) -> Optional[str]:
    """The host's grant epoch an `iam` generation (`gen:epoch`) carries, or
    None when there is none (nothing may be kept then)."""
    if not isinstance(started, str) or ":" not in started:
        return None
    return started.partition(":")[2]


def touches_log(capability: str) -> bool:
    """Whether a call reads or adds to the #audit log."""
    return capability.startswith(_LOG_CAPABILITIES)


def mark_log(cache: Path, own: Optional[str] = None) -> None:
    """This call reads or adds to the #audit log: every read its process
    tree is running for (the held keys), and its own entry (`own`, for an
    #audit read the broker keeps), is bound to the log, so an #audit event
    in the request empties it, and one its own run recorded keeps it from
    being kept (a repeat runs again and records again)."""
    for entry in sorted(_held() | ({own} if own else set())):
        try:
            os.close(os.open(cache / f"{entry}{_LOG_MARK}",
                             os.O_WRONLY | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600))
        except OSError:
            pass


def _log_bound(cache: Path, entry: str) -> bool:
    return (cache / f"{entry}{_LOG_MARK}").exists()


def _same(stored: Any, current: Any, kind: str, bound: bool) -> bool:
    """Whether an answer kept (or started) at `stored` holds at `current`:
    for an `all` entry not bound to the log, the log's part may differ."""
    if kind != ALL or bound or not isinstance(stored, str) or not isinstance(current, str):
        return stored == current
    return stored.partition("/")[0] == current.partition("/")[0]


def written(cache: Path, kind: str = ALL) -> bool:
    """Whether this request has written anything that empties `kind`."""
    return _number(cache, kind) > 0


def host_folder(cache: Path, name: str) -> Optional[Path]:
    """A folder of this host user's own beside the request folders (made
    0700 on first use), shared by every request of the host: None when it
    cannot be made or is not private. Its contents outlive a request, so
    only what is checked against the grant epoch belongs there
    (tools/iam/access_cache.py keeps people's look-ups in one)."""
    folder = cache.parent / name
    try:
        folder.mkdir(mode=0o700)
    except FileExistsError:
        pass
    except OSError:
        return None
    return folder if _private(folder) else None


def lookup(cache: Path, entry: str, request_id: str, kind: str = ALL) -> Optional[dict]:
    """A stored successful response for this key in the current
    generation, with this call's request id, or None."""
    try:
        with open(cache / _entry_file(entry, kind), encoding="utf-8") as handle:
            stored = json.load(handle)
    except (OSError, ValueError):
        return None
    current = generation(cache, kind)
    if current is None or not isinstance(stored, dict):
        return None
    bound = stored.get("log_bound") is not False or _log_bound(cache, entry)
    if not _same(stored.get("generation"), current, kind, bound):
        return None
    response = stored.get("response")
    if not isinstance(response, dict) or response.get("status") != "succeeded":
        return None
    return {**response, "request_id": request_id}


def store(cache: Path, entry: str, started_generation: int, response: dict, kind: str = ALL,
          printed: Optional[str] = None) -> None:
    """Keep a successful response, unless something was written since the
    read started. `printed` is the JSON text the target printed for
    `response` (the broker's), kept as it is rather than encoded again."""
    bound = _log_bound(cache, entry)
    if (started_generation is None or response.get("status") != "succeeded"
            or not _same(started_generation, generation(cache, kind), kind, bound)):
        return
    head = '{"generation":' + json.dumps(started_generation) + ',"log_bound":' + json.dumps(bound)
    if isinstance(printed, str) and printed.startswith("{"):
        data = head + ',"response":' + printed + "}"
    else:
        data = head + ',"response":' + json.dumps(response, separators=(",", ":"), ensure_ascii=False) + "}"
    if len(data) > _MAX_ENTRY_BYTES:
        return
    try:
        fd, temp = tempfile.mkstemp(dir=cache, prefix=".entry-")
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(data)
        os.replace(temp, cache / _entry_file(entry, kind))
    except OSError:
        return


def _bump(cache: Path, kind: str) -> None:
    fd, temp = tempfile.mkstemp(dir=cache, prefix=".gen-")
    with os.fdopen(fd, "w", encoding="ascii") as handle:
        handle.write(str(_number(cache, kind) + 1))
    os.replace(temp, cache / _generation_file(kind))


def invalidate(cache: Path, capability: Optional[str] = None) -> None:
    """A write: start a new generation and drop every entry. A write that
    only adds to the #audit log (`_LOG_ONLY_WRITES`) changes only the log's
    generation: it keeps #tasks' own table reads, people's access (#iam),
    and every other read whose run neither read nor added to the log; a
    log-bound one is no longer taken (`lookup`)."""
    log_only = capability in _LOG_ONLY_WRITES
    try:
        _bump(cache, LOG)
        if log_only:
            return
        _bump(cache, ALL)
        for kind in _KEPT_BY_LOG_ONLY:
            _bump(cache, kind)
        for item in cache.iterdir():
            if item.suffix == ".json":
                try:
                    item.unlink()
                except OSError:
                    pass
    except OSError:
        return


def _epoch_folder(cache: Optional[Path]) -> Optional[Path]:
    """Where the grant epoch lives: the folder that holds this request's
    folder, or, for a process with no request cache (a command line, a
    sweep, a write's own processes), the webapp's default one
    (`<temp>/jems-request-cache-<uid>`, as partials/py_runner.php makes
    it), when it exists and is private."""
    if cache is not None:
        return cache.parent
    if not hasattr(os, "getuid"):
        return None
    folder = Path(tempfile.gettempdir()) / f"jems-request-cache-{os.getuid()}"
    return folder if _private(folder) else None


def note_write(capability: Optional[str], cache: Optional[Path] = None) -> None:
    """A write ran or is about to: change the host's grant epoch, so no
    request keeps a person's access it looked up before (`grant_epoch`).
    Called for every write, with or without a request cache. A log-only
    write (an #audit event) changes no one's access and leaves it."""
    if capability in _LOG_ONLY_WRITES:
        return
    folder = _epoch_folder(cache)
    if folder is None:
        return
    try:
        fd, temp = tempfile.mkstemp(dir=folder, prefix=".epoch-")
        with os.fdopen(fd, "w", encoding="ascii") as handle:
            handle.write(os.urandom(12).hex())
        os.replace(temp, folder / _EPOCH)
    except OSError:
        return


def note_data_write(capability: Optional[str], cache: Optional[Path] = None) -> None:
    """A declared write ran or is about to: change the host's data epoch
    (`_DATA_EPOCH`), beside the grant epoch. An #audit event, which only
    appends to a log, leaves it."""
    if capability in _LOG_ONLY_WRITES:
        return
    folder = _epoch_folder(cache)
    if folder is None:
        return
    try:
        fd, temp = tempfile.mkstemp(dir=folder, prefix=".data-epoch-")
        with os.fdopen(fd, "w", encoding="ascii") as handle:
            handle.write(os.urandom(12).hex())
        os.replace(temp, folder / _DATA_EPOCH)
    except OSError:
        return


def data_epoch(folder: Path) -> Optional[str]:
    """The host's data epoch in `folder` (the one holding the request
    folders): "" before any write has set one, None when it cannot be read."""
    try:
        return (folder / _DATA_EPOCH).read_text(encoding="ascii").strip()
    except FileNotFoundError:
        return ""
    except OSError:
        return None


def grant_epoch(cache: Path) -> Optional[str]:
    """The host's grant epoch as this request sees it: "" before any write
    has set one, None when it cannot be read (then nothing is kept)."""
    try:
        return (cache.parent / _EPOCH).read_text(encoding="ascii").strip()
    except FileNotFoundError:
        return ""
    except OSError:
        return None


def without_cache(env: Dict[str, str]) -> None:
    """A write's own processes read what is stored, not this cache."""
    env.pop(CACHE_ENV, None)
    env.pop(HELD_ENV, None)


class Flight:
    """This process's turn at one key: `waited` is True when another
    process of the request held it first (so its answer may now be kept)."""

    def __init__(self, handle, waited: bool):
        self._handle, self.waited = handle, waited

    def release(self) -> None:
        if self._handle is None:
            return
        try:
            fcntl.flock(self._handle.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        self._handle.close()
        self._handle = None


def claim(cache: Path, entry: str, capability: str, wait_seconds: float = WAIT_SECONDS) -> Optional[Flight]:
    """Take this request's turn at `entry`, waiting while another of its
    processes reads the same; None when reads do not wait here (no
    `fcntl`, an #iam read, a key this process tree already holds, or the
    lock cannot be made)."""
    if fcntl is None or capability.startswith(_NO_WAIT) or entry in _held():
        return None
    try:
        fd = os.open(cache / f"{entry}.lock", os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    except OSError:
        return None
    handle = os.fdopen(fd, "r+b")
    deadline, pause, waited = time.monotonic() + wait_seconds, _POLL_SECONDS[0], False
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return Flight(handle, waited)
        except BlockingIOError:
            pass
        except OSError:
            handle.close()
            return None
        if time.monotonic() >= deadline:
            handle.close()
            return None
        waited = True
        time.sleep(pause)
        pause = min(pause * 2, _POLL_SECONDS[1])


def _held() -> set:
    return set(filter(None, os.environ.get(HELD_ENV, "").split(",")))


def hold(env: Dict[str, str], entry: str) -> None:
    """The target's processes see `entry` as held, so a read of the same
    key inside them runs instead of waiting for this one."""
    env[HELD_ENV] = ",".join(sorted(_held() | {entry}))


if __name__ == "__main__":
    # `python request_cache.py <folder>`: whether a cache folder counts as
    # private here, and why not (for checking a host, Windows above all).
    import sys

    for name in sys.argv[1:] or [str(Path(tempfile.gettempdir()) / "jems-request-cache-0")]:
        path = Path(name)
        reason = None
        if not path.is_dir() or path.is_symlink():
            reason = "not a real folder"
        elif _WINDOWS:
            reason = _windows_not_private(path)
        elif not _private(path):
            reason = "not this user's own, or open to others"
        print(f"{path}: {'private' if reason is None else 'not private: ' + reason}")
