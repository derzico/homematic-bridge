# SPDX-License-Identifier: Apache-2.0
"""Regressionen aus dem Codex-Prüfbericht (1.23): Alarm, ACK-Reihenfolge, Backup,
Speicher-/UDP-Fehler, Shelly-Identität, Health, Snapshotstatus, Feldfilter.
Nur synthetische Daten, gemockte Verbindungen und Sockets; keine Gerätebefehle."""

import http.server
import importlib.util
import json
import os
import shutil
import ssl
import subprocess
import threading
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import yaml

import app.adapters.hmip_websocket as transport
import app.adapters.shelly_adapter as shelly_mod
import app.command_guard as command_guard
import app.loxone_udp as udp
import app.routes as routes
import app.runtime_services as services
import app.state as state
from app.adapters.base import BaseAdapter
from app.adapters.registry import AdapterRegistry
from app.adapters.shelly_adapter import ShellyAdapter
from app.shelly_state import ShellyStatePoller
from config.loader import validate_config

ROOT = Path(__file__).parents[1]
API_KEY = "review-test-key-not-real"
HEADERS = {"X-API-Key": API_KEY}
SWITCH = "/hmip/device/control/setSwitchState"

_spec = importlib.util.spec_from_file_location("bridge_backup_review", ROOT / "ops/backup.py")
backup = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(backup)


def hcu(groups=None, home=None, devices=None):
    return {"type": "HMIP_SYSTEM_RESPONSE", "body": {"code": 200, "body": {
        "devices": devices or {}, "groups": groups or {}, "home": home or {}}}}


@pytest.fixture
def api(flask_client, tmp_path, monkeypatch):
    path = tmp_path / "state.json"
    path.write_text(json.dumps(hcu()), encoding="utf-8")
    monkeypatch.setattr(state, "config_internal", {"system_state_path": str(path)})
    monkeypatch.setattr(state, "config", {"loxone": {}})
    monkeypatch.setattr(state, "REQUIRE_API_KEY", True)
    monkeypatch.setattr(state, "API_KEY", API_KEY)
    monkeypatch.setattr(state, "CONTROL_ALLOWED_NETS", [])
    monkeypatch.setattr(state, "conn", MagicMock())
    monkeypatch.setattr(state, "WS_READY", True)
    monkeypatch.setattr(state, "LOXONE_HOST", "")
    monkeypatch.setattr(shelly_mod, "load_cached", lambda: [])
    routes._duty_cache.update(mtime=None, value=None)
    sends = []

    def raw(_func, command, *args):
        sends.append((command, args))
        return f"rid-{len(sends)}", None
    monkeypatch.setattr(routes, "_send_hmip_command_raw", raw)
    return flask_client, sends, path


# ── 1 + 2: Alarm ──────────────────────────────────────────────────────────────

@pytest.mark.parametrize("body", [
    {"mode": "test"}, {"mode": "optical"}, {"mode": "acoustic"}, {"mode": "both"},
    {"on": True, "mode": "test"}, {"on": True, "mode": "off"}, {"on": False, "mode": "on"},
])
def test_unsupported_or_contradictory_alarm_modes_send_nothing(api, body):
    client, sends, _ = api
    assert client.post("/hmipAlarm", json={"group": "SIREN", **body}, headers=HEADERS).status_code == 400
    assert sends == []


@pytest.mark.parametrize("body,on", [
    ({"mode": "on"}, True), ({"mode": "OFF"}, False), ({"mode": "clear"}, False),
    ({"on": True}, True), ({"on": False}, False), ({"on": True, "mode": "on"}, True),
])
def test_supported_alarm_requests(api, body, on):
    client, sends, _ = api
    assert client.post("/hmipAlarm", json={"group": "SIREN", **body}, headers=HEADERS).status_code == 200
    assert sends == [("/hmip/group/switching/setState", ("SIREN", on))]


