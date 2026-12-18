"""Read-only status from download clients.

Supported: qBittorrent (see qbit.py), Transmission, Deluge, SABnzbd, NZBGet, or none.
Only status-reading calls are ever made — nothing is added, removed, paused,
resumed, re-checked, or changed:

* Transmission: RPC ``torrent-get`` / ``session-get`` (with the X-Transmission-Session-Id handshake)
* Deluge: Web JSON-RPC ``auth.login``, ``web.connected``, ``core.get_torrents_status``, ``daemon.get_version``
* SABnzbd: ``api?mode=queue`` / ``mode=history`` / ``mode=version`` with the API key
* NZBGet: JSON-RPC ``listgroups`` / ``history`` / ``version``

Every item is normalised to the dict shape qBittorrent returns (name, hash,
progress 0–1, state, added_on, completion_on, last_activity), so qbit.build_hits
can turn it into the usual STALLED / DOWNLOADING xx% / Downloaded states.
"""
from __future__ import annotations

import base64
import hashlib
import http.cookiejar
import json
import time
import urllib.error
import urllib.parse

from .httputil import CLIENT_LABELS, build_opener, http_json
from .util import UA

STALL_SECONDS = 1800   # downloading with no data and no peers/servers this long counts as stalled


class ClientError(RuntimeError):
    pass


def label(cfg) -> str:
    return CLIENT_LABELS.get(getattr(cfg, "download_client", "qbittorrent"), "Download client")


def _sid(*parts) -> str:
    return hashlib.sha1("|".join(str(p) for p in parts).encode()).hexdigest()


def _item(name, key, progress, kind, added=0, completed=0, activity=0, files=None) -> dict:
    """kind: done | downloading | queued | paused | checking | stalled | error | meta."""
    state = {"done": "uploading", "downloading": "downloading", "queued": "queuedDL", "paused": "pausedDL",
             "checking": "checkingDL", "stalled": "stalledDL", "error": "error", "meta": "metaDL"}[kind]
    try:
        p = max(0.0, min(1.0, float(progress or 0)))
    except (TypeError, ValueError):
        p = 0.0
    if kind == "done":
        p = 1.0
    elif p >= 1.0:
        p = 0.999
    out = {"name": name or "", "hash": key, "progress": p, "state": state,
           "added_on": int(added or 0), "completion_on": int(completed or 0), "last_activity": int(activity or 0)}
    if files:
        out["_files"] = files
    return out


def _basic(user: str, pw: str) -> dict:
    if not user and not pw:
        return {}
    tok = base64.b64encode(f"{user}:{pw}".encode()).decode()
    return {"Authorization": "Basic " + tok}


# ---------------------------------------------------------------------------
# Transmission
# ---------------------------------------------------------------------------
TR_FIELDS = ["id", "name", "hashString", "percentDone", "status", "error", "addedDate", "doneDate",
             "activityDate", "rateDownload", "peersSendingToUs", "isStalled", "files"]


def _tr_rpc_url(cfg) -> str:
    u = cfg.transmission_url.rstrip("/")
    return u if u.endswith("/rpc") else u + "/transmission/rpc"


def _timeout(cfg) -> float:
    """Per-request timeout: 20 s normally, or the Settings test's own budget."""
    return getattr(cfg, "_check_timeout", None) or 20


class _Timed:
    """The same config, but with a shorter timeout for a Settings connection test."""
    def __init__(self, cfg, timeout):
        self._cfg = cfg
        self._check_timeout = timeout

    def __getattr__(self, name):
        return getattr(self._cfg, name)


def transmission_call(cfg, method: str, arguments: dict, timeout=None):
    if method not in ("torrent-get", "session-get"):
        raise ClientError("Only read-only Transmission calls are allowed.")
    url = _tr_rpc_url(cfg)
    opener = build_opener(cfg)
    headers = dict({"Content-Type": "application/json", "User-Agent": UA},
                   **_basic(cfg.transmission_username, cfg.transmission_password))
    body = json.dumps({"method": method, "arguments": arguments}).encode()
    for _ in range(2):
        try:
            _st, data = http_json(url, opener, headers, timeout=timeout or _timeout(cfg), retries=1, data=body,
                                  method="POST", cfg=cfg)
        except urllib.error.HTTPError as e:
            if e.code == 409 and e.headers.get("X-Transmission-Session-Id"):
                headers["X-Transmission-Session-Id"] = e.headers.get("X-Transmission-Session-Id")
                continue
            if e.code in (401, 403):
                raise ClientError("Transmission didn’t accept that username or password.")
            raise
        if not isinstance(data, dict) or data.get("result") != "success":
            raise ClientError("Transmission answered, but not with a normal RPC reply.")
        return data.get("arguments") or {}
    raise ClientError("Transmission kept asking for a new session id.")


