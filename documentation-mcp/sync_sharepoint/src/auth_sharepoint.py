import json
import os
import threading
import time
from urllib.parse import urlparse

import requests

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
SYNC_DIR = os.path.normpath(os.path.join(SCRIPT_DIR, ".."))
COOKIES_FILE = os.path.join(SYNC_DIR, ".sharepoint_cookies.json")
PROFILE_DIR = os.path.join(SYNC_DIR, ".webview_profile")

LOGIN_MARKERS = ("/_login", "/_trust", "/adfs", "/login", "/signin", "sso")


def parse_sharepoint_source(source: str) -> tuple[str, str]:
  """
  Parse either a WebDAV UNC path (\\\\host@SSL\\DavWWWRoot\\path\\to\\folder)
  or an HTTPS SharePoint URL (https://host/path/to/folder)
  into (host, server_relative_path).
  """
  if "://" in source:
    parsed = urlparse(source)
    host = parsed.netloc
    path = parsed.path.rstrip("/") or "/"
    return host, path

  parts = [p for p in source.replace("\\", "/").split("/") if p]
  if not parts:
    raise ValueError(f"Invalid SharePoint source path: {source}")

  host = parts[0].split("@")[0]
  if len(parts) > 1 and parts[1].lower() == "davwwwroot":
    rel_parts = parts[2:]
  else:
    rel_parts = parts[1:]

  server_relative_path = "/" + "/".join(rel_parts) if rel_parts else "/"
  return host, server_relative_path


def load_cookies() -> list[dict]:
  if not os.path.exists(COOKIES_FILE):
    return []
  try:
    with open(COOKIES_FILE, "r", encoding="utf-8") as f:
      data = json.load(f)
      return data if isinstance(data, list) else []
  except Exception:
    return []


def save_cookies(cookies: list[dict]) -> None:
  with open(COOKIES_FILE, "w", encoding="utf-8") as f:
    json.dump(cookies, f, indent=2)


def build_session(cookies: list[dict] | None = None) -> requests.Session:
  session = requests.Session()
  session.headers.update({
      "Accept": "application/json;odata=nometadata",
      "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36 Edg/120.0.0.0",
  })
  if cookies is None:
    cookies = load_cookies()
  for c in cookies:
    name = c.get("name")
    value = c.get("value")
    if not name:
      continue
    session.cookies.set(
        name,
        value or "",
        domain=c.get("domain", ""),
        path=c.get("path", "/"),
    )
  return session


def _candidate_api_urls(host: str, probe_url: str | None = None) -> list[str]:
  urls = []
  if probe_url and "://" in probe_url:
    parsed = urlparse(probe_url)
    segments = [s for s in parsed.path.split("/") if s]
    # Try parent paths first (e.g. /cases/GTE3228/NCAI) down to root
    for i in range(len(segments), -1, -1):
      prefix = "/" + "/".join(segments[:i]) if i > 0 else ""
      urls.append(f"https://{host}{prefix}/_api/web?$select=Title")
  else:
    urls.append(f"https://{host}/_api/web?$select=Title")
  return urls


def verify_cookies(host: str, cookies: list[dict], probe_url: str | None = None) -> bool:
  if not cookies:
    return False
  session = build_session(cookies)
  for api_url in _candidate_api_urls(host, probe_url):
    try:
      resp = session.get(api_url, timeout=10, allow_redirects=False)
      if resp.status_code == 200:
        return True
    except Exception:
      continue
  return False


def _on_target(url: str, host: str) -> bool:
  if not url:
    return False
  parsed = urlparse(url)
  if parsed.netloc.lower() != host.lower():
    return False
  lowered = (parsed.path or "").lower()
  return not any(marker in lowered for marker in LOGIN_MARKERS)


def _collect_window_cookies(window) -> dict[str, str]:
  found = {}
  try:
    jars = window.get_cookies() or []
  except Exception:
    return found
  for jar in jars:
    try:
      for name, morsel in jar.items():
        value = getattr(morsel, "value", morsel)
        if isinstance(value, str) and value:
          found[name] = value
    except AttributeError:
      if isinstance(jar, dict):
        found.update({k: v for k, v in jar.items() if isinstance(v, str)})
  return found


def _run_window(site_url: str, window_title: str, timeout: int = 600) -> dict[str, str]:
  """Blocking: opens a pywebview WebView2 window and returns captured cookies once FedAuth is present."""
  import webview

  host = urlparse(site_url).netloc
  state = {"done": False, "cookies": {}}

  def check(window):
    if state["done"]:
      return
    try:
      current = window.get_current_url() or ""
    except Exception:
      return
    if not _on_target(current, host):
      return
    cookies = _collect_window_cookies(window)
    if any(name.lower() == "fedauth" for name in cookies):
      state.update(done=True, cookies=cookies)
      try:
        window.destroy()
      except Exception:
        pass

  window = webview.create_window(window_title, site_url, width=760, height=860)
  try:
    window.events.loaded += check
  except AttributeError:  # pywebview < 4
    window.loaded += check

  def watchdog():
    started = time.time()
    while not state["done"] and time.time() - started < timeout:
      time.sleep(1.0)
      try:
        check(window)
      except Exception:
        pass
    if not state["done"]:
      try:
        window.destroy()
      except Exception:
        pass

  threading.Thread(target=watchdog, daemon=True).start()
  os.makedirs(PROFILE_DIR, exist_ok=True)
  # Enable Windows OS primary account SSO (PRT) in WebView2 so Entra ID
  # Conditional Access recognizes this Intune-managed/compliant device.
  os.environ.setdefault(
      "WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS",
      "--enable-features=msSingleSignOnOSForPrimaryAccountIsShared",
  )
  webview.start(private_mode=False, storage_path=PROFILE_DIR)
  return state["cookies"]


def authenticate(
    host: str = "company.sharepoint.com",
    auth_url: str = None,
    test_path: str = None,
    window_title: str = "Sync files with Toolkit - SharePoint Login Required",
    timeout: int = 600,
):
  """
  Authenticates to SharePoint using a pywebview WebView2 window (matching
  feniks-toolkit-visitation/devcenter/gotologin.py) and saves session cookies
  to .sharepoint_cookies.json for SharePoint REST API calls.
  """
  url = auth_url if auth_url else f"https://{host}"

  # 1. Fast path: check if saved cookies are still valid
  existing_cookies = load_cookies()
  if existing_cookies and verify_cookies(host, existing_cookies, probe_url=url):
    print(f"Existing SharePoint session cookies are valid for {host}. Login not required.")
    return existing_cookies

  print(f"Opening SharePoint sign-in window for {url}...")
  captured = _run_window(url, window_title=window_title, timeout=timeout)
  if not captured:
    print("WARNING: Sign-in window closed without capturing a FedAuth cookie.")
    return []

  host_cookies = [
      {"name": name, "value": value, "domain": host, "path": "/"}
      for name, value in captured.items()
  ]
  save_cookies(host_cookies)
  print(f"Successfully authenticated to {host}! Saved {len(host_cookies)} cookies for SharePoint REST API.")
  return host_cookies


if __name__ == "__main__":
  authenticate()