@pytest.mark.parametrize("order", [("A", "B"), ("B", "A")])
@pytest.mark.parametrize("as_list", [True, False])
def test_ambiguous_alarm_group_is_rejected_in_any_order(api, order, as_list):
    client, sends, path = api
    items = [{"id": gid, "type": "ALARM_SWITCHING", "label": gid} for gid in order]
    groups = items if as_list else {g["id"]: g for g in items}
    path.write_text(json.dumps(hcu(groups)), encoding="utf-8")
    response = client.post("/hmipAlarm", json={"on": True}, headers=HEADERS)
    assert response.status_code == 409 and sends == []
    assert {c["id"] for c in response.get_json()["candidates"]} == {"A", "B"}


def test_explicit_siren_assignment_beats_ambiguity(api):
    client, sends, path = api
    groups = {gid: {"id": gid, "type": "ALARM_SWITCHING"} for gid in ("A", "B")}
    home = {"functionalHomes": {"S": {"securitySwitchingGroups": {"SIREN": "B"}}}}
    path.write_text(json.dumps(hcu(groups, home)), encoding="utf-8")
    assert client.post("/hmipAlarm", json={"on": True}, headers=HEADERS).status_code == 200
    assert sends[0][1] == ("B", True)


# ── 3: Bestätigung vor Verbindungsabbruch ─────────────────────────────────────

def test_received_ack_survives_disconnect_and_unanswered_wakes():
    transport._register_pending("done", "/x", wait_for_ack=True)
    transport._register_pending("open", "/x", wait_for_ack=True)
    transport._resolve_pending("done", {"body": {"code": 200}})
    transport._fail_all_pending("offline")
    assert transport._wait_for_ack("done", timeout=0)["body"]["code"] == 200
    assert transport._wait_for_ack("open", timeout=0)["body"]["code"] == 503


def test_ack_arriving_exactly_at_timeout_is_not_lost():
    meta = transport._register_pending("late", "/x", wait_for_ack=True)

    class LateEvent:
        def wait(self, timeout):
            transport._resolve_pending("late", {"body": {"code": 200}})
            return False

        def set(self):
            pass
    meta["event"] = LateEvent()
    assert transport._wait_for_ack("late", timeout=0)["body"]["code"] == 200


# ── 4: überlappende Schaltfolge ───────────────────────────────────────────────

class Harness:
    """Startet Befehle in Threads; Bestätigungen werden einzeln freigegeben."""

    def __init__(self, monkeypatch):
        self.now = 0.0
        self.sent, self.acks, self.threads, self.results = [], [], [], []
        self.arrived = threading.Semaphore(0)
        monkeypatch.setattr(command_guard, "guard", command_guard.CommandGuard(
            clock=lambda: self.now, sleep=lambda _s: None))
        monkeypatch.setattr(state, "config", {})
        monkeypatch.setattr(state, "config_internal", {})
        monkeypatch.setattr(state, "LOXONE_HOST", "")
        monkeypatch.setattr(routes, "_send_hmip_command_raw", self.raw)

    def raw(self, _func, path, *args):
        ack = threading.Event()
        index = len(self.sent)
        self.sent.append((path, args))
        self.acks.append(ack)
        self.arrived.release()
        assert ack.wait(3)
        return f"rid-{index}", None

    def start(self, at_ms, path, *args):
        self.now = at_ms / 1000
        thread = threading.Thread(target=lambda: self.results.append(
            routes._send_hmip_command(None, path, *args)))
        self.threads.append(thread)
        thread.start()
        assert self.arrived.acquire(timeout=2), "Befehl wurde nicht gesendet"

    def ack(self, at_ms, index):
        self.now = at_ms / 1000
        self.acks[index].set()
        self.threads[index].join(3)


@pytest.mark.parametrize("ack_order", [(0, 1), (1, 0)])
def test_last_wish_is_sent_despite_overlapping_acks(monkeypatch, ack_order):
    h = Harness(monkeypatch)
    h.start(0, SWITCH, "SW", True, 1)
    h.start(160, SWITCH, "SW", False, 1)
    h.ack(180, ack_order[0])
    if ack_order == (1, 0):
        h.ack(200, 0)                       # alte EIN-Bestätigung kommt nach AUS
    h.start(320, SWITCH, "SW", True, 1)     # darf nicht als Duplikat verschwinden
    for index in range(3):
        h.ack(350, index)
    assert [args[1] for _, args in h.sent] == [True, False, True]