def transmission_kind(t: dict, now: float) -> str:
    try:
        pct = float(t.get("percentDone") or 0)
    except (TypeError, ValueError):
        pct = 0.0
    if pct >= 1:
        return "done"
    if int(t.get("error") or 0) in (2, 3):          # 1 = tracker warning only
        return "error"
    st = int(t.get("status") or 0)
    if st == 4:
        idle = now - float(t.get("activityDate") or t.get("addedDate") or now)
        if t.get("isStalled") or (not t.get("rateDownload") and not t.get("peersSendingToUs") and idle > STALL_SECONDS):
            return "stalled"
        return "downloading"
    return {0: "paused", 1: "checking", 2: "checking", 3: "queued"}.get(st, "downloading")


def transmission_items(cfg, now=None) -> list:
    now = time.time() if now is None else now
    args = transmission_call(cfg, "torrent-get", {"fields": TR_FIELDS})
    out = []
    for t in args.get("torrents") or []:
        files = [f.get("name") for f in (t.get("files") or []) if isinstance(f, dict) and f.get("name")]
        out.append(_item(t.get("name"), (t.get("hashString") or _sid("tr", t.get("id"))).lower(),
                         t.get("percentDone"), transmission_kind(t, now), t.get("addedDate"),
                         t.get("doneDate"), t.get("activityDate"), files))
    return out


def transmission_check(cfg):
    args = transmission_call(cfg, "session-get", {"fields": ["version"]})
    return "Transmission " + str(args.get("version") or "").split(" ")[0]


# ---------------------------------------------------------------------------
# Deluge (Web UI JSON-RPC)
# ---------------------------------------------------------------------------
DELUGE_FIELDS = ["name", "hash", "progress", "state", "time_added", "completed_time", "num_seeds",
                 "download_payload_rate", "is_finished", "time_since_transfer"]
DELUGE_READ = ("auth.login", "web.connected", "core.get_torrents_status", "daemon.get_version", "web.update_ui")


class _Deluge:
    def __init__(self, cfg):
        self.cfg = cfg
        self.url = cfg.deluge_url.rstrip("/")
        self.url = self.url if self.url.endswith("/json") else self.url + "/json"
        self.jar = http.cookiejar.CookieJar()
        self.opener = build_opener(cfg, cookie_jar=self.jar)
        self.n = 0

    def call(self, method, params):
        if method not in DELUGE_READ:
            raise ClientError("Only read-only Deluge calls are allowed.")
        self.n += 1
        body = json.dumps({"method": method, "params": params, "id": self.n}).encode()
        _st, data = http_json(self.url, self.opener, {"Content-Type": "application/json", "User-Agent": UA},
                              timeout=_timeout(self.cfg), retries=1, data=body, method="POST", cfg=self.cfg)
        if not isinstance(data, dict):
            raise ClientError("Deluge answered, but not with a normal reply.")
        if data.get("error"):
            raise ClientError("Deluge: " + str((data["error"] or {}).get("message") or "error")[:120])
        return data.get("result")

    def login(self):
        if not self.call("auth.login", [self.cfg.deluge_password]):
            raise ClientError("Deluge didn’t accept that password.")
        if not self.call("web.connected", []):
            raise ClientError("Deluge’s Web UI isn’t connected to its daemon. Open the Deluge web page once and connect it.")


def deluge_kind(t: dict) -> str:
    try:
        pct = float(t.get("progress") or 0) / 100.0
    except (TypeError, ValueError):
        pct = 0.0
    if t.get("is_finished") or pct >= 1:
        return "done"
    st = str(t.get("state") or "")
    if st == "Error":
        return "error"
    if st == "Downloading":
        if not t.get("download_payload_rate") and not t.get("num_seeds") and float(t.get("time_since_transfer") or 0) > STALL_SECONDS:
            return "stalled"
        return "downloading"
    return {"Paused": "paused", "Queued": "queued", "Checking": "checking", "Allocating": "checking",
            "Moving": "checking"}.get(st, "downloading")


