"""wanted.local on the home network (mDNS), plus an optional extra listener on port 80.

LAN only: mDNS never leaves the local network, and nothing here opens your
router or talks to the internet. Order of preference for announcing the name:
  1. avahi-publish (from the avahi-utils package), run as a child process
  2. the python "zeroconf" package, if it happens to be installed
  3. neither: Settings shows one-time setup steps
"""
from __future__ import annotations

import atexit
import shutil
import socket
import subprocess
import threading
import time
from typing import Optional

NAME = "wanted.local"
SYSCTL_CMD = ("echo 'net.ipv4.ip_unprivileged_port_start=80' | sudo tee /etc/sysctl.d/60-wanted-port80.conf"
              " && sudo sysctl --system")
SETCAP_CMD = "sudo setcap 'cap_net_bind_service=+ep' \"$(readlink -f \"$(which python3)\")\""
AVAHI_CMD = "sudo apt install avahi-utils"

_lock = threading.Lock()
_state = {"procs": [], "zc": None, "zc_info": [], "method": "", "error": "", "ip": "", "port80": None,
          "port80_error": "", "started_at": 0.0}


def lan_ip() -> str:
    try:
        from . import netinfo
        ad = netinfo.addresses(80)
        for row in ad.get("lan") or []:
            ip = row.get("ip") or ""
            if ip:
                return ip
    except Exception:
        pass
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("192.0.2.1", 9))   # picks the LAN interface; no packet is sent
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return ""


def _avahi_paths() -> Optional[tuple]:
    pub_addr = shutil.which("avahi-publish-address")
    pub_svc = shutil.which("avahi-publish-service")
    generic = shutil.which("avahi-publish")
    if pub_addr and pub_svc:
        return ([pub_addr, "-R"], [pub_svc])
    if generic:
        return ([generic, "-a", "-R"], [generic, "-s"])
    return None


def _zeroconf_ok() -> bool:
    try:
        import zeroconf  # noqa: F401
        return True
    except Exception:
        return False


def stop() -> None:
    with _lock:
        for p in _state["procs"]:
            try:
                p.terminate()
                p.wait(timeout=3)
            except Exception:
                try:
                    p.kill()
                except Exception:
                    pass
        _state["procs"] = []
        zc = _state["zc"]
        if zc is not None:
            try:
                for info in _state["zc_info"]:
                    zc.unregister_service(info)
                zc.close()
            except Exception:
                pass
        _state.update(zc=None, zc_info=[], method="", error="")


atexit.register(stop)


# One Settings save at a time: stop/start of the publishers and the port-80 listener
# happen as one step, so overlapping saves can't leave a second, untracked set running.
_LIFECYCLE = threading.RLock()


def _end_procs(procs) -> None:
    for p in procs:
        try:
            p.terminate()
            p.wait(timeout=3)
        except Exception:
            try:
                p.kill()
            except Exception:
                pass


def start(port: int) -> dict:
    """Announce wanted.local -> this PC's LAN IP, and the web page as an _http._tcp service."""
    with _LIFECYCLE:
        return _start(port)


def _start(port: int) -> dict:
    stop()
    ip = lan_ip()
    with _lock:
        _state["ip"] = ip
        _state["started_at"] = time.time()
        if not ip:
            _state["error"] = "Couldn’t find this computer’s home-network address."
            return status_locked()
        av = _avahi_paths()
        if av:
            addr_cmd, svc_cmd = av
            try:
                _state["procs"] = []   # each publisher is recorded as soon as it starts
                pa = subprocess.Popen(addr_cmd + [NAME, ip], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                      start_new_session=True)
                _state["procs"].append(pa)
                ps = subprocess.Popen(svc_cmd + ["Wanted", "_http._tcp", str(port), "path=/"],
                                      stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, start_new_session=True)
                _state["procs"].append(ps)
                time.sleep(0.6)
                dead = [p for p in (pa, ps) if p.poll() is not None]
                if dead:
                    err = ""
                    try:
                        err = (dead[0].stderr.read() or b"").decode("utf-8", "replace").strip().splitlines()[-1:]
                        err = err[0] if err else ""
                    except Exception:
                        pass
                    _state["error"] = ("avahi couldn’t publish the name"
                                       + (f": {err}" if err else "") + ". Is avahi-daemon running? (sudo systemctl enable --now avahi-daemon)")
                    for p in _state["procs"]:
                        try:
                            p.terminate()
                        except Exception:
                            pass
                    _state["procs"] = []
                else:
                    _state["method"] = "avahi"
                    return status_locked()
            except Exception as e:
                _end_procs(_state["procs"])   # don't leave a half-started pair behind
                _state["procs"] = []
                _state["error"] = f"avahi-publish failed to start ({type(e).__name__})."
        if _zeroconf_ok():
            zc = None
            try:
                from zeroconf import ServiceInfo, Zeroconf
                zc = Zeroconf()
                info = ServiceInfo("_http._tcp.local.", "Wanted._http._tcp.local.", port=int(port),
                                   addresses=[socket.inet_aton(ip)], server=NAME + ".", properties={"path": "/"})
                zc.register_service(info, allow_name_change=True)
                _state.update(zc=zc, zc_info=[info], method="zeroconf", error="")
                return status_locked()
            except Exception as e:
                if zc is not None:
                    try:
                        zc.close()
                    except Exception:
                        pass
                _state["error"] = f"zeroconf couldn’t publish the name ({type(e).__name__})."
        if not _state["error"]:
            _state["error"] = "needs_setup"
        return status_locked()