def test_group_command_between_device_commands_invalidates_duplicate(monkeypatch):
    h = Harness(monkeypatch)
    group = "/hmip/group/switching/setState"
    h.start(0, SWITCH, "SW", True, 1)
    h.ack(10, 0)
    h.start(160, group, "GROUP", False)     # Gruppe schaltet das Gerät wieder aus
    h.ack(170, 1)
    h.start(320, SWITCH, "SW", True, 1)
    h.ack(330, 2)
    assert len(h.sent) == 3


def test_overtaken_command_invalidates_cached_state(monkeypatch):
    """Dimmen wird zuerst zugelassen, aber erst nach dem Ausschalten gesendet."""
    monkeypatch.setattr(command_guard, "guard", command_guard.CommandGuard(clock=lambda: 0.0, sleep=lambda _s: None))
    monkeypatch.setattr(state, "config", {})
    monkeypatch.setattr(state, "config_internal", {})
    monkeypatch.setattr(state, "LOXONE_HOST", "")
    monkeypatch.setattr(state, "conn", MagicMock())
    dim = "/hmip/device/control/setDimLevel"
    sent, paused, release = [], threading.Event(), threading.Event()
    original = routes._send_hmip_command_raw

    def raw(func, path, *args):
        if path == dim:
            paused.set()
            assert release.wait(3)
        return original(func, path, *args)

    def sender(_conn, *args, request_id=None):
        sent.append(args)
        transport._resolve_pending(request_id, {"body": {"code": 200}})
    monkeypatch.setattr(routes, "_send_hmip_command_raw", raw)
    thread = threading.Thread(target=routes._send_hmip_command, args=(sender, dim, "L", 0.5, 1))
    thread.start()
    assert paused.wait(2)
    routes._send_hmip_command(sender, SWITCH, "L", False, 1)
    release.set()
    thread.join(3)
    rid, error = routes._send_hmip_command(sender, SWITCH, "L", False, 1)
    assert error is None and routes._command_outcome(rid) == "acknowledged"
    assert sent == [("L", False, 1), ("L", 0.5, 1), ("L", False, 1)]


def test_late_ack_of_overtaken_command_is_not_effective():
    guard = command_guard.CommandGuard(clock=lambda: 0.0, sleep=lambda _s: None)
    settings = command_guard.GuardSettings(min_interval_ms=0)
    dim, off = ("L", 0.5, 1), ("L", False, 1)
    guard.admit(settings, "L", "/hmip/device/control/setDimLevel", dim, None)
    guard.admit(settings, "L", SWITCH, off, None)
    off_seq = guard.transmitting("L", SWITCH, off)
    guard.transmitting("L", "/hmip/device/control/setDimLevel", dim)
    guard.record("L", SWITCH, off, "r", off_seq)
    assert guard.admit(settings, "L", SWITCH, off, None).send


# ── 5: Backup ─────────────────────────────────────────────────────────────────

@pytest.fixture
def installation(tmp_path):
    root = tmp_path / "bridge"
    (root / "config").mkdir(parents=True)
    (root / "data").mkdir()
    (root / "main.py").write_text("# app\n")
    (root / "config/config.yaml").write_text("homematic_token: synthetic\n")
    (root / "data/api_key.txt").write_text("synthetic")
    return root, tmp_path / "backups"


@pytest.mark.parametrize("broken", ["config", "data"])
def test_unreadable_directory_aborts_backup_without_rotation(installation, monkeypatch, broken):
    root, dest = installation
    old = backup.create(root, dest)
    real = os.scandir

    def scandir(path="."):
        if Path(path).name == broken:
            raise PermissionError("synthetic")
        return real(path)
    monkeypatch.setattr(backup.os, "scandir", scandir)
    with pytest.raises((backup.BackupError, OSError)):
        backup.create(root, dest, keep=1)
    monkeypatch.undo()
    assert [p.name for p in dest.glob("*.json")] == [old.name]
    assert not list(dest.glob(".partial-*"))


def test_backup_requires_configuration(installation):
    root, dest = installation
    (root / "config/config.yaml").unlink()
    with pytest.raises(backup.BackupError, match="[Rr]equired"):
        backup.create(root, dest)
    assert not list(dest.glob("*.tar.gz"))


