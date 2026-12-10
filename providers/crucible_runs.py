"""Bounded access to controller-owned Crucible historical run data."""

from __future__ import annotations

import inspect
import json
import re
import shlex
from pathlib import PurePosixPath
from typing import Any

MAX_CRUCIBLE_RUNFILE_BYTES = 8 * 1024 * 1024
CRUCIBLE_RUNFILE_READ_PAGE_BYTES = 40_000
MAX_CRUCIBLE_RUN_METADATA_BYTES = 1024 * 1024
MAX_CRUCIBLE_RESULT_SUMMARY_BYTES = 1024 * 1024
MAX_SSH_RUN_DIRECTORIES = 10_000
MAX_LOCAL_RUN_PAGES = 10
LOCAL_RUN_PAGE_SIZE = 1000

_REMOTE_RUN_ROOT_RESOLVER = r"""import json,os,pathlib,re,shlex,subprocess
def configured_home():
  home=os.environ.get("CRUCIBLE_HOME")
  sysconfig=pathlib.Path("/etc/sysconfig/crucible")
  if not home and sysconfig.is_file() and not sysconfig.is_symlink():
    if sysconfig.stat().st_size>65536: raise RuntimeError("Crucible sysconfig is oversized")
    with sysconfig.open("r",encoding="utf-8") as source:
      for line in source:
        if len(line)>4096: continue
        match=re.fullmatch(r"\s*(?:export\s+)?CRUCIBLE_HOME=(?:['\"]([^'\"]+)['\"]|([^\s#]+))\s*(?:#.*)?",line)
        if match: home=match.group(1) or match.group(2); break
  # The installed agentic-perf controller contract defaults to /opt/crucible.
  # Use it only when its installed CLI config is present and verifiable.
  if not home and pathlib.Path("/opt/crucible/bin/base").is_file(): home="/opt/crucible"
  if not home: raise RuntimeError("Crucible installation home is not configured")
  return pathlib.Path(home).resolve(strict=True)
def installed_run_root(home):
  base=home/"bin/base"
  if not base.is_file() or base.is_symlink(): raise RuntimeError("installed Crucible base config is unavailable")
  if base.stat().st_size>2*1024*1024: raise RuntimeError("installed Crucible base config is oversized")
  var_crucible=None; configured=None
  with base.open("r",encoding="utf-8") as source:
    for line in source:
      if len(line)>4096: continue
      match=re.fullmatch(r"\s*var_crucible=(?:['\"]([^'\"]+)['\"]|([^\s#]+))\s*",line)
      if match: var_crucible=match.group(1) or match.group(2)
      match=re.fullmatch(r"\s*var_run_crucible=(?:['\"]([^'\"]+)['\"]|([^\s#]+))\s*",line)
      if match: configured=match.group(1) or match.group(2)
      if var_crucible and configured: break
  if configured and "${var_crucible}" in configured:
    if not var_crucible: raise RuntimeError("installed run-root variable is unresolved")
    configured=configured.replace("${var_crucible}",var_crucible)
  if not configured or "$" in configured: raise RuntimeError("installed run root is not a supported literal configuration")
  candidate=pathlib.Path(configured)
  if not candidate.is_absolute(): candidate=home/candidate
  return candidate.resolve(strict=True)
def canonical_run_root(candidate):
  root=pathlib.Path(candidate).resolve(strict=True)
  if not root.is_dir() or root==pathlib.Path("/"): raise RuntimeError("controller run root is invalid")
  return root
def configured_run_root():
  result=None
  try:
    result=subprocess.run(["podman","inspect","--format","{{json .Config.Entrypoint}}|{{json .Config.Cmd}}","crucible-mcp-server"],capture_output=True,text=True,timeout=5,check=True)
  except Exception:
    # Historical run access must work when MCP is stopped or absent; in that
    # case the persistent installed CLI configuration is authoritative.
    pass
  else:
    parts=result.stdout.split("|",1)
    if len(parts)!=2: raise RuntimeError("invalid controller service command")
    argv=[]
    for raw in parts:
      parsed=json.loads(raw)
      if parsed is None: continue
      if not isinstance(parsed,list) or not all(isinstance(item,str) for item in parsed): raise RuntimeError("invalid controller service command")
      for item in parsed:
        argv.extend(shlex.split(item) if item.startswith("--") or " --run-root" in item or " --crucible-home" in item else [item])
    service_home=None; configured=None; index=0
    while index<len(argv):
      item=argv[index]
      if item in ("--crucible-home","--run-root"):
        if index+1>=len(argv): raise RuntimeError("incomplete controller service command")
        if item=="--crucible-home": service_home=pathlib.Path(argv[index+1]).resolve(strict=True)
        else: configured=argv[index+1]
        index+=2; continue
      if item.startswith("--crucible-home="): service_home=pathlib.Path(item.split("=",1)[1]).resolve(strict=True)
      if item.startswith("--run-root="): configured=item.split("=",1)[1]
      index+=1
    if configured is not None:
      candidate=pathlib.Path(configured)
      if not candidate.is_absolute():
        if service_home is None: service_home=configured_home()
        candidate=service_home/candidate
      return canonical_run_root(candidate)
    home=service_home or configured_home()
    return canonical_run_root(installed_run_root(home))
  return canonical_run_root(installed_run_root(configured_home()))
"""

