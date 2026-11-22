import base64
import json
import os
import shutil
import socket
import struct
import subprocess
import time
from urllib.parse import urlparse

import requests

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
SYNC_DIR = os.path.normpath(os.path.join(SCRIPT_DIR, ".."))
COOKIES_FILE = os.path.join(SYNC_DIR, ".sharepoint_cookies.json")
EDGE_PROFILE_DIR = os.path.join(SYNC_DIR, ".edge_profile")

LOGIN_INDICATORS = (
    "login.microsoftonline.com",
    "login.live.com",
    "login.windows.net",
    "msft.sts.microsoft.com",
    "adfs",
    "okta",
    "auth",
    "saml",
    "oauth",
    "signin",
)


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


def _find_edge_executable() -> str | None:
  edge_in_path = shutil.which("msedge")
  if edge_in_path:
    return edge_in_path

  candidates = [
      os.path.join(os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"), "Microsoft", "Edge", "Application", "msedge.exe"),
      os.path.join(os.environ.get("PROGRAMFILES", r"C:\Program Files"), "Microsoft", "Edge", "Application", "msedge.exe"),
      os.path.join(os.environ.get("LOCALAPPDATA", ""), "Microsoft", "Edge", "Application", "msedge.exe"),
  ]
  for path in candidates:
    if path and os.path.isfile(path):
      return path
  return None


def _get_free_port() -> int:
  with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
    s.bind(("127.0.0.1", 0))
    return s.getsockname()[1]


def _recv_exact(sock: socket.socket, n: int) -> bytes:
  buf = bytearray()
  while len(buf) < n:
    chunk = sock.recv(n - len(buf))
    if not chunk:
      raise ConnectionError("WebSocket connection closed unexpectedly")
    buf.extend(chunk)
  return bytes(buf)


def _cdp_get_all_cookies(ws_url: str) -> list[dict]:
  """Minimal RFC 6455 WebSocket client to call Network.getAllCookies on local CDP."""
  parsed = urlparse(ws_url)
  host = parsed.hostname or "127.0.0.1"
  port = parsed.port or 80
  path = parsed.path or "/"
  if parsed.query:
    path += "?" + parsed.query

  key = base64.b64encode(os.urandom(16)).decode("ascii")
  handshake = (
      f"GET {path} HTTP/1.1\r\n"
      f"Host: {host}:{port}\r\n"
      f"Upgrade: websocket\r\n"
      f"Connection: Upgrade\r\n"
      f"Sec-WebSocket-Key: {key}\r\n"
      f"Sec-WebSocket-Version: 13\r\n\r\n"
  ).encode("ascii")

  with socket.create_connection((host, port), timeout=5) as sock:
    sock.sendall(handshake)
    header_buf = b""
    while b"\r\n\r\n" not in header_buf:
      chunk = sock.recv(4096)
      if not chunk:
        raise ConnectionError("CDP handshake failed")
      header_buf += chunk

    if b"101 " not in header_buf.split(b"\r\n", 1)[0]:
      raise ConnectionError(f"CDP WebSocket upgrade rejected: {header_buf[:120]!r}")

    # Send masked text frame: {"id": 1, "method": "Network.getAllCookies"}
    payload = json.dumps({"id": 1, "method": "Network.getAllCookies"}).encode("utf-8")
    mask = os.urandom(4)
    masked_payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))

    frame = bytearray([0x81])  # FIN + text frame
    length = len(payload)
    if length < 126:
      frame.append(0x80 | length)
    elif length < 65536:
      frame.append(0x80 | 126)
      frame.extend(struct.pack("!H", length))
    else:
      frame.append(0x80 | 127)
      frame.extend(struct.pack("!Q", length))
    frame.extend(mask)
    frame.extend(masked_payload)
    sock.sendall(bytes(frame))

    # Read frames until we get response with id == 1
    message_buf = bytearray()
    while True:
      b1, b2 = _recv_exact(sock, 2)
      fin = bool(b1 & 0x80)
      opcode = b1 & 0x0F
      masked = bool(b2 & 0x80)
      plen = b2 & 0x7F
      if plen == 126:
        plen = struct.unpack("!H", _recv_exact(sock, 2))[0]
      elif plen == 127:
        plen = struct.unpack("!Q", _recv_exact(sock, 8))[0]
      rmask = _recv_exact(sock, 4) if masked else None
      data = _recv_exact(sock, plen)
      if rmask:
        data = bytes(b ^ rmask[i % 4] for i, b in enumerate(data))

      if opcode == 0x8:  # close
        break
      if opcode in (0x1, 0x0):  # text or continuation
        message_buf.extend(data)
        if fin:
          msg = json.loads(message_buf.decode("utf-8"))
          message_buf.clear()
          if msg.get("id") == 1:
            return msg.get("result", {}).get("cookies", [])
  return []