# ── 6: Speicherfehler bei Events ──────────────────────────────────────────────

class FakeConnection:
    def __init__(self, script):
        self.script, self.requests = list(script), []

    def settimeout(self, _t):
        pass

    def ping(self):
        pass

    def close(self):
        pass

    def send(self, message):
        payload = json.loads(message)
        if payload["type"] == "HMIP_SYSTEM_REQUEST":
            self.requests.append(payload)

    def recv(self):
        if not self.script:
            state.stop_event.set()
            raise ConnectionError("Testende")
        return self.script.pop(0)(self)


def snapshot_message(connection):
    return json.dumps({**hcu(), "id": connection.requests[-1]["id"]})


def event_message(_connection):
    return json.dumps({"type": "HMIP_SYSTEM_EVENT", "body": {"eventTransaction": {"events": {
        "0": {"pushEventType": "HOME_CHANGED", "home": {}}}}}})


@pytest.fixture
def ws(monkeypatch):
    monkeypatch.setattr(state, "config", {"homematic_hcu": "h.test", "homematic_token": "t",
                                          "plugin_id": "p", "ssl_verify": False})
    monkeypatch.setattr(state, "config_internal", {"log_level": "info"})
    monkeypatch.setattr(state, "conn", None)
    monkeypatch.setattr(state, "WS_READY", False)
    monkeypatch.setattr(state, "LOXONE_HOST", "loxone.invalid")
    monkeypatch.setattr(state, "runtime_services", MagicMock())
    monkeypatch.setattr(transport, "push_event_devices", MagicMock())
    monkeypatch.setattr(transport, "_push_event_aggregates", MagicMock())
    state.pending.clear()

    def run(script, saves):
        connection = FakeConnection(script)
        with patch.object(transport.websocket, "create_connection", return_value=connection), \
             patch.object(transport, "save_system_state", side_effect=saves):
            transport.ws_loop()
        return connection
    return run


def test_failed_event_save_marks_stale_and_recovers_with_full_snapshot(ws):
    seen = []

    def observe(message):
        def step(connection):
            seen.append((state.WS_READY, len(connection.requests)))
            return message(connection)
        return step

    def finish(_connection):
        seen.append((state.WS_READY, len(_connection.requests)))
        state.stop_event.set()
        raise ConnectionError("Testende")
    ws([observe(snapshot_message), observe(event_message), observe(snapshot_message), finish],
       [True, False, True])
    # bereit → Event-Speicherfehler → veraltet + neue Anforderung → wieder bereit
    assert seen == [(False, 1), (True, 1), (False, 2), (True, 2)]
    transport.push_event_devices.assert_called_once()         # Live-Event geht trotzdem raus
    transport._push_event_aggregates.assert_not_called()      # Sammelwerte nicht aus altem Stand
    assert state.runtime_services.sync_snapshot.call_count == 2


def test_second_failure_during_recovery_needs_another_snapshot(ws):
    ready = []

    def finish(connection):
        ready.append((state.WS_READY, len(connection.requests)))
        state.stop_event.set()
        raise ConnectionError("Testende")

    def middle(connection):
        ready.append((state.WS_READY, len(connection.requests)))
        return snapshot_message(connection)
    ws([snapshot_message, event_message, event_message, snapshot_message, middle, finish],
       [True, False, False, True, True])
    assert ready == [(False, 3), (True, 3)]


def test_save_system_state_reports_event_failures(tmp_path, monkeypatch):
    import app.utils as utils
    path = tmp_path / "s.json"
    monkeypatch.setattr(utils, "SNAPSHOT_PATH", str(path))
    event = json.loads(event_message(None))
    assert utils.save_system_state(event) is False            # kein Snapshot vorhanden
    path.write_text("{kaputt", encoding="utf-8")
    assert utils.save_system_state(event) is False
    path.write_text(json.dumps(hcu()), encoding="utf-8")
    assert utils.save_system_state(event) is True
    with patch.object(utils, "_write_snapshot", side_effect=OSError("voll")):
        assert utils.save_system_state(event) is False


# ── 7: UDP-Fehler ─────────────────────────────────────────────────────────────