_REMOTE_NOFOLLOW_OPEN_HELPER = r"""
import os,stat
if not hasattr(os,"O_NOFOLLOW") or not hasattr(os,"O_DIRECTORY"):
  raise RuntimeError("safe no-follow file access is unavailable")
_DIR_FLAGS=os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW|getattr(os,"O_CLOEXEC",0)
_FILE_FLAGS=os.O_RDONLY|os.O_NOFOLLOW|getattr(os,"O_CLOEXEC",0)
def open_beneath_directory(base_fd,parts):
  current=os.dup(base_fd)
  try:
    for name in parts:
      if not name or name in (".","..") or "/" in name:
        raise OSError("unsafe path component")
      following=os.open(name,_DIR_FLAGS,dir_fd=current)
      os.close(current)
      current=following
    return current
  except Exception:
    os.close(current)
    raise
def open_beneath_file(base_fd,parts):
  if not parts: raise OSError("empty file path")
  current=os.dup(base_fd)
  try:
    for name in parts[:-1]:
      if not name or name in (".","..") or "/" in name:
        raise OSError("unsafe path component")
      following=os.open(name,_DIR_FLAGS,dir_fd=current)
      os.close(current)
      current=following
    name=parts[-1]
    if not name or name in (".","..") or "/" in name:
      raise OSError("unsafe path component")
    fd=os.open(name,_FILE_FLAGS,dir_fd=current)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
      os.close(fd)
      raise OSError("not a regular file")
    return fd
  finally:
    os.close(current)
"""


def decode_crucible_result(raw: object) -> dict[str, Any]:
    """Decode the JSON object returned by the Crucible MCP adapter."""
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError("Crucible returned invalid JSON") from exc
        if isinstance(payload, dict):
            return payload
    raise ValueError("Crucible returned a non-object response")


async def find_local_crucible_run(
    adapter: Any | None,
    run_id: str,
    *,
    ssh: Any | None = None,
    controller: str | None = None,
    max_pages: int = MAX_LOCAL_RUN_PAGES,
) -> tuple[dict[str, Any] | None, str | None]:
    """Find a run by exact ID, preferring MCP and falling back to SSH metadata.

    The fallback scans only canonical run directories under the configured
    Crucible service run root.
    and extracts IDs from Crucible's four documented Rickshaw metadata paths.
    It never infers an ID from a directory name or returns metadata contents.
    """
    if not isinstance(run_id, str) or not run_id.strip():
        return None, "A non-empty Crucible run ID is required."
    run_id = run_id.strip()
    listing_error: str | None = None
    listing_exception: Exception | None = None
    matches: list[dict[str, Any]] = []
    offset = 0
    listing_complete = False
    if adapter is not None:
        try:
            for _ in range(max_pages):
                raw = await adapter.call_tool(
                    "list_local_runs",
                    {"limit": LOCAL_RUN_PAGE_SIZE, "offset": offset},
                )
                payload = decode_crucible_result(raw)
                runs = payload.get("runs")
                if not isinstance(runs, list):
                    listing_error = "Crucible returned an invalid local-run listing."
                    break
                for run in runs:
                    if isinstance(run, dict) and run.get("run_id") == run_id:
                        matches.append(run)
                if payload.get("complete") is True:
                    listing_complete = True
                    break
                next_offset = payload.get("next_offset")
                if type(next_offset) is not int or next_offset <= offset:
                    listing_error = "Crucible local-run listing is incomplete or has an invalid cursor."
                    break
                offset = next_offset
            else:
                listing_error = (
                    "Crucible local-run listing exceeded its bounded page limit."
                )
        except Exception as exc:
            if ssh is None or not isinstance(controller, str) or not controller.strip():
                raise
            listing_exception = exc
            listing_error = (
                f"Crucible local-run listing is unavailable ({type(exc).__name__})."
            )

    if len(matches) > 1:
        return None, "Crucible returned multiple local runs with the same run ID."
    if len(matches) == 1 and listing_complete:
        run = matches[0]
        path, path_error = validate_crucible_run_path(run.get("path"))
        if path_error or path is None:
            return None, path_error or "Crucible's local-run entry has no safe path."
        return {**run, "path": path}, None

    if ssh is not None and isinstance(controller, str) and controller.strip():
        run, fallback_error = await find_local_crucible_run_over_ssh(
            ssh, controller, run_id
        )
        if run is not None:
            return run, fallback_error
        if listing_exception is not None:
            raise listing_exception
        if fallback_error:
            return None, fallback_error
    if matches and not listing_complete:
        return (
            None,
            listing_error or "Crucible returned a run match in an incomplete listing.",
        )
    return (
        None,
        listing_error or "The run ID was not found in Crucible's local-run listing.",
    )