def deluge_items(cfg, now=None) -> list:
    d = _Deluge(cfg)
    d.login()
    res = d.call("core.get_torrents_status", [{}, DELUGE_FIELDS]) or {}
    out = []
    for h, t in (res.items() if isinstance(res, dict) else []):
        try:
            pct = float(t.get("progress") or 0) / 100.0
        except (TypeError, ValueError):
            pct = 0.0
        done_at = t.get("completed_time") or 0
        out.append(_item(t.get("name"), str(t.get("hash") or h).lower(), pct, deluge_kind(t),
                         t.get("time_added"), done_at if done_at and done_at > 0 else 0, 0))
    return out


def deluge_check(cfg):
    d = _Deluge(cfg)
    d.login()
    try:
        ver = d.call("daemon.get_version", [])
    except ClientError:
        ver = ""
    return "Deluge " + str(ver or "").strip()


# ---------------------------------------------------------------------------
# SABnzbd
# ---------------------------------------------------------------------------
def _sab(cfg, mode: str, extra: dict = None, key: bool = True):
    if mode not in ("queue", "history", "version"):
        raise ClientError("Only read-only SABnzbd calls are allowed.")
    base = cfg.sabnzbd_url.rstrip("/")
    base = base if base.endswith("/api") else base + "/api"
    q = dict({"mode": mode, "output": "json"}, **(extra or {}))
    if key:
        if not cfg.sabnzbd_api_key:
            raise ClientError("Enter the SABnzbd API key (Config → General → API Key).")
        q["apikey"] = cfg.sabnzbd_api_key
    url = base + "?" + urllib.parse.urlencode(q)
    _st, data = http_json(url, build_opener(cfg), dict({"Accept": "application/json", "User-Agent": UA},
                                                       **_basic(cfg.sabnzbd_username, cfg.sabnzbd_password)),
                          timeout=_timeout(cfg), retries=1, cfg=cfg)
    if isinstance(data, dict) and data.get("error"):
        raise ClientError("SABnzbd didn’t accept that API key." if "key" in str(data["error"]).lower()
                          else "SABnzbd: " + str(data["error"])[:120])
    if not isinstance(data, dict):
        raise ClientError("SABnzbd answered, but not with a normal reply.")
    return data


def sab_items(cfg, now=None) -> list:
    now = time.time() if now is None else now
    q = (_sab(cfg, "queue").get("queue") or {})
    paused_all = bool(q.get("paused"))
    out = []
    for s in q.get("slots") or []:
        st = str(s.get("status") or "")
        try:
            pct = float(s.get("percentage") or 0) / 100.0
        except (TypeError, ValueError):
            pct = 0.0
        if paused_all or st == "Paused":
            kind = "paused"
        elif st in ("Queued", "Propagating"):
            kind = "queued"
        elif st in ("Fetching", "Grabbing"):
            kind = "meta"
        elif st in ("Checking", "QuickCheck", "Verifying", "Repairing", "Extracting", "Moving", "Running"):
            kind = "checking"
        else:
            kind = "downloading"
        out.append(_item(s.get("filename") or s.get("name"), _sid("sab", s.get("nzo_id")), pct, kind, 0, 0, 0))
    h = (_sab(cfg, "history", {"limit": 300}).get("history") or {})
    for s in h.get("slots") or []:
        st = str(s.get("status") or "")
        done = int(s.get("completed") or 0)
        took = int(s.get("download_time") or 0) + int(s.get("postproc_time") or 0)
        if st == "Completed":
            kind, pct = "done", 1
        elif st == "Failed":
            kind, pct = "error", 0
        else:
            kind, pct = "checking", 0.99
        out.append(_item(s.get("name"), _sid("sab", s.get("nzo_id")), pct, kind,
                         (done - took) if done and took else 0, done if kind == "done" else 0, done))
    return out


def sab_check(cfg):
    ver = _sab(cfg, "version", key=False).get("version") or ""
    _sab(cfg, "queue", {"limit": 1})     # proves the API key works
    return "SABnzbd " + str(ver)


