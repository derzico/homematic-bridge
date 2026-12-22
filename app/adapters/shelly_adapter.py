# SPDX-License-Identifier: Apache-2.0
# app/adapters/shelly_adapter.py – Shelly-Adapter: Scan, Cache, Steuerung, Device-Konvertierung

import ipaddress
import json
import logging
import os
import socket
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Dict, List, Optional

import requests
from requests.auth import HTTPBasicAuth, HTTPDigestAuth

import app.state as state
from app.adapters.base import BaseAdapter, Device, DeviceCapability, DeviceChannel
from config.loader import validate_shelly_subnet

log = logging.getLogger("bridge-ws")

_SHELLY_CACHE = "data/shelly_devices.json"
_WORKERS = 64
_cache_lock = threading.Lock()

# Globale Credentials (aus config.yaml geladen) – durch _credentials_lock geschützt
_credentials: Optional[tuple] = None  # (username, password) oder None
_credentials_lock = threading.Lock()


def set_credentials(username: Optional[str], password: Optional[str]) -> None:
    global _credentials
    with _credentials_lock:
        if username and password:
            _credentials = (username, password)
        else:
            _credentials = None


def get_credentials() -> Optional[tuple]:
    """Liest die aktuellen Credentials thread-safe."""
    with _credentials_lock:
        return _credentials


# ── Scan-Status (thread-safe) ─────────────────────────────────────────────────

_scan_lock = threading.Lock()
_scan_running = False
_scan_started: Optional[float] = None
_scan_error: Optional[str] = None


class ScanInProgressError(RuntimeError):
    """Cache-Löschung ist während einer Geräteerkennung nicht möglich."""


def scan_status() -> Dict[str, Any]:
    with _scan_lock:
        return {
            "running": _scan_running,
            "started": _scan_started,
            "error": _scan_error,
        }


# ── HTTP-Helpers ──────────────────────────────────────────────────────────────

def _http_auth(path: str):
    creds = get_credentials()
    if not creds:
        return None
    # RPC devices use a fixed admin account and SHA-256 Digest challenges.
    return HTTPDigestAuth("admin", creds[1]) if path.startswith("/rpc/") else HTTPBasicAuth(*creds)


def _get(ip: str, path: str, timeout: float) -> Optional[Dict]:
    """Read-only request with generation-appropriate authentication."""
    url = f"http://{ip}{path}"
    try:
        r = requests.get(url, auth=_http_auth(path), timeout=timeout)
        if r.status_code == 200:
            payload = r.json()
            return payload if isinstance(payload, dict) else None
        if r.status_code == 401 and get_credentials() and not path.startswith("/rpc/"):
            # Retain compatibility with Gen1 devices rejecting a Basic header
            # on public endpoints. Never bypass/retry a failed RPC challenge.
            response = requests.get(url, timeout=timeout)
            if response.status_code == 200:
                payload = response.json()
                return payload if isinstance(payload, dict) else None
    except Exception:
        log.debug("Shelly GET %s fehlgeschlagen", url, exc_info=True)
    return None


def _post(ip: str, path: str, timeout: float, **kwargs) -> Optional[requests.Response]:
    """POST mit optionaler Auth."""
    url = f"http://{ip}{path}"
    try:
        r = requests.post(url, auth=_http_auth(path), timeout=timeout, **kwargs)
        return r
    except Exception:
        log.exception("Shelly POST %s fehlgeschlagen", url)
        return None