async def get_local_crucible_run_summary(
    adapter: Any | None,
    run_id: str,
    *,
    ssh: Any | None = None,
    controller: str | None = None,
    ticket_id: str = "",
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, str | BaseException | None]:
    """Resolve an exact historical run and request its local result summary.

    The returned run record remains available when the run exists but its
    result summary does not, which lets callers report failed runs accurately
    and still satisfy an independent runfile request.
    """
    run, error = await find_local_crucible_run(
        adapter, run_id, ssh=ssh, controller=controller
    )
    if error or run is None:
        return None, None, error or "The historical Crucible run was not found."

    run_root = run.pop("_run_root", None)
    path, path_error = validate_crucible_run_path(run.get("path"), run_root=run_root)
    if path_error or path is None:
        return None, None, path_error or "Crucible returned an invalid run path."
    run["path"] = path

    mcp_error: BaseException | None = None
    if adapter is not None:
        try:
            raw = await adapter.call_tool("get_local_run_summary", {"run_path": path})
            return decode_crucible_result(raw), run, None
        except Exception as exc:
            mcp_error = exc

    if ssh is not None and isinstance(controller, str) and controller.strip():
        summary, summary_error = await read_crucible_result_summary_over_ssh(
            ssh,
            controller,
            path,
            ticket_id=ticket_id,
        )
        if summary is not None:
            return (
                {
                    "run_path": path,
                    "result_status": "available",
                    "summary": summary,
                },
                run,
                None,
            )
        if summary_error:
            if (
                mcp_error is not None
                and "no run/result-summary.json" not in summary_error
            ):
                return None, run, mcp_error
            return None, run, summary_error

    if mcp_error is not None:
        return None, run, mcp_error
    return None, run, "Crucible MCP and SSH result-summary access are unavailable."


def crucible_run_lookup_command(run_id: str) -> str:
    """Build a bounded reader for Crucible's documented run metadata files."""
    if not isinstance(run_id, str) or not run_id.strip() or len(run_id) > 512:
        raise ValueError("A valid exact Crucible run ID is required")
    script = (
        _REMOTE_RUN_ROOT_RESOLVER
        + _REMOTE_NOFOLLOW_OPEN_HELPER
        + r"""
import errno,json,lzma,os,pathlib,sys
root=configured_run_root()
target=sys.argv[1]
limit=1048576; max_dirs=10000; matches=[]; scanned=0
metadata_paths=("run/rickshaw-run.json","run/rickshaw-run.json.xz","config/rickshaw-run.json","config/rickshaw-run.json.xz")
root_fd=os.open(str(root),_DIR_FLAGS)
try:
  entries=os.listdir(root_fd)
  for entry_name in entries:
    try:
      run_fd=open_beneath_directory(root_fd,(entry_name,))
    except OSError as error:
      if error.errno in (errno.ENOENT,errno.ENOTDIR,errno.ELOOP,errno.ENAMETOOLONG): continue
      print(json.dumps({"complete":False,"error":"run directory could not be opened safely"})); raise SystemExit(0)
    scanned+=1
    if scanned>max_dirs:
      os.close(run_fd)
      print(json.dumps({"complete":False,"error":"run directory scan limit exceeded"})); raise SystemExit(0)
    run=root/entry_name
    selected_fd=None; selected_name=None
    try:
      for relative in metadata_paths:
        try:
          selected_fd=open_beneath_file(run_fd,tuple(relative.split("/")))
          selected_name=relative
          break
        except FileNotFoundError:
          continue
      if selected_fd is None: continue
      before=os.fstat(selected_fd)
      if before.st_size>limit:
        print(json.dumps({"complete":False,"error":"run metadata exceeds 1 MiB"})); raise SystemExit(0)
      if selected_name.endswith(".xz"):
        with os.fdopen(os.dup(selected_fd),"rb") as compressed:
          with lzma.LZMAFile(compressed,"rb") as source: raw=source.read(limit+1)
      else:
        with os.fdopen(os.dup(selected_fd),"rb") as source: raw=source.read(limit+1)
      after=os.fstat(selected_fd)
      if len(raw)>limit:
        print(json.dumps({"complete":False,"error":"decompressed run metadata exceeds 1 MiB"})); raise SystemExit(0)
      if (before.st_dev,before.st_ino,before.st_size,before.st_mtime_ns,before.st_ctime_ns)!=(after.st_dev,after.st_ino,after.st_size,after.st_mtime_ns,after.st_ctime_ns):
        print(json.dumps({"complete":False,"error":"run metadata changed while being read"})); raise SystemExit(0)
      metadata=json.loads(raw.decode("utf-8"))
      if not isinstance(metadata,dict): raise ValueError("metadata root is not an object")
    except SystemExit:
      raise
    except Exception:
      print(json.dumps({"complete":False,"error":"run metadata could not be read safely"})); raise SystemExit(0)
    finally:
      if selected_fd is not None: os.close(selected_fd)
      os.close(run_fd)
    run_id=metadata.get("run-id") or metadata.get("id")
    if run_id==target:
      record={"run_id":run_id,"path":str(run)}
      for key in ("status","state"):
        if isinstance(metadata.get(key),str): record["status"]=metadata[key]; break
      matches.append(record)
      if len(matches)>1: break
  print(json.dumps({"complete":True,"runs":matches,"scanned":scanned,"run_root":str(root)}))
finally:
  os.close(root_fd)
"""
    )
    return "python3 -c " + shlex.quote(script) + " " + shlex.quote(run_id.strip())


