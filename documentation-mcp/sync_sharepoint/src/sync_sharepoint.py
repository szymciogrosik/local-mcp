import argparse
import concurrent.futures
import dataclasses
from datetime import datetime, timezone
import json
import os
import shutil
import sys
from urllib.parse import quote

from auth_sharepoint import build_session, load_cookies, parse_sharepoint_source

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.path.normpath(os.path.join(SCRIPT_DIR, "..", "..", "config", "mcp-config.json"))
MAX_WORKERS = 16


def get_long_path(path: str) -> str:
  """Prepends the Windows long path prefix to bypass the 260 character MAX_PATH limit."""
  abs_path = os.path.abspath(path)
  if abs_path.startswith("\\\\?\\"):
    return abs_path
  if abs_path.startswith("\\\\"):
    return "\\\\?\\UNC\\" + abs_path[2:]
  return "\\\\?\\" + abs_path


DEST_PATH = r"C:\_documents_copy\default"
CONFIG_FILE_SYNC_CONFIG_NAME = "/default-config-name"
DEFAULT_SUPPORTED_EXTENSIONS = [
    ".docx", ".xlsx", ".pptx", ".pdf", ".csv", ".tsv",
    ".json", ".html", ".xml", ".txt", ".md", ".rtf",
]


@dataclasses.dataclass
class SyncTask:
  server_relative_url: str
  dest_path: str
  size: int
  remote_mtime: float


def _encode_sp_path(server_relative_path: str) -> str:
  """Encode a SharePoint server-relative path for GetFolderByServerRelativePath / GetFileByServerRelativePath."""
  escaped = server_relative_path.replace("'", "''")
  return quote(escaped, safe="/")


def _parse_sp_timestamp(ts: str) -> float:
  if not ts:
    return 0.0
  try:
    dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    if dt.tzinfo is None:
      dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()
  except Exception:
    return 0.0


def _resolve_site_url(session, host: str, server_relative_path: str) -> str | None:
  """Find the SharePoint site URL that owns server_relative_path."""
  segments = [s for s in server_relative_path.split("/") if s]
  encoded_target = _encode_sp_path(server_relative_path)

  # Try from deepest parent down to root web
  for i in range(len(segments), -1, -1):
    prefix = "/" + "/".join(segments[:i]) if i > 0 else ""
    site_url = f"https://{host}{prefix}"
    probe = f"{site_url}/_api/web/GetFolderByServerRelativePath(decodedurl='{encoded_target}')?$select=ServerRelativeUrl"
    try:
      resp = session.get(probe, timeout=15, allow_redirects=False)
      if resp.status_code == 200:
        return site_url
    except Exception:
      continue
  return None


def _list_folders(session, site_url: str, folder_path: str) -> list[dict]:
  encoded = _encode_sp_path(folder_path)
  url = f"{site_url}/_api/web/GetFolderByServerRelativePath(decodedurl='{encoded}')/Folders?$select=Name,ServerRelativeUrl"
  resp = session.get(url, timeout=30)
  resp.raise_for_status()
  return resp.json().get("value", [])


def _list_files(session, site_url: str, folder_path: str) -> list[dict]:
  encoded = _encode_sp_path(folder_path)
  url = f"{site_url}/_api/web/GetFolderByServerRelativePath(decodedurl='{encoded}')/Files?$select=Name,ServerRelativeUrl,Length,TimeLastModified"
  resp = session.get(url, timeout=30)
  resp.raise_for_status()
  return resp.json().get("value", [])


def process_file(session, site_url: str, task: SyncTask) -> tuple[str, bool, str]:
  """
  Evaluates and downloads a single file from SharePoint REST API.
  Runs concurrently. Returns (destination_path, was_copied, error_message).
  """
  try:
    if os.path.exists(task.dest_path):
      try:
        d_stat = os.stat(task.dest_path)
        if d_stat.st_size == task.size and abs(task.remote_mtime - d_stat.st_mtime) < 2.0:
          return task.dest_path, False, ""
      except OSError:
        pass

    os.makedirs(os.path.dirname(task.dest_path), exist_ok=True)
    encoded = _encode_sp_path(task.server_relative_url)
    download_url = f"{site_url}/_api/web/GetFileByServerRelativePath(decodedurl='{encoded}')/$value"

    with session.get(download_url, stream=True, timeout=120) as resp:
      resp.raise_for_status()
      with open(task.dest_path, "wb") as f:
        for chunk in resp.iter_content(chunk_size=1024 * 64):
          if chunk:
            f.write(chunk)

    if task.remote_mtime > 0:
      try:
        os.utime(task.dest_path, (task.remote_mtime, task.remote_mtime))
      except OSError:
        pass

    return task.dest_path, True, ""
  except Exception as e:
    return task.dest_path, False, str(e)