def get_relay_states(ip: str, gen: int, timeout: float = 2.0) -> Optional[Dict[str, bool]]:
    """Nur Relaiszustände lesen ({kanal: an}); None = nicht erreichbar.

    Eine Anfrage je Gerät, ohne OTA-/Update-Abfrage (für häufiges Polling).
    """
    if gen == 2:
        data = _get(ip, "/rpc/Shelly.GetStatus", timeout)
        if data is None:
            return None
        return {key[7:]: bool(sw.get("output"))
                for key, sw in data.items()
                if key.startswith("switch:") and key[7:].isdecimal() and isinstance(sw, dict)
                and isinstance(sw.get("output"), bool)}
    data = _get(ip, "/status", timeout)
    if data is None:
        return None
    relays = data.get("relays")
    if not isinstance(relays, list):
        return {}
    return {str(i): bool(rel.get("ison")) for i, rel in enumerate(relays)
            if isinstance(rel, dict) and isinstance(rel.get("ison"), bool)}


# ── Geräteerkennung ───────────────────────────────────────────────────────────

def _detect(ip: str, timeout: float) -> Optional[Dict[str, Any]]:
    """Erkennt ob eine IP ein Shelly ist. Gibt {'gen': 1|2, 'info': {...}} zurück."""
    # Gen2/Gen3 zuerst
    info = _get(ip, "/rpc/Shelly.GetDeviceInfo", timeout)
    if isinstance(info, dict) and "app" in info:
        return {"gen": 2, "info": info}
    # Gen1
    info = _get(ip, "/shelly", timeout)
    if isinstance(info, dict) and ("type" in info or "model" in info):
        return {"gen": 1, "info": info}
    return None


def _get_status_gen1(ip: str, timeout: float) -> Dict:
    data = _get(ip, "/status", timeout) or {}
    relays  = data.get("relays", [])
    meters  = data.get("meters", [])   # SHSW-1, SHPLG-S  – total in Wm
    emeters = data.get("emeters", [])  # SHEM, SHEM-3     – total in Wh

    channels: Dict[str, Any] = {}
    for i, rel in enumerate(relays):
        m = meters[i] if i < len(meters) else {}
        channels[str(i)] = {
            "on": rel.get("ison", False),
            "power_w": m.get("power"),
            # meters.total is in Watt-minutes → convert to kWh
            "total_kwh": round(m["total"] / 60 / 1000, 3) if m.get("total") is not None else None,
        }

    em_data: Dict[str, Any] = {}
    for i, em in enumerate(emeters):
        em_data[str(i)] = {
            "power_w":   em.get("power"),
            "voltage":   em.get("voltage"),
            "current":   em.get("current"),
            "pf":        em.get("pf"),
            # emeters.total is in Wh → convert to kWh
            "total_kwh": round(em["total"] / 1000, 2) if em.get("total") is not None else None,
            "returned_kwh": round(em["total_returned"] / 1000, 2) if em.get("total_returned") else None,
            "is_valid":  em.get("is_valid", True),
        }

    # /ota ist zuverlässiger als das update-Feld in /status
    ota = _get(ip, "/ota", timeout) or {}
    return {
        "channels": channels,
        "emeters":  em_data,
        "rssi":     data.get("wifi_sta", {}).get("rssi"),
        "update_available": bool(ota.get("has_update")),
        "new_fw":   ota.get("new_version") or "",
    }


def _get_status_gen2(ip: str, num_channels: int, timeout: float) -> Dict:
    """Discover actual switch component IDs on every refresh (including gaps)."""
    data = _get(ip, "/rpc/Shelly.GetStatus", timeout) or {}
    channels: Dict[str, Any] = {}
    for key, sw in data.items():
        if key.startswith("switch:") and key[7:].isdecimal() and isinstance(sw, dict):
            i = int(key[7:])
            aenergy = sw.get("aenergy") or {}
            channels[str(i)] = {
                "on":        sw.get("output", False),
                "power_w":   sw.get("apower"),
                "voltage":   sw.get("voltage"),
                "current":   sw.get("current"),
                "total_kwh": round(aenergy.get("total", 0) / 1000, 3) if aenergy.get("total") is not None else None,
            }
    wifi = data.get("wifi") or {}
    sys_status = data.get("sys") or {}
    avail = sys_status.get("available_updates") or {}
    new_fw = (avail.get("stable") or {}).get("version", "")
    return {
        "channels": channels,
        "emeters":  {},
        "rssi":     wifi.get("rssi"),
        "update_available": bool(new_fw),
        "new_fw":   new_fw,
    }