async def find_local_crucible_run_over_ssh(
    ssh: Any, controller: str, run_id: str, *, timeout: int = 30
) -> tuple[dict[str, Any] | None, str | None]:
    """Enumerate bounded trusted run metadata over the ticket SSH connection."""
    try:
        command = crucible_run_lookup_command(run_id)
    except ValueError as exc:
        return None, str(exc)
    kwargs: dict[str, Any] = {"timeout": timeout, "mutating": False}
    try:
        parameters = inspect.signature(ssh.run).parameters.values()
        if not any(
            parameter.name == "mutating"
            or parameter.kind is inspect.Parameter.VAR_KEYWORD
            for parameter in parameters
        ):
            kwargs.pop("mutating")
    except (TypeError, ValueError):
        kwargs.pop("mutating")
    result = await ssh.run(controller, command, **kwargs)
    if getattr(result, "exit_code", 1) != 0:
        return None, (
            "The controller could not verify Crucible's configured run root and "
            "complete the bounded run metadata scan."
        )
    try:
        payload = decode_crucible_result(getattr(result, "stdout", ""))
    except (TypeError, ValueError, json.JSONDecodeError):
        return None, "The controller returned an invalid run metadata scan result."
    if payload.get("complete") is not True:
        return None, str(
            payload.get("error") or "The run metadata scan was incomplete."
        )
    matches = payload.get("runs")
    if not isinstance(matches, list):
        return None, "The controller returned an invalid run metadata match list."
    if len(matches) > 1:
        return None, "Multiple Crucible run metadata records matched the exact run ID."
    if not matches:
        return None, "The exact run ID was not found in Crucible run metadata."
    run = matches[0]
    if not isinstance(run, dict) or run.get("run_id") != run_id:
        return None, "The controller returned a non-matching run metadata record."
    run_root = payload.get("run_root")
    if not isinstance(run_root, str):
        return None, "The controller did not report its configured run root."
    path, path_error = validate_crucible_run_path(run.get("path"), run_root=run_root)
    if path_error or path is None:
        return None, path_error or "The run metadata record has no safe path."
    return {**run, "path": path}, None


def validate_crucible_run_path(
    run_path: object, *, run_root: object | None = None
) -> tuple[str | None, str | None]:
    """Constrain a listed run path, optionally below a verified configured root."""
    if not isinstance(run_path, str) or not run_path or len(run_path) > 2048:
        return None, "Crucible returned an invalid run path."
    if "\\" in run_path or any(ord(char) < 32 for char in run_path):
        return None, "Crucible returned an invalid run path."
    if any(part in {"", ".", ".."} for part in run_path.split("/")[1:]):
        return None, "Crucible returned an unsafe run path."
    path = PurePosixPath(run_path)
    if not path.is_absolute():
        return None, "Crucible returned a non-absolute run path."
    if run_root is not None:
        if not isinstance(run_root, str) or len(run_root) > 2048:
            return None, "The configured Crucible run root is invalid."
        root = PurePosixPath(run_root)
        if (
            not root.is_absolute()
            or root == PurePosixPath("/")
            or any(part in {".", ".."} for part in run_root.split("/")[1:])
            or path == root
            or root not in path.parents
        ):
            return None, "The listed run is outside the verified Crucible run root."
    return path.as_posix(), None