def main():
  global DEST_PATH, CONFIG_FILE_SYNC_CONFIG_NAME, DEFAULT_SUPPORTED_EXTENSIONS
  parser = argparse.ArgumentParser(description="SharePoint to Local Sync Script (REST API)")
  parser.add_argument("--source", required=True, help="SharePoint source URL or WebDAV UNC path")
  parser.add_argument("--dest", default=DEST_PATH, help="Destination path to sync to")
  parser.add_argument("--sync-config", default=CONFIG_FILE_SYNC_CONFIG_NAME, help="Target source path configuration name in mcp-config.json")
  parser.add_argument("--extensions", nargs="*", default=DEFAULT_SUPPORTED_EXTENSIONS, help="List of supported extensions to sync (e.g. .docx .pdf)")
  args = parser.parse_args()

  DEST_PATH = get_long_path(args.dest)
  CONFIG_FILE_SYNC_CONFIG_NAME = args.sync_config
  DEFAULT_SUPPORTED_EXTENSIONS = args.extensions

  print("=" * 50)
  print(" SharePoint to Local Sync Script (REST API)")
  print("=" * 50)

  if not os.path.exists(CONFIG_FILE):
    print(f"ERROR: Config file not found: {CONFIG_FILE}")
    sys.exit(1)

  cookies = load_cookies()
  if not cookies:
    print("ERROR: No saved SharePoint session cookies found. Please run authentication first.")
    sys.exit(1)

  session = build_session(cookies)
  host, root_server_path = parse_sharepoint_source(args.source)
  print(f"Resolving SharePoint site for https://{host}{root_server_path}...")

  site_url = _resolve_site_url(session, host, root_server_path)
  if not site_url:
    print(f"ERROR: Could not access SharePoint folder https://{host}{root_server_path} via REST API. Session may have expired.")
    sys.exit(1)

  print(f"Connected to SharePoint site: {site_url}")

  with open(CONFIG_FILE, "r", encoding="utf-8") as f:
    config = json.load(f)

  target_source = next(
      (
          s for s in config.get("sources", [])
          if s.get("mountedPath") == CONFIG_FILE_SYNC_CONFIG_NAME
          or CONFIG_FILE_SYNC_CONFIG_NAME.replace("\\", "/").endswith(s.get("mountedPath"))
      ),
      None,
  )

  if not target_source:
    print(f"ERROR: Could not find configuration for source path '{CONFIG_FILE_SYNC_CONFIG_NAME}'")
    sys.exit(1)

  extensions_config = target_source.get("supportedExtensions", DEFAULT_SUPPORTED_EXTENSIONS)
  extensions = {ext.lower() for ext in extensions_config}
  directory_prefixes = [p.lower() for p in target_source.get("directoryPrefixes", [])]

  print(f"Extensions to sync: {', '.join(sorted(extensions))}")
  if directory_prefixes:
    print(f"Syncing ONLY folders starting with: {', '.join(directory_prefixes)}")

  os.makedirs(DEST_PATH, exist_ok=True)

  # 1. Sequential local cleanup of unauthorized top-level folders
  for d_folder in os.listdir(DEST_PATH):
    d_path = os.path.join(DEST_PATH, d_folder)
    if os.path.isdir(d_path) and directory_prefixes:
      if not any(d_folder.lower().startswith(p) for p in directory_prefixes):
        print(f"Removing unconfigured folder from destination: {d_folder}")
        shutil.rmtree(d_path, ignore_errors=True)

  # 2. Phase 1: Discovery (Concurrent across top-level folders)
  top_folders = _list_folders(session, site_url, root_server_path)
  discovery_folders = []
  for folder in top_folders:
    name = folder.get("Name", "")
    if not name or name.lower() == "forms":
      continue
    if directory_prefixes and not any(name.lower().startswith(p) for p in directory_prefixes):
      continue
    discovery_folders.append(folder)

  def discover_folder_recursive(folder_info: dict) -> list[SyncTask]:
    local_tasks = []
    stack = [(folder_info["ServerRelativeUrl"], os.path.join(DEST_PATH, folder_info["Name"]))]

    while stack:
      sp_folder_path, local_dir = stack.pop()
      os.makedirs(local_dir, exist_ok=True)

      for f_info in _list_files(session, site_url, sp_folder_path):
        fname = f_info.get("Name", "")
        if os.path.splitext(fname)[1].lower() in extensions:
          local_tasks.append(SyncTask(
              server_relative_url=f_info["ServerRelativeUrl"],
              dest_path=os.path.normpath(os.path.join(local_dir, fname)),
              size=int(f_info.get("Length", 0)),
              remote_mtime=_parse_sp_timestamp(f_info.get("TimeLastModified", "")),
          ))

      for sub in _list_folders(session, site_url, sp_folder_path):
        sub_name = sub.get("Name", "")
        if sub_name and sub_name.lower() != "forms":
          stack.append((sub["ServerRelativeUrl"], os.path.join(local_dir, sub_name)))

    return local_tasks

  tasks = []
  if discovery_folders:
    print(f"Discovering files concurrently across {len(discovery_folders)} top-level folders...")
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(len(discovery_folders), MAX_WORKERS)) as executor:
      for result_tasks in executor.map(discover_folder_recursive, discovery_folders):
        tasks.extend(result_tasks)

  # 3. Phase 2: Concurrent Download
  valid_dest_files = set()
  if tasks:
    print(f"Dispatching {len(tasks)} file checks/downloads concurrently...")
    with concurrent.futures.ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
      futures = {executor.submit(process_file, session, site_url, task): task for task in tasks}

      for future in concurrent.futures.as_completed(futures):
        dest_path, was_copied, err_msg = future.result()
        valid_dest_files.add(dest_path)

        if err_msg:
          print(f"  [ERROR] Failed to process {os.path.basename(dest_path)}: {err_msg}")
        elif was_copied:
          print(f"  Downloaded: {os.path.basename(dest_path)}")

  # 4. Phase 3: Purge orphaned files
  for root, _, files in os.walk(DEST_PATH):
    for file in files:
      d_file_path = os.path.normpath(os.path.join(root, file))
      ext = os.path.splitext(file)[1].lower()

      if ext in extensions and d_file_path not in valid_dest_files:
        print(f"  Removing orphaned file: {file}")
        try:
          os.remove(d_file_path)
        except OSError as e:
          print(f"  [ERROR] Failed to remove {file}: {e}")

  print("=" * 50)
  print(f" Sync completed successfully for {CONFIG_FILE_SYNC_CONFIG_NAME}!")
  print("=" * 50)


if __name__ == "__main__":
  main()