def _build_device(ip: str, gen: int, info: Dict, timeout: float) -> Dict[str, Any]:
    if gen == 2:
        num_ch = info.get("num_outputs") or 1
        status = _get_status_gen2(ip, num_ch, timeout)
        # Bei Gen2: Label aus GetConfig holen
        cfg = _get(ip, "/rpc/Sys.GetConfig", timeout) or {}
        name = cfg.get("device", {}).get("name") or info.get("app") or info.get("id", "Shelly")
        return {
            "ip": ip, "gen": gen,
            "id": info.get("id", ""),
            "name": name,
            "model": info.get("app", info.get("model", "")),
            "mac": info.get("mac", ""),
            "fw": info.get("ver", ""),
            "rssi": status["rssi"],
            "channels": status["channels"],
            "emeters":  status["emeters"],
            "update_available": status.get("update_available", False),
            "new_fw":   status.get("new_fw", ""),
            "last_seen": int(time.time()),
        }
    else:
        settings = _get(ip, "/settings", timeout) or {}
        name = settings.get("name") or info.get("type", "Shelly")
        status = _get_status_gen1(ip, timeout)
        mac = info.get("mac", "")
        model = info.get("type", info.get("model", ""))
        return {
            "ip": ip, "gen": gen,
            "id": f"{model}-{mac[-6:].lower()}" if mac else "",
            "name": name,
            "model": model,
            "mac": mac,
            "fw": info.get("fw", ""),
            "rssi": status["rssi"],
            "channels": status["channels"],
            "emeters":  status["emeters"],
            "update_available": status.get("update_available", False),
            "new_fw":   status.get("new_fw", ""),
            "last_seen": int(time.time()),
        }


def _probe_ip(ip: str, timeout: float) -> Optional[Dict[str, Any]]:
    detected = _detect(ip, timeout)
    if not detected:
        return None
    try:
        return _build_device(ip, detected["gen"], detected["info"], timeout)
    except Exception as e:
        log.warning(f"Shelly probe fehlgeschlagen für {ip}: {e}")
        return None


# ── Scan ──────────────────────────────────────────────────────────────────────

def _run_scan(
    subnet: str, timeout_sec: float, include_mdns: bool, replace_cache: bool = False,
) -> None:
    global _scan_running, _scan_error
    try:
        found: List[Dict] = []
        seen_ips: set = set()

        subnet_error = validate_shelly_subnet(subnet)
        if subnet_error:
            with _scan_lock:
                _scan_error = f"Ungültiges Subnet '{subnet}': {subnet_error}"
            return

        # mDNS-Scan (optional)
        if include_mdns:
            mdns_results = _mdns_scan(timeout_sec=3.0)
            for dev in mdns_results:
                found.append(dev)
                seen_ips.add(dev["ip"])

        # Netzwerk-Sweep
        network = ipaddress.ip_network(subnet, strict=False)

        hosts = [str(h) for h in network.hosts() if str(h) not in seen_ips]
        log.info(f"Shelly-Sweep: {len(hosts)} IPs in {subnet} …")

        with ThreadPoolExecutor(max_workers=_WORKERS) as ex:
            futures = {ex.submit(_probe_ip, ip, timeout_sec): ip for ip in hosts}
            for fut in as_completed(futures):
                dev = fut.result()
                if dev:
                    found.append(dev)
                    log.info(f"Shelly: {dev['name']} ({dev['ip']}, Gen{dev['gen']})")

        # Geräte aus altem Cache die nicht mehr gefunden wurden → offline markieren
        # Vollständiges Neueinlesen ersetzt erst nach erfolgreichem Scan den Cache.
        old_cache = {} if replace_cache else {d["ip"]: d for d in load_cached()}
        new_ips = {d["ip"] for d in found}
        found_identities = set().union(*(_identities(d) for d in found))
        for ip, old_dev in old_cache.items():
            if ip in new_ips:
                continue
            if _identities(old_dev) & found_identities:
                log.info("Shelly hat eine neue Adresse, alter Eintrag entfernt: %s (%s)",
                         old_dev.get("name", ip), ip)
            else:
                old_dev["online"] = False
                found.append(old_dev)
                log.warning(f"Shelly nicht mehr erreichbar: {old_dev.get('name', ip)} ({ip})")

        # Online-Flag bei gefundenen Geräten setzen
        for dev in found:
            if dev["ip"] in new_ips:
                dev["online"] = True

        found.sort(key=lambda d: d["ip"])
        save_cache(found)
        online = sum(1 for d in found if d.get("online", True))
        log.info(f"Shelly-Scan fertig: {online}/{len(found)} Geräte online")

    except Exception as e:
        with _scan_lock:
            _scan_error = str(e)
        log.exception("Shelly-Scan Fehler")
    finally:
        with _scan_lock:
            _scan_running = False