async def observe_crucible_run_keys(
    ssh: Any, controller: str, run_path: object
) -> tuple[str, str]:
    """Inspect only this job's key file metadata and controller authorization marker."""
    path, error = validate_crucible_run_path(run_path)
    if error or not path:
        return "unknown", "unknown"
    session = PurePosixPath(path).name.rsplit("--", 1)[-1]
    if not re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", session):
        return "unknown", "unknown"
    script = (
        _REMOTE_RUN_ROOT_RESOLVER
        + _REMOTE_NOFOLLOW_OPEN_HELPER
        + r"""
import subprocess,sys
run = pathlib.Path(sys.argv[1])
session = sys.argv[2]
if run.parent != configured_run_root():
    raise ValueError("unexpected run root")
root_fd = os.open(run.parent, _DIR_FLAGS)
run_fd = open_beneath_directory(root_fd, (run.name,))
try:
    fd = open_beneath_directory(run_fd, ("config", "ssh"))
except FileNotFoundError:
    files = "absent"
else:
    present = 0
    for name in (session, session + ".pub"):
        try:
            mode = os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(mode):
            raise ValueError("unexpected key file type")
        present += 1
    files = ("absent", "partial", "present")[present]
    os.close(fd)
os.close(run_fd)
os.close(root_fd)
# grep returns a status only. Never transfer a key or an authorized_keys line.
auth = pathlib.Path("/root/.ssh/authorized_keys")
try:
    base_fd = os.open(auth.parent.parent, _DIR_FLAGS)
    auth_fd = open_beneath_file(base_fd, (auth.parent.name, auth.name))
except OSError:
    status = 2
else:
    marker = "[[:space:]]crucible-run-" + session + "@[^[:space:]]+[[:space:]]*$"
    status = subprocess.run(["grep", "-qE", marker], stdin=auth_fd, stderr=subprocess.DEVNULL).returncode
    os.close(auth_fd)
print(files, {0:"present", 1:"absent"}.get(status,"unknown"))
"""
    )
    command = shlex.join(["python3", "-c", script, path, session])
    try:
        result = await ssh.run(controller, command, timeout=15, mutating=False)
    except Exception:
        return "unknown", "unknown"
    values = (result.stdout or "").split()
    if (
        result.exit_code == 0
        and len(values) == 2
        and values[0] in ("present", "partial", "absent")
        and values[1] in ("present", "absent", "unknown")
    ):
        return values[0], values[1]
    return "unknown", "unknown"


def crucible_run_root_command() -> str:
    """Read only the canonical run root from the running Crucible service args."""
    script = (
        _REMOTE_RUN_ROOT_RESOLVER
        + r"""
import json,shlex
print(json.dumps({"run_root":str(configured_run_root())}))
"""
    )
    return "python3 -c " + shlex.quote(script)


def crucible_runfile_read_command(
    run_path: str,
    *,
    run_root: str,
    offset: int = 0,
    max_bytes: int = CRUCIBLE_RUNFILE_READ_PAGE_BYTES,
) -> str:
    """Build a bounded remote page reader that verifies configured service root."""
    canonical_path, error = validate_crucible_run_path(run_path, run_root=run_root)
    if error or canonical_path is None:
        raise ValueError(error or "invalid Crucible run path")
    if type(offset) is not int or offset < 0:
        raise ValueError("run-file offset must be a nonnegative integer")
    if type(max_bytes) is not int or not 100 <= max_bytes <= 50_000:
        raise ValueError("run-file page size must be between 100 and 50000 bytes")
    script = (
        _REMOTE_RUN_ROOT_RESOLVER
        + _REMOTE_NOFOLLOW_OPEN_HELPER
        + r"""
import hashlib,json,os,pathlib,sys
# The selected historical artifact remains config/run-file.json.
root=configured_run_root()
expected_root=pathlib.Path(sys.argv[1]).resolve(strict=True)
if root!=expected_root:
  print(json.dumps({"error":"configured_run_root_changed"})); raise SystemExit(0)
requested_run=pathlib.Path(sys.argv[2])
try: relative_run=requested_run.relative_to(root)
except ValueError:
  print(json.dumps({"error":"run_outside_configured_root"})); raise SystemExit(0)
if not relative_run.parts or any(part in (".","..") for part in relative_run.parts):
  print(json.dumps({"error":"run_path_invalid"})); raise SystemExit(0)
offset=int(sys.argv[3]); limit=int(sys.argv[4])
try:
  root_fd=os.open(str(root),_DIR_FLAGS)
  try:
    run_fd=open_beneath_directory(root_fd,relative_run.parts)
    try: config_fd=open_beneath_file(run_fd,("config","run-file.json"))
    finally: os.close(run_fd)
  finally: os.close(root_fd)
except OSError:
  print(json.dumps({"error":"runfile_path_invalid"})); raise SystemExit(0)
try:
  before=os.fstat(config_fd); size=before.st_size
  if size>8388608:
    print(json.dumps({"error":"runfile_exceeds_limit","file_size":size,"limit_bytes":8388608})); raise SystemExit(0)
  digest=hashlib.sha256()
  with os.fdopen(os.dup(config_fd),"rb") as source:
    for block in iter(lambda: source.read(1024*1024), b""): digest.update(block)
  with os.fdopen(os.dup(config_fd),"rb") as source:
    source.seek(offset); raw=source.read(limit)
  after=os.fstat(config_fd)
finally:
  os.close(config_fd)
if (before.st_dev,before.st_ino,before.st_size,before.st_mtime_ns,before.st_ctime_ns)!=(after.st_dev,after.st_ino,after.st_size,after.st_mtime_ns,after.st_ctime_ns):
  print(json.dumps({"error":"runfile_changed_while_reading"})); raise SystemExit(0)
while raw:
  try: text=raw.decode("utf-8"); break
  except UnicodeDecodeError as error:
    if error.reason!="unexpected end of data" or error.start==0: raise SystemExit(24)
    raw=raw[:error.start]
else: text=""
next_offset=offset+len(raw)
print(json.dumps({"runfile":text,"file_size":size,"sha256":digest.hexdigest(),"offset":offset,"next_offset":next_offset if next_offset<size else None}))
"""
    )
    return (
        "python3 -c "
        + shlex.quote(script)
        + " "
        + shlex.quote(run_root)
        + " "
        + shlex.quote(canonical_path)
        + f" {offset} {max_bytes}"
    )