def set_port80(ok: Optional[bool], error: str = "") -> None:
    with _lock:
        _state["port80"] = ok
        _state["port80_error"] = error


def status_locked() -> dict:
    return {
        "method": _state["method"], "running": bool(_state["method"]), "ip": _state["ip"],
        "error": "" if _state["error"] == "needs_setup" else _state["error"],
        "needs_setup": _state["error"] == "needs_setup",
        "port80": _state["port80"], "port80_error": _state["port80_error"],
        "avahi_available": bool(_avahi_paths()), "zeroconf_available": _zeroconf_ok(),
    }


def status(cfg) -> dict:
    with _lock:
        st = status_locked()
    running = getattr(cfg, "running", {}) or {}
    port = int(running.get("port") or cfg.port)
    lan = (running.get("host") or cfg.host) in ("0.0.0.0", "")
    st.update({
        "enabled": bool(getattr(cfg, "local_name", False)),
        "lan_sharing": lan,
        "url": ("http://" + NAME) if st["port80"] else f"http://{NAME}:{port}",
        "ip_url": f"http://{st['ip'] or lan_ip()}:{port}" if (st["ip"] or lan_ip()) else "",
        "port": port,
        "commands": {"avahi": AVAHI_CMD, "port80": SYSCTL_CMD, "setcap": SETCAP_CMD},
    })
    return st


# ---------------------------------------------------------------------------
# port 80: a second listener with the same handler, only when the OS allows it
# ---------------------------------------------------------------------------
_extra = {"server": None}


def start_port80(handler_cls, host: str, attach) -> None:
    """Try to also listen on port 80. attach(httpd) copies secret/cfg/tv onto it."""
    from http.server import ThreadingHTTPServer
    if _extra["server"] is not None:
        set_port80(True)
        return
    try:
        httpd = ThreadingHTTPServer((host, 80), handler_cls)
    except PermissionError:
        set_port80(False, "permission")
        return
    except OSError as e:
        if getattr(e, "errno", None) in (98, 48, 10048):
            set_port80(False, "in_use")
        else:
            set_port80(False, type(e).__name__)
        return
    httpd.daemon_threads = True
    attach(httpd)
    _extra["server"] = httpd
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    set_port80(True)


def stop_port80() -> None:
    srv = _extra["server"]
    _extra["server"] = None
    if srv is not None:
        try:
            srv.shutdown()
            srv.server_close()
        except Exception:
            pass
    set_port80(None)


def apply(cfg, handler_cls=None, attach=None) -> dict:
    """Start or stop everything to match config (called at startup and after saving Settings)."""
    with _LIFECYCLE:
        return _apply(cfg, handler_cls, attach)


def _apply(cfg, handler_cls=None, attach=None) -> dict:
    running = getattr(cfg, "running", {}) or {}
    host = running.get("host") or cfg.host
    lan = host in ("0.0.0.0", "")
    if getattr(cfg, "local_name", False) and lan:
        start(int(running.get("port") or cfg.port))
        if handler_cls is not None and attach is not None:
            start_port80(handler_cls, host, attach)
    else:
        stop()
        stop_port80()
    return status(cfg)