def start_scan(
    subnet: str, timeout_sec: float = 1.5, include_mdns: bool = True,
    *, replace_cache: bool = False,
) -> bool:
    """Startet Scan; replace_cache verwirft nicht mehr gefundene Geräte."""
    global _scan_running, _scan_started, _scan_error
    with _scan_lock:
        if _scan_running:
            return False
        _scan_running = True
        _scan_started = time.time()
        _scan_error = None
    t = threading.Thread(
        target=_run_scan, args=(subnet, timeout_sec, include_mdns, replace_cache), daemon=True
    )
    t.start()
    return True


# ── mDNS ─────────────────────────────────────────────────────────────────────

def _mdns_scan(timeout_sec: float = 3.0) -> List[Dict[str, Any]]:
    try:
        from zeroconf import ServiceBrowser, Zeroconf  # type: ignore
    except ImportError:
        log.debug("zeroconf nicht installiert – mDNS-Scan übersprungen")
        return []

    found_ips: List[str] = []

    class _Handler:
        def add_service(self, zc, type_, name):
            info = zc.get_service_info(type_, name)
            if info and info.addresses:
                ip = socket.inet_ntoa(info.addresses[0])
                found_ips.append(ip)

        def remove_service(self, *_): pass
        def update_service(self, *_): pass

    zc = Zeroconf()
    # Shelly registriert sich unter beiden Service-Typen
    ServiceBrowser(zc, "_http._tcp.local.", _Handler())
    ServiceBrowser(zc, "_shelly._tcp.local.", _Handler())
    time.sleep(timeout_sec)
    zc.close()

    results = []
    for ip in set(found_ips):
        dev = _probe_ip(ip, timeout=2.0)
        if dev:
            results.append(dev)
    return results


# ── Cache ─────────────────────────────────────────────────────────────────────