def crucible_result_summary_read_command(
    run_path: str,
    *,
    run_root: str,
    max_bytes: int = MAX_CRUCIBLE_RESULT_SUMMARY_BYTES,
) -> str:
    """Build a bounded reader for one run's local result-summary JSON."""
    canonical_path, error = validate_crucible_run_path(run_path, run_root=run_root)
    if error or canonical_path is None:
        raise ValueError(error or "invalid Crucible run path")
    if (
        type(max_bytes) is not int
        or not 1 <= max_bytes <= MAX_CRUCIBLE_RESULT_SUMMARY_BYTES
    ):
        raise ValueError(
            "result-summary limit must be between 1 and "
            f"{MAX_CRUCIBLE_RESULT_SUMMARY_BYTES} bytes"
        )
    script = (
        _REMOTE_RUN_ROOT_RESOLVER
        + _REMOTE_NOFOLLOW_OPEN_HELPER
        + r"""
import json,os,pathlib,sys
root=configured_run_root()
expected_root=pathlib.Path(sys.argv[1]).resolve(strict=True)
if root!=expected_root:
  print(json.dumps({"error":"configured_run_root_changed"})); raise SystemExit(0)
try:
  requested_run=pathlib.Path(sys.argv[2])
  relative_run=requested_run.relative_to(root)
  if not relative_run.parts or any(part in (".","..") for part in relative_run.parts):
    raise ValueError("invalid run path")
  root_fd=os.open(str(root),_DIR_FLAGS)
  try:
    run_fd=open_beneath_directory(root_fd,relative_run.parts)
    try: summary_fd=open_beneath_file(run_fd,("run","result-summary.json"))
    finally: os.close(run_fd)
  finally: os.close(root_fd)
except FileNotFoundError:
  print(json.dumps({"error":"summary_missing"})); raise SystemExit(0)
except Exception:
  print(json.dumps({"error":"summary_path_invalid"})); raise SystemExit(0)
limit=int(sys.argv[3])
try:
  before=os.fstat(summary_fd)
  if before.st_size>limit:
    print(json.dumps({"error":"summary_exceeds_limit","size_bytes":before.st_size,"limit_bytes":limit})); raise SystemExit(0)
  with os.fdopen(os.dup(summary_fd),"rb") as source: raw=source.read(limit+1)
  after=os.fstat(summary_fd)
except OSError:
  print(json.dumps({"error":"summary_unreadable"})); raise SystemExit(0)
finally:
  os.close(summary_fd)
if len(raw)>limit or (before.st_dev,before.st_ino,before.st_size,before.st_mtime_ns,before.st_ctime_ns)!=(after.st_dev,after.st_ino,after.st_size,after.st_mtime_ns,after.st_ctime_ns):
  print(json.dumps({"error":"summary_changed_or_oversized"})); raise SystemExit(0)
try:
  payload=json.loads(raw.decode("utf-8"))
  if not isinstance(payload,dict): raise ValueError("summary root is not an object")
except Exception:
  print(json.dumps({"error":"summary_invalid_json"})); raise SystemExit(0)
print(json.dumps({"summary":payload,"size_bytes":len(raw)},separators=(",",":")))
"""
    )
    return (
        "python3 -c "
        + shlex.quote(script)
        + " "
        + shlex.quote(run_root)
        + " "
        + shlex.quote(canonical_path)
        + f" {max_bytes}"
    )