# ---------------------------------------------------------------------------
# NZBGet
# ---------------------------------------------------------------------------
def _nzbget(cfg, method: str, params: list):
    if method not in ("listgroups", "history", "version"):
        raise ClientError("Only read-only NZBGet calls are allowed.")
    base = cfg.nzbget_url.rstrip("/")
    base = base if base.endswith("/jsonrpc") else base + "/jsonrpc"
    body = json.dumps({"method": method, "params": params, "id": 1}).encode()
    try:
        _st, data = http_json(base, build_opener(cfg), dict({"Content-Type": "application/json", "User-Agent": UA},
                                                            **_basic(cfg.nzbget_username, cfg.nzbget_password)),
                              timeout=_timeout(cfg), retries=1, data=body, method="POST", cfg=cfg)
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            raise ClientError("NZBGet didn’t accept that username or password.")
        raise
    if not isinstance(data, dict) or "result" not in data:
        raise ClientError("NZBGet answered, but not with a normal reply.")
    return data["result"]


def _mb(g, key):
    try:
        return float(g.get(key) or 0)
    except (TypeError, ValueError):
        return 0.0


def nzbget_items(cfg, now=None) -> list:
    out = []
    for g in _nzbget(cfg, "listgroups", [0]) or []:
        size, left = _mb(g, "FileSizeMB"), _mb(g, "RemainingSizeMB")
        pct = (size - left) / size if size > 0 else 0
        st = str(g.get("Status") or "")
        if st == "PAUSED":
            kind = "paused"
        elif st == "QUEUED":
            kind = "queued"
        elif st == "FETCHING":
            kind = "meta"
        elif st == "DOWNLOADING":
            kind = "downloading"
        else:
            kind = "checking"          # post-processing: verifying, repairing, unpacking, moving
        out.append(_item(g.get("NZBName"), _sid("nzbget", g.get("NZBID")), pct, kind, 0, 0, 0))
    for h in _nzbget(cfg, "history", [False]) or []:
        if str(h.get("Kind") or "NZB") != "NZB":
            continue
        st = str(h.get("Status") or "")
        t = int(h.get("HistoryTime") or 0)
        took = int(h.get("DownloadTimeSec") or 0) + int(h.get("PostTotalTimeSec") or 0)
        if st.startswith("SUCCESS"):
            kind = "done"
        elif st.startswith("DELETED"):
            continue
        else:
            kind = "error"             # FAILURE/…, WARNING/… need attention
        out.append(_item(h.get("Name") or h.get("NZBName"), _sid("nzbget", h.get("NZBID")), 1 if kind == "done" else 0,
                         kind, (t - took) if t and took else 0, t if kind == "done" else 0, t))
    return out


def nzbget_check(cfg):
    return "NZBGet " + str(_nzbget(cfg, "version", []) or "")


# ---------------------------------------------------------------------------
# dispatch
# ---------------------------------------------------------------------------
_ITEMS = {"transmission": transmission_items, "deluge": deluge_items, "sabnzbd": sab_items, "nzbget": nzbget_items}
_CHECK = {"transmission": transmission_check, "deluge": deluge_check, "sabnzbd": sab_check, "nzbget": nzbget_check}


def list_items(cfg) -> list:
    """All items from the configured client in qBittorrent's shape; [] when off or unreachable."""
    return list_items_checked(cfg)[0]


def list_items_checked(cfg):
    """(items, ok): ok False when the client couldn't be read (not the same as an empty list)."""
    if not cfg.downloads_active():
        return [], True
    client = cfg.download_client
    if client == "qbittorrent":
        from . import qbit
        return qbit.list_torrents_checked(cfg)
    try:
        return _ITEMS[client](cfg), True
    except Exception:
        from .logutil import log_warning
        log_warning("Could not read %s status; the rest of the refresh still ran.", label(cfg))
        return [], False


def check(cfg, timeout: int = 8):
    """(ok, detail, error) — same as qbit.check_app."""
    client = getattr(cfg, "download_client", "qbittorrent")
    if client == "qbittorrent":
        from . import qbit
        return qbit.check_app(cfg, timeout=timeout)
    if client not in _CHECK:
        return False, "", "No download client selected."
    cfg = _Timed(cfg, timeout)
    try:
        return True, _CHECK[client](cfg), None
    except ClientError as e:
        return False, "", str(e)
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            return False, "", f"{label(cfg)} didn’t accept those details."
        return False, "", f"{label(cfg)} answered with an error ({e.code})."
    except Exception as e:
        return False, "", f"Couldn’t reach {label(cfg)} at that address ({type(e).__name__})."