@pytest.fixture
def runtime(monkeypatch, tmp_path):
    monkeypatch.setattr(state, "config", {"loxone": {"miniserver_ip": "loxone.invalid", "udp_port": 7777}})
    monkeypatch.setattr(state, "config_internal", {"system_state_path": str(tmp_path / "s.json")})
    monkeypatch.setattr(state, "WS_READY", True)
    monkeypatch.setattr(services, "EnergyCollector", MagicMock())
    return services.RuntimeServices()


def big_snapshot():
    return hcu(devices={f"D{i}": {"functionalChannels": {"1": {"on": True}}} for i in range(100)})


@pytest.mark.parametrize("failure", ["create", "partial"])
def test_sync_reports_send_errors(runtime, monkeypatch, failure):
    sock = MagicMock()
    factory = MagicMock()
    factory.return_value.__enter__.return_value = sock
    factory.return_value.__exit__.return_value = False
    if failure == "create":
        factory.side_effect = OSError("kein Netz")
    else:
        sock.sendto.side_effect = [1, OSError("kein Netz")]
    monkeypatch.setattr(udp.socket, "socket", factory)
    with pytest.raises(OSError):
        runtime.sync_snapshot(big_snapshot())
    assert runtime.last_sync_at is None and runtime.last_sync_error
    monkeypatch.setattr(udp.socket, "socket", MagicMock())
    assert runtime.sync_snapshot(big_snapshot()) > 0
    assert runtime.last_sync_error is None and runtime.last_sync_packets > 1


def test_resync_route_reports_partial_failure(api, runtime, monkeypatch):
    client, _, _ = api
    Path(state.config_internal["system_state_path"]).write_text(json.dumps(big_snapshot()), encoding="utf-8")
    monkeypatch.setattr(state, "runtime_services", runtime)
    factory = MagicMock()
    factory.return_value.__enter__.return_value.sendto.side_effect = [1, OSError("kein Netz")]
    factory.return_value.__exit__.return_value = False
    monkeypatch.setattr(udp.socket, "socket", factory)
    response = client.post("/api/loxone/resync", headers=HEADERS)
    body = response.get_json()
    assert response.status_code == 502
    assert body["packets_sent"] == 1 and body["packets_total"] > 1


def test_failed_aggregate_push_is_retried(monkeypatch):
    snapshot = hcu(devices={"D": {"functionalChannels": {"0": {"unreach": True}}}})
    factory = MagicMock(side_effect=OSError("kein Netz"))
    monkeypatch.setattr(udp.socket, "socket", factory)
    udp.push_aggregates_if_changed("loxone.invalid", 1, snapshot)
    udp.push_aggregates_if_changed("loxone.invalid", 1, snapshot)
    assert factory.call_count == 2


# ── 8: Shelly-Identität ───────────────────────────────────────────────────────

def device(ip, online=True, last_seen=100, ident="SHSW-1-abc", mac="AABBCC000001"):
    return {"ip": ip, "id": ident, "mac": mac, "gen": 1, "name": ident, "online": online,
            "last_seen": last_seen, "channels": {"0": {"on": False}}}


@pytest.mark.parametrize("old_ip,new_ip", [("192.168.1.1", "192.168.1.2"), ("192.168.1.2", "192.168.1.1")])
def test_scan_replaces_address_and_keeps_other_offline_devices(tmp_path, monkeypatch, old_ip, new_ip):
    monkeypatch.setattr(shelly_mod, "_SHELLY_CACHE", str(tmp_path / "shelly.json"))
    other = device("192.168.1.99", ident="OTHER", mac="AABBCC000002")
    shelly_mod.save_cache([device(old_ip), other])
    monkeypatch.setattr(shelly_mod, "_probe_ip", lambda ip, _t: device(ip) if ip == new_ip else None)
    for _ in range(2):
        shelly_mod._run_scan("192.168.1.0/30", 0.1, False)
        cached = {d["ip"]: d["online"] for d in shelly_mod.load_cached()}
        assert cached == {new_ip: True, "192.168.1.99": False}