async def get_configured_crucible_run_root(
    ssh: Any, controller: str, *, timeout: int = 15
) -> tuple[str | None, str | None]:
    """Read Crucible's canonical configured run root over trusted SSH."""
    kwargs: dict[str, Any] = {"timeout": timeout, "mutating": False}
    try:
        parameters = inspect.signature(ssh.run).parameters.values()
        if not any(
            parameter.name == "mutating"
            or parameter.kind is inspect.Parameter.VAR_KEYWORD
            for parameter in parameters
        ):
            kwargs.pop("mutating")
    except (TypeError, ValueError):
        kwargs.pop("mutating")
    result = await ssh.run(controller, crucible_run_root_command(), **kwargs)
    if getattr(result, "exit_code", 1) != 0:
        return None, (
            "The running Crucible service did not expose a verifiable configured "
            "run root; historical SSH run data is unavailable."
        )
    try:
        payload = decode_crucible_result(getattr(result, "stdout", ""))
    except (TypeError, ValueError, json.JSONDecodeError):
        return None, "The controller returned invalid configured run-root data."
    root = payload.get("run_root")
    if not isinstance(root, str) or not root.startswith("/") or len(root) > 2048:
        return None, "The controller returned an invalid configured run root."
    if any(part in {".", ".."} for part in root.split("/")[1:]) or root == "/":
        return None, "The controller returned an unsafe configured run root."
    return PurePosixPath(root).as_posix(), None


async def read_crucible_runfile(
    ssh: Any,
    controller: str,
    run_path: str,
    *,
    timeout: int = 20,
) -> tuple[dict[str, Any] | None, str | None]:
    """Read a listed run's bounded config through the existing SSH executor."""
    run_root, root_error = await get_configured_crucible_run_root(
        ssh, controller, timeout=min(timeout, 15)
    )
    if root_error or run_root is None:
        return None, root_error
    canonical_path, path_error = validate_crucible_run_path(run_path, run_root=run_root)
    if path_error or canonical_path is None:
        return None, path_error or "The listed run is outside the configured run root."
    chunks: list[str] = []
    offset = 0
    expected_size: int | None = None
    expected_digest: str | None = None
    page_count = 0
    page_count_limit = (
        MAX_CRUCIBLE_RUNFILE_BYTES // CRUCIBLE_RUNFILE_READ_PAGE_BYTES
    ) + 1
    while True:
        try:
            command = crucible_runfile_read_command(
                canonical_path,
                run_root=run_root,
                offset=offset,
                max_bytes=CRUCIBLE_RUNFILE_READ_PAGE_BYTES,
            )
        except ValueError as exc:
            return None, str(exc)
        kwargs: dict[str, Any] = {"timeout": timeout, "mutating": False}
        try:
            parameters = inspect.signature(ssh.run).parameters.values()
            if not any(
                parameter.name == "mutating"
                or parameter.kind is inspect.Parameter.VAR_KEYWORD
                for parameter in parameters
            ):
                kwargs.pop("mutating")
        except (TypeError, ValueError):
            kwargs.pop("mutating")
        result = await ssh.run(controller, command, **kwargs)
        if getattr(result, "exit_code", 1) != 0:
            return (
                None,
                "The controller could not read the bounded historical run file.",
            )
        try:
            payload = decode_crucible_result(getattr(result, "stdout", ""))
        except (TypeError, ValueError, json.JSONDecodeError):
            return None, "The controller returned an invalid bounded run-file response."
        if payload.get("error") == "runfile_exceeds_limit":
            return None, (
                "The historical run file exceeds the 8 MiB processing limit; "
                "use the controller's bounded artifact interface or a smaller run file."
            )
        text = payload.get("runfile")
        size = payload.get("file_size")
        digest = payload.get("sha256")
        next_offset = payload.get("next_offset")
        if (
            not isinstance(text, str)
            or type(size) is not int
            or size < 0
            or size > MAX_CRUCIBLE_RUNFILE_BYTES
            or not isinstance(digest, str)
            or len(digest) != 64
            or payload.get("offset") != offset
            or (
                next_offset is not None
                and (type(next_offset) is not int or next_offset <= offset)
            )
        ):
            if isinstance(size, int) and size > MAX_CRUCIBLE_RUNFILE_BYTES:
                return None, (
                    "The historical run file exceeds the 8 MiB processing limit; "
                    "use the controller's bounded artifact interface or a smaller run file."
                )
            return (
                None,
                "The controller returned an invalid or oversized run file page.",
            )
        if expected_size is None:
            expected_size, expected_digest = size, digest
        elif size != expected_size or digest != expected_digest:
            return None, "The historical run file changed while it was being read."
        if (
            len(text.encode("utf-8"))
            != (next_offset if next_offset is not None else size) - offset
        ):
            return (
                None,
                "The controller returned an inconsistent historical run-file page.",
            )
        chunks.append(text)
        page_count += 1
        if page_count > page_count_limit:
            return None, "The historical run file exceeded the bounded page limit."
        if next_offset is None:
            whole_text = "".join(chunks)
            if len(whole_text.encode("utf-8")) != size:
                return (
                    None,
                    "The controller returned an incomplete historical run file.",
                )
            return {
                "text": whole_text,
                "size_bytes": size,
                "sha256": digest,
            }, None
        offset = next_offset