def _load_cached_unlocked() -> List[Dict[str, Any]]:
    """Lädt den Cache; Aufrufer muss _cache_lock halten."""
    try:
        with open(_SHELLY_CACHE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return []


def load_cached() -> List[Dict[str, Any]]:
    with _cache_lock:
        return _load_cached_unlocked()


def _save_cache_unlocked(devices: List[Dict[str, Any]]) -> None:
    """Schreibt den Cache atomar; Aufrufer muss _cache_lock halten."""
    cache_dir = os.path.dirname(_SHELLY_CACHE) or "."
    os.makedirs(cache_dir, exist_ok=True)
    data = json.dumps(devices, indent=2)
    fd, tmp = tempfile.mkstemp(prefix=".shelly_", suffix=".json", dir=cache_dir)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(data)
        os.replace(tmp, _SHELLY_CACHE)
    except Exception:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def _identities(device: Dict[str, Any]) -> set:
    """Stabile, IP-unabhängige Kennungen eines Geräts (Shelly-ID und MAC)."""
    return {(key, str(device[key]).upper()) for key in ("id", "mac") if device.get(key)}


def unique_devices(devices: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Je Shelly-ID ein Eintrag; bei IP-Wechsel gewinnt online, dann zuletzt gesehen."""
    best: Dict[Any, Dict[str, Any]] = {}

    def rank(device: Dict[str, Any]) -> tuple:
        return device.get("online", True) is not False, device.get("last_seen") or 0

    for index, device in enumerate(devices):
        key = device.get("id") or index
        if key not in best or rank(device) > rank(best[key]):
            best[key] = device
    return list(best.values())


def save_cache(devices: List[Dict[str, Any]]) -> None:
    with _cache_lock:
        _save_cache_unlocked(devices)


def delete_cached_device(ip: str) -> bool:
    """Entfernt einen Cache-Eintrag, ohne das Gerät selbst zu verändern."""
    with _scan_lock:
        if _scan_running:
            raise ScanInProgressError("Gerätelöschung während eines Scans nicht möglich")
        with _cache_lock:
            cached = _load_cached_unlocked()
            remaining = [device for device in cached if device.get("ip") != ip]
            if len(remaining) == len(cached):
                return False
            _save_cache_unlocked(remaining)
    log.info("Shelly aus Geräteübersicht entfernt: %s", ip)
    return True


def refresh_device(ip: str, gen: int) -> Optional[Dict]:
    """Aktualisiert Status eines einzelnen Geräts und speichert in Cache."""
    cached = {d["ip"]: d for d in load_cached()}
    if ip not in cached:
        return None
    num_ch = len(cached[ip].get("channels", {"0": None}))
    if gen == 2:
        status = _get_status_gen2(ip, num_ch, timeout=3.0)
    else:
        status = _get_status_gen1(ip, timeout=3.0)

    # Nach der Netzwerkanfrage den aktuellen Cache lesen: zwischenzeitliche
    # Löschungen oder ein vollständiger Scan dürfen nicht rückgängig werden.
    with _cache_lock:
        cached = {d["ip"]: d for d in _load_cached_unlocked()}
        if ip not in cached:
            return None
        # Gerät nicht erreichbar wenn keine Channel/Emeter-Daten zurückkamen
        reachable = bool(status.get("channels") or status.get("emeters") or status.get("rssi") is not None)
        cached[ip].update({
            "online":          reachable,
            "channels":        status["channels"],
            "emeters":         status["emeters"],
            "rssi":            status["rssi"],
            "update_available": status.get("update_available", False),
            "new_fw":          status.get("new_fw", ""),
            "last_seen":       int(time.time()) if reachable else cached[ip].get("last_seen"),
        })
        _save_cache_unlocked(list(cached.values()))
        return cached[ip]
    return None


def refresh_all_devices() -> int:
    """Aktualisiert Status aller gecachten Geräte parallel. Gibt Anzahl zurück."""
    devices = load_cached()
    if not devices:
        return 0
    def _refresh_one(dev):
        try:
            return refresh_device(dev["ip"], dev["gen"]) is not None
        except Exception:
            log.debug("Shelly-Refresh fehlgeschlagen: %s", dev.get("ip"), exc_info=True)
            return False

    with ThreadPoolExecutor(max_workers=min(32, len(devices))) as ex:
        updated_count = sum(ex.map(_refresh_one, devices))

    # refresh_device schreibt nur noch vorhandene Einträge. Ein erneutes
    # Speichern der ursprünglichen Liste würde gelöschte Geräte wieder anlegen.
    log.info("Shelly: Status von %d Geräten aktualisiert", updated_count)
    return updated_count


# ── Steuerung ─────────────────────────────────────────────────────────────────

def check_updates_all() -> None:
    """Fordert alle Geräte auf, nach Firmware-Updates zu suchen (fire & forget)."""
    devices = load_cached()
    if not devices:
        log.info("Shelly: Keine Geräte im Cache für Update-Check")
        return

    def _check_one(dev):
        ip, gen = dev["ip"], dev.get("gen", 1)
        if gen == 2:
            _get(ip, "/rpc/Shelly.CheckForUpdate", timeout=5.0)
        else:
            _get(ip, "/ota/check", timeout=5.0)

    with ThreadPoolExecutor(max_workers=min(32, len(devices))) as ex:
        list(ex.map(_check_one, devices))
    log.info("Shelly: Update-Check auf %d Geräten ausgelöst", len(devices))


def trigger_update(ip: str, gen: int) -> bool:
    """Startet Firmware-Update. Gibt True zurück wenn Befehl akzeptiert wurde."""
    if gen == 2:
        r = _post(ip, "/rpc/Shelly.Update", timeout=10, json={"stage": "stable"})
    else:
        r = _post(ip, "/ota?update=1", timeout=10)
    return r is not None and r.status_code == 200


def set_relay(ip: str, gen: int, channel: int = 0, on: bool = True) -> bool:
    """Schaltet Relay. Gibt True bei Erfolg zurück."""
    if gen == 2:
        r = _post(ip, "/rpc/Switch.Set", timeout=5, json={"id": channel, "on": on})
    else:
        r = _post(ip, f"/relay/{channel}", timeout=5, data={"turn": "on" if on else "off"})
    return r is not None and r.status_code == 200


# ── Adapter-Klasse ────────────────────────────────────────────────────────────

class ShellyAdapter(BaseAdapter):
    """Adapter für Shelly-Geräte (Gen1 + Gen2) via HTTP/mDNS."""

    def __init__(self, config: Dict[str, Any]) -> None:
        self._config = config
        self._config_lock = threading.Lock()
        self._scan_thread: Optional[threading.Thread] = None

    @property
    def name(self) -> str:
        return "shelly"

    @property
    def display_name(self) -> str:
        return "Shelly"

    def _get_config(self) -> Dict[str, Any]:
        with self._config_lock:
            return dict(self._config)

    def update_config(self, config: Dict[str, Any]) -> None:
        """Aktualisiert die Adapter-Konfiguration zur Laufzeit."""
        with self._config_lock:
            self._config = dict(config)
        set_credentials(config.get("username"), config.get("password"))

    def start(self) -> None:
        cfg = self._get_config()
        if not cfg.get("enabled"):
            return

        subnet = cfg.get("subnet", "")
        timeout = float(cfg.get("timeout_sec", 1.5))
        if not subnet:
            return

        set_credentials(cfg.get("username"), cfg.get("password"))

        if cfg.get("scan_on_startup", False):
            log.info("Shelly: Startup-Scan gestartet (%s)", subnet)
            start_scan(subnet, timeout_sec=timeout)

        interval_h = float(cfg.get("scan_interval_hours", 0))
        if interval_h > 0 and (self._scan_thread is None or not self._scan_thread.is_alive()):
            self._scan_thread = threading.Thread(
                target=self._periodic_scan,
                daemon=True,
            )
            self._scan_thread.start()

    def _periodic_scan(self) -> None:
        while not state.stop_event.is_set():
            cfg = self._get_config()
            if not cfg.get("enabled"):
                log.info("Shelly: Zyklischer Scan deaktiviert")
                return
            interval_h = float(cfg.get("scan_interval_hours", 0))
            if interval_h <= 0:
                log.info("Shelly: Zyklischer Scan ohne Intervall beendet")
                return
            # state.stop_event.wait gibt True zurück wenn gesetzt → Loop verlassen
            if state.stop_event.wait(timeout=interval_h * 3600):
                log.info("Shelly: Zyklischer Scan beendet (stop_event)")
                return
            cfg = self._get_config()
            subnet = cfg.get("subnet", "")
            timeout = float(cfg.get("timeout_sec", 1.5))
            if not cfg.get("enabled") or not subnet:
                continue
            set_credentials(cfg.get("username"), cfg.get("password"))
            log.info("Shelly: Zyklischer Scan gestartet (%s)", subnet)
            start_scan(subnet, timeout_sec=timeout)

    def stop(self) -> None:
        # stop_event wird global gesetzt – periodischer Scan-Thread beendet sich.
        state.stop_event.set()
        if (self._scan_thread is not None
                and self._scan_thread.is_alive()
                and self._scan_thread is not threading.current_thread()):
            self._scan_thread.join(timeout=5)

    def is_enabled(self) -> bool:
        return bool(self._get_config().get("enabled", False))

    def is_connected(self) -> bool:
        return self.is_enabled()

    def get_devices(self) -> List[Device]:
        raw_devices = load_cached()
        return [self._to_device(d) for d in raw_devices]

    def get_device(self, device_id: str) -> Optional[Device]:
        for d in load_cached():
            if d.get("id") == device_id or d.get("ip") == device_id:
                return self._to_device(d)
        return None

    def control(self, device_id: str, action: str, params: Optional[Dict[str, Any]] = None) -> bool:
        params = params or {}
        cached = {d["ip"]: d for d in load_cached()}

        # device_id kann IP oder Shelly-ID sein
        device = cached.get(device_id)
        if not device:
            for d in cached.values():
                if d.get("id") == device_id:
                    device = d
                    break
        if not device:
            return False

        ip = device["ip"]
        gen = device.get("gen", 1)

        # Credentials setzen
        with state.config_lock:
            cfg = dict(state.config.get("shelly") or {})
        set_credentials(cfg.get("username"), cfg.get("password"))

        if action == "switch":
            channel = params.get("channel", 0)
            on = params.get("on", True)
            ok = set_relay(ip, gen, channel, on)
            if ok:
                refresh_device(ip, gen)
            return ok

        if action == "update":
            return trigger_update(ip, gen)

        log.warning("Shelly: Unbekannte Action '%s' für %s", action, device_id)
        return False

    @staticmethod
    def _to_device(raw: Dict[str, Any]) -> Device:
        """Konvertiert ein Shelly-Cache-Dict in ein einheitliches Device."""
        channels: List[DeviceChannel] = []
        capabilities: List[DeviceCapability] = []

        # Schalt-Kanäle
        raw_channels = raw.get("channels") or {}
        if raw_channels:
            capabilities.append(DeviceCapability.SWITCH)
            for idx_str, ch in sorted(raw_channels.items(), key=lambda x: x[0]):
                channels.append(DeviceChannel(
                    index=int(idx_str),
                    on=ch.get("on"),
                    power_w=ch.get("power_w"),
                    total_kwh=ch.get("total_kwh"),
                ))

        # Energie-Monitor (SHEM / SHEM-3)
        raw_emeters = raw.get("emeters") or {}
        if raw_emeters:
            capabilities.append(DeviceCapability.ENERGY_METER)
            for idx_str, em in sorted(raw_emeters.items(), key=lambda x: x[0]):
                channels.append(DeviceChannel(
                    index=100 + int(idx_str),  # Offset um Kollision mit Relays zu vermeiden
                    power_w=em.get("power_w"),
                    total_kwh=em.get("total_kwh"),
                    voltage=em.get("voltage"),
                    current=em.get("current"),
                    extra={k: v for k, v in em.items()
                           if k not in ("power_w", "total_kwh", "voltage", "current")},
                ))

        return Device(
            id=raw.get("id") or raw.get("ip", ""),
            name=raw.get("name") or raw.get("id") or "Shelly",
            adapter="shelly",
            model=raw.get("model", ""),
            ip=raw.get("ip"),
            mac=raw.get("mac"),
            firmware=raw.get("fw", ""),
            online=raw.get("online", True),
            rssi=raw.get("rssi"),
            capabilities=capabilities,
            channels=channels,
            raw=raw,
        )