@pytest.mark.parametrize("reverse", [False, True])
def test_poller_ignores_stale_address_of_same_device(monkeypatch, reverse):
    monkeypatch.setattr(state, "config", {"loxone": {"miniserver_ip": "x"}, "shelly": {"enabled": True}})
    devices = [device("192.0.2.5", online=True), device("192.0.2.9", online=False, last_seen=10)]
    if reverse:
        devices.reverse()
    sent = []
    poller = ShellyStatePoller(fetch=lambda ip, _g: {"0": True} if ip == "192.0.2.5" else None,
                               send=lambda _h, _p, lines: sent.extend(lines), devices=lambda: devices)
    for _ in range(3):
        poller.poll()
    assert sent == ["shelly_SHSW-1-abc_available@1\r\n", "shelly_SHSW-1-abc_relay0_on@1\r\n"]


def test_mapping_lists_moved_shelly_once():
    from app.inventory import shelly_variables
    variables = shelly_variables([device("192.0.2.9", online=False, last_seen=10), device("192.0.2.5")])
    assert len(variables) == 2 and {v["ip"] for v in variables} == {"192.0.2.5"}


def test_poller_repeats_states_after_send_error(monkeypatch):
    monkeypatch.setattr(state, "config", {"loxone": {"miniserver_ip": "x"}, "shelly": {"enabled": True}})
    factory = MagicMock(side_effect=OSError("kein Netz"))
    monkeypatch.setattr(udp.socket, "socket", factory)
    poller = ShellyStatePoller(fetch=lambda _ip, _g: {"0": True}, devices=lambda: [device("192.0.2.5")])
    assert poller.poll() == 2 and poller.poll() == 2
    monkeypatch.setattr(udp.socket, "socket", MagicMock())
    assert poller.poll() == 2 and poller.poll() == 0


# ── 9: Healthcheck ────────────────────────────────────────────────────────────

class BrokenAdapter(BaseAdapter):
    name, display_name = "broken", "Broken"

    def start(self): ...
    def stop(self): ...
    def get_devices(self): return []
    def is_connected(self): return False
    def control(self, device_id, action, params=None): return False


def test_disabled_adapter_is_reported_but_not_unhealthy(api, monkeypatch):
    client, _, _ = api
    registry = AdapterRegistry()
    adapter = ShellyAdapter({"enabled": True})
    registry.register(adapter)
    monkeypatch.setattr(state, "adapter_registry", registry)
    assert client.get("/healthz").status_code == 200
    adapter.update_config({"enabled": False})
    response = client.get("/healthz")
    assert response.status_code == 200
    assert response.get_json()["adapters_disabled"] == ["shelly"]
    assert "shelly" not in response.get_json()["adapters"]
    adapter.update_config({"enabled": True})
    assert client.get("/healthz").get_json()["adapters"] == {"shelly": True}
    registry.register(BrokenAdapter())
    assert client.get("/healthz").status_code == 503


# ── 10: ersetzte Aufträge ─────────────────────────────────────────────────────

@pytest.mark.parametrize("rids,status", [
    (["rid"], "acknowledged"), (["duplicate:rid"], "duplicate"), (["superseded:"], "superseded"),
    (["rid", "duplicate:x"], "acknowledged"), (["rid", "superseded:"], "partial"),
])
def test_control_status_reflects_each_outcome(api, monkeypatch, rids, status):
    client, _, _ = api
    queue = list(rids)
    monkeypatch.setattr(routes, "plan_control", lambda *_a: [("/hmip/x", {"deviceId": r}) for r in rids])
    monkeypatch.setattr(routes, "_send_hmip_command", lambda *_a: (queue.pop(0), None))
    body = client.post("/hmipHeating", json={"group": "H"}, headers=HEADERS).get_json()
    assert body["status"] == status
    expected = [r.split(":")[0] if ":" in r else "acknowledged" for r in rids]
    assert [r["outcome"] for r in body["results"]] == expected


def test_legacy_route_reports_superseded(api, monkeypatch):
    client, _, _ = api
    monkeypatch.setattr(routes, "_send_hmip_command", lambda *_a: ("superseded:", None))
    body = client.post("/hmipSwitch", json={"device": "D", "on": True}, headers=HEADERS).get_json()
    assert body["outcome"] == "superseded"


def test_control_ui_distinguishes_outcomes():
    script = (ROOT / "templates/control_script.html").read_text(encoding="utf-8")
    assert "payload.status" in script
    for outcome in ("duplicate", "superseded", "partial"):
        assert outcome in script