async def read_crucible_result_summary_over_ssh(
    ssh: Any,
    controller: str,
    run_path: str,
    *,
    ticket_id: str = "",
    timeout: int = 20,
) -> tuple[dict[str, Any] | None, str | None]:
    """Read one bounded, configured-root result summary through ticket SSH."""
    run_root, root_error = await get_configured_crucible_run_root(
        ssh, controller, timeout=min(timeout, 15)
    )
    if root_error or run_root is None:
        return None, root_error
    canonical_path, path_error = validate_crucible_run_path(run_path, run_root=run_root)
    if path_error or canonical_path is None:
        return None, path_error or "The listed run is outside the configured run root."
    try:
        command = crucible_result_summary_read_command(
            canonical_path,
            run_root=run_root,
        )
    except ValueError as exc:
        return None, str(exc)

    kwargs: dict[str, Any] = {"timeout": timeout, "mutating": False}
    try:
        parameters = inspect.signature(ssh.run).parameters.values()
        if not any(
            parameter.name == "mutating"
            or parameter.kind is inspect.Parameter.VAR_KEYWORD
            for parameter in parameters
        ):
            kwargs.pop("mutating")
    except (TypeError, ValueError):
        kwargs.pop("mutating")
    result = await ssh.run(controller, command, **kwargs)
    if getattr(result, "exit_code", 1) != 0:
        return None, "The controller could not read the historical result summary."
    try:
        payload = decode_crucible_result(getattr(result, "stdout", ""))
    except (TypeError, ValueError, json.JSONDecodeError):
        return None, "The controller returned an invalid result-summary response."
    remote_error = payload.get("error")
    if remote_error == "summary_missing":
        return None, "The historical run has no run/result-summary.json file."
    if remote_error in {"summary_exceeds_limit", "summary_changed_or_oversized"}:
        return None, (
            "The historical result summary exceeds the 1 MiB processing limit "
            "or changed while it was being read."
        )
    if remote_error:
        return (
            None,
            "The controller could not safely read the historical result summary.",
        )
    summary = payload.get("summary")
    if not isinstance(summary, dict):
        return None, "The controller returned an invalid historical result summary."
    safe_text, redaction_error = redact_runfile_text(
        ticket_id, json.dumps(summary, ensure_ascii=False, separators=(",", ":"))
    )
    if redaction_error or safe_text is None:
        return None, redaction_error or "Historical summary redaction failed."
    try:
        safe_summary = decode_crucible_result(safe_text)
    except (TypeError, ValueError, json.JSONDecodeError):
        return None, "The historical result summary could not be safely decoded."
    return safe_summary, None


def page_runfile_text(
    text: str, *, offset: int, max_bytes: int
) -> tuple[str | None, int | None, str | None]:
    """Return a UTF-8 safe byte page from the exact run-file text."""
    if type(offset) is not int or offset < 0:
        return None, None, "offset must be a nonnegative integer."
    if type(max_bytes) is not int or not 100 <= max_bytes <= 50_000:
        return None, None, "max_bytes must be between 100 and 50000."
    raw = text.encode("utf-8")
    if offset > len(raw):
        return None, None, "offset is beyond the end of the run file."
    end = min(offset + max_bytes, len(raw))
    while end > offset:
        try:
            chunk = raw[offset:end].decode("utf-8")
            return chunk, (end if end < len(raw) else None), None
        except UnicodeDecodeError as exc:
            if exc.start == 0:
                return None, None, "offset is not aligned to a UTF-8 boundary."
            end = offset + exc.start
    return "", None, None


def redact_runfile_text(ticket_id: str, text: str) -> tuple[str | None, str | None]:
    """Redact credential values with the established ticket policy, preserving fields."""
    try:
        from providers.redaction import get_shared_redactor

        parsed = json.loads(text)
        redactor = get_shared_redactor()
        redacted_document = redactor.redact(ticket_id or "unscoped", parsed)
        if (
            isinstance(redacted_document, dict)
            and "redaction_error" in redacted_document
        ):
            return None, "Run-file credential redaction failed."
        redacted = json.dumps(
            redacted_document,
            ensure_ascii=False,
            separators=(",", ":"),
        )
    except json.JSONDecodeError:
        return None, "The run file is not valid JSON and cannot be safely redacted."
    except Exception:
        return None, "Run-file credential redaction is unavailable."
    if not isinstance(redacted, str) or "[REDACTED:redaction_unavailable]" in redacted:
        return None, "Run-file credential redaction failed."
    return redacted, None