def _extract_host_cookies(all_cookies: list[dict], host: str) -> list[dict]:
  host_lower = host.lower()
  result = []
  for c in all_cookies:
    domain = (c.get("domain") or "").lstrip(".").lower()
    if domain and (host_lower == domain or host_lower.endswith("." + domain)):
      result.append({
          "name": c.get("name"),
          "value": c.get("value"),
          "domain": c.get("domain"),
          "path": c.get("path", "/"),
          "secure": c.get("secure", True),
          "httpOnly": c.get("httpOnly", False),
          "expires": c.get("expires", -1),
      })
  return result


def authenticate(
    host: str = "company.sharepoint.com",
    auth_url: str = None,
    test_path: str = None,
    window_title: str = "Sync files with Toolkit - SharePoint Login Required",
    timeout: int = 300,
):
  """
  Authenticates to SharePoint using a dedicated Microsoft Edge window
  (isolated --user-data-dir so it always opens as a new window and persists login/MFA)
  and saves session cookies to .sharepoint_cookies.json for SharePoint REST API calls.
  """
  url = auth_url if auth_url else f"https://{host}"

  # 1. Fast path: check if saved cookies are still valid
  existing_cookies = load_cookies()
  if existing_cookies and verify_cookies(host, existing_cookies, probe_url=url):
    print(f"Existing SharePoint session cookies are valid for {host}. Login not required.")
    return existing_cookies

  edge_exe = _find_edge_executable()
  if not edge_exe:
    raise RuntimeError("Microsoft Edge executable (msedge.exe) not found on this system.")

  os.makedirs(EDGE_PROFILE_DIR, exist_ok=True)
  port = _get_free_port()

  print(f"Opening dedicated Microsoft Edge login window for {url}...")
  print("Please complete login / MFA in the Edge window. It will close automatically once authenticated.")

  edge_cmd = [
      edge_exe,
      f"--user-data-dir={EDGE_PROFILE_DIR}",
      f"--remote-debugging-port={port}",
      "--no-first-run",
      "--no-default-browser-check",
      "--new-window",
      url,
  ]
  proc = subprocess.Popen(edge_cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

  start_time = time.time()
  cdp_list_url = f"http://127.0.0.1:{port}/json"

  try:
    while time.time() - start_time < timeout:
      if proc.poll() is not None:
        print("Edge login window was closed before authentication completed.")
        break

      time.sleep(1.5)
      try:
        targets = requests.get(cdp_list_url, timeout=2).json()
      except Exception:
        continue

      page_targets = [t for t in targets if t.get("type") == "page" and t.get("webSocketDebuggerUrl")]
      for target in page_targets:
        current_url = (target.get("url") or "").lower()
        if not current_url or any(ind in current_url for ind in LOGIN_INDICATORS):
          continue
        if host.lower() not in current_url:
          continue

        try:
          all_cookies = _cdp_get_all_cookies(target["webSocketDebuggerUrl"])
          host_cookies = _extract_host_cookies(all_cookies, host)
          if host_cookies and verify_cookies(host, host_cookies, probe_url=url):
            save_cookies(host_cookies)
            print(f"Successfully authenticated to {host}! Saved {len(host_cookies)} cookies for SharePoint REST API.")
            return host_cookies
        except Exception:
          continue

    print(f"WARNING: Timed out after {timeout}s waiting for SharePoint authentication in Microsoft Edge.")
    return []
  except KeyboardInterrupt:
    print("\nAuthentication cancelled by user.")
    return []
  finally:
    if proc.poll() is None:
      try:
        proc.terminate()
        proc.wait(timeout=5)
      except Exception:
        try:
          proc.kill()
        except Exception:
          pass


if __name__ == "__main__":
  authenticate()