# ── 11: Snapshotstatus ────────────────────────────────────────────────────────

@pytest.mark.parametrize("path", ["/api/inventory", "/api/loxone/mapping"])
def test_cached_snapshot_is_not_reported_as_live(api, monkeypatch, path):
    client, _, _ = api
    live = client.get(path, headers=HEADERS).get_json()
    assert live["snapshot_ready"] is True and live["snapshot_cached"] is True
    assert live["hcu_connected"] is True and live["snapshot_age_ms"] >= 0
    monkeypatch.setattr(state, "conn", None)
    monkeypatch.setattr(state, "WS_READY", False)
    response = client.get(path, headers=HEADERS)
    cached = response.get_json()
    assert response.status_code == 200
    assert cached["snapshot_ready"] is False and cached["snapshot_cached"] is True
    assert cached["hcu_connected"] is False


# ── 12: Feldfilter für Energiewerte ───────────────────────────────────────────

@pytest.mark.parametrize("field", ["power_w", "import_kwh", "export_kwh"])
@pytest.mark.parametrize("source", ["SHEM-1", "my_shelly_ch1", "shelly:aa:emeter:0"])
def test_energy_fields_are_filtered_by_full_name(field, source):
    name = f"shelly_{source}_ch0_{field}"
    assert udp.parse_variable(name) == {"entity": "shelly", "id": source, "channel": "0", "field": field}
    udp.configure({"filter": {"include_fields": [field]}})
    assert udp.is_sent(name)
    udp.configure({"filter": {"exclude_fields": [field]}})
    assert not udp.is_sent(name)


def test_shelly_state_fields_keep_working():
    assert udp.parse_variable("shelly_my_id_relay1_on") == {
        "entity": "shelly", "id": "my_id", "channel": "1", "field": "on"}
    assert udp.parse_variable("shelly_my_id_available")["field"] == "available"


# ── 13: YAML-Beispiel ─────────────────────────────────────────────────────────

def test_sample_filter_example_is_valid_when_uncommented():
    line = next(x for x in (ROOT / "config/config_sample.yaml").read_text(encoding="utf-8").splitlines()
                if x.strip().startswith("include_fields"))
    fields = yaml.safe_load(line.split("z.B.", 1)[1])
    base = {"homematic_hcu": "h", "homematic_token": "t", "plugin_id": "p"}
    assert "on" in fields
    assert validate_config({**base, "loxone": {"filter": {"include_fields": fields}}}) == []
    errors = validate_config({**base, "loxone": {"filter": {"include_fields": yaml.safe_load("[on]")}}})
    assert "Anführungszeichen" in errors[0]


# ── Sicherheitsvorsorge ───────────────────────────────────────────────────────

def _certificate(directory, name):
    """Selbstsigniertes Zertifikat ohne SAN, wie es die HCU ausliefert."""
    key, cert = directory / f"{name}.key", directory / f"{name}.crt"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", key, "-out", cert,
                    "-days", "2", "-subj", f"/CN={name}/O=test", "-addext", "basicConstraints=critical,CA:TRUE"],
                   check=True, capture_output=True)
    return key, cert


@pytest.mark.skipif(shutil.which("openssl") is None, reason="openssl fehlt")
def test_token_request_accepts_only_the_pinned_hcu_certificate(tmp_path):
    with patch("config.loader.load_config", return_value={}), \
         patch("config.loader.load_internal_config", return_value={}):
        spec = importlib.util.spec_from_file_location("request_token_review", ROOT / "app/request_token.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    key, cert = _certificate(tmp_path, "HCU-SYNTHETIC")
    _, foreign = _certificate(tmp_path, "OTHER")

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *_args):
            pass
    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        url = f"https://127.0.0.1:{server.server_port}/"
        assert module._post(url, {}, str(cert)).status_code == 200
        with pytest.raises(module.requests.exceptions.SSLError):
            module._post(url, {}, str(foreign))
    finally:
        server.shutdown()
        server.server_close()


def test_production_requirements_exclude_test_packages():
    assert "pytest" not in (ROOT / "requirements.txt").read_text(encoding="utf-8")
