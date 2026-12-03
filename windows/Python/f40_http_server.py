"""
f40_http_server.py
==================
Server HTTP REST per il rivelatore F40.
HTTP/1.1 con keep-alive per evitare disconnect continui su StreamDevice.

Gira su Windows (192.168.149.110:8088) insieme a TOKUPIC.

Avvio:
    venv\\Scripts\\python.exe f40_http_server.py
"""

from http.server import BaseHTTPRequestHandler
from socketserver import ThreadingMixIn, TCPServer
import json
import urllib.parse
import sys
import os
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from f40_wrapper import (
    ping, get_first_device_id, scan_devices,
    get_device_properties, get_device_property, set_device_property,
    snap, record, stop_acquisition, stop_all_acquisitions,
    get_measurements, save_measurement, remove_measurement,
    read_last_frame_as_flat_array,
    acquire_background, acquire_shading, set_correction,
    delete_background, delete_shading,
    reset_channel, toggle_device_activation, get_devices_state,
)
from f40_logger import init_logger, log_info, log_error, log_warn
from f40_transfer_worker import start_transfer_worker, queue_transfer
from f40_accumulator import start_accumulation, get_acq_status

TEMP_DIR = r"C:\Software\TokupicRemote\Python\temp"

# Cache filepath e dataout — aggiornati dalla IOC via POST /set_session
_session_filepath = ""
_session_dataout  = ""

HOST = "0.0.0.0"
PORT = 8088
SERVER_VERSION = "1.0"

TOKUPIC_EXE  = r"C:\Program Files\Hamamatsu\TokuPic\TokuPic.exe"
TOKUPIC_PORT = 9999
TOKUPIC_RECONNECT_TIMEOUT = 120  # secondi max attesa riconnessione
TOKUPIC_RECONNECT_INTERVAL = 3   # secondi tra tentativi ping
TOKUPIC_START_DELAY = 12         # secondi attesa avvio iniziale TOKUPIC

# ---------------------------------------------------------------------------
# Stato globale
# ---------------------------------------------------------------------------
_device_id     = None
_last_image_id = None
_start_time    = None
_request_count = 0
_error_count   = 0
_last_error    = ""
_snap_running  = False   # True mentre lo snap asincrono è in corso
_tokupic_recovering = False  # True durante riavvio TOKUPIC
_retry_done    = False   # True quando il retry snap dopo recovery è completato
_tokupic_ok    = True    # Cache stato TOKUPIC — aggiornata solo ogni 60s
_last_tokupic_check = 0.0
_prop_cache    = {}      # Cache proprietà device — aggiornata solo se snap non in corso

# Cache impostazioni device — riapplicate dopo ogni riavvio TOKUPIC
_device_settings = {
    "Integration Time": "500",      # ms — frame time per accumulo
    "Gain Mode":        "HighGain",
    "Binning Mode":     "Binning1x1",
}

# Parametri acquisizione
_frame_time_ms       = 500    # ms per singolo frame gRPC
_integration_time_ms = 20000  # ms totali (da PV integration_time)

# Rate limiter gRPC — evita troppe chiamate simultanee a TOKUPIC
import threading
_grpc_lock      = threading.Lock()
_last_grpc_time = 0.0
_GRPC_MIN_GAP   = 0.3   # secondi minimi tra chiamate gRPC

def _grpc_call(func, *args, **kwargs):
    """Esegue una chiamata gRPC serializzata con rate limiting.
    Usa try_acquire per non bloccare le richieste locali."""
    global _last_grpc_time
    # Acquisisce il lock con timeout per non bloccare indefinitamente
    acquired = _grpc_lock.acquire(timeout=15)
    if not acquired:
        raise RuntimeError("gRPC lock timeout — altra operazione in corso")
    try:
        now = time.time()
        gap = _GRPC_MIN_GAP - (now - _last_grpc_time)
        if gap > 0:
            time.sleep(gap)
        result = func(*args, **kwargs)
        _last_grpc_time = time.time()
        return result
    finally:
        _grpc_lock.release()


def _wait_tokupic_ready(timeout=TOKUPIC_RECONNECT_TIMEOUT) -> bool:
    """Aspetta che TOKUPIC sia raggiungibile via gRPC. Ritorna True se OK."""
    global _device_id, _tokupic_ok, _last_tokupic_check
    print(f"[F40] Attendo TOKUPIC (max {timeout}s)...")
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            result = json.loads(ping())
            if result.get("success"):
                _tokupic_ok = True
                _last_tokupic_check = time.time()
                _device_id = None  # forza re-discovery
                # Retry get_device_id — il device potrebbe non essere ancora pronto
                for attempt in range(5):
                    dev = get_device_id()
                    if dev:
                        # Riattiva il device e aspetta che sia davvero pronto
                        print(f"[F40] Riattivazione device {dev}...")
                        result_act = json.loads(toggle_device_activation(dev, True))
                        if result_act.get("success"):
                            print(f"[F40] Device attivato: {dev}")
                        else:
                            print(f"[F40] WARN attivazione: {result_act.get('message','')}")
                        # Aspetta brevemente che il device sia attivo
                        time.sleep(3)
                        # Riapplica impostazioni salvate
                        _restore_settings(dev)
                        _tokupic_recovering = False
                        log_info(f"TOKUPIC raggiungibile, device: {dev}")
                        return True
                    print(f"[F40] Device non ancora pronto (tentativo {attempt+1}/5)...")
                    time.sleep(2)
                    _device_id = None  # reset per forzare nuovo tentativo
                print("[F40] TOKUPIC raggiungibile (device non trovato)")
                return True
        except Exception:
            pass
        time.sleep(TOKUPIC_RECONNECT_INTERVAL)
    print("[F40] WARN: TOKUPIC non raggiungibile dopo timeout")
    _tokupic_ok = False
    return False


def _restore_settings(dev: str):
    """Riapplica le impostazioni device dopo riavvio TOKUPIC."""
    for prop, value in _device_settings.items():
        if value is not None:
            print(f"[F40] Restore {prop} = {value}")
            try:
                result = json.loads(set_device_property(dev, prop, value))
                if result.get("success"):
                    print(f"[F40] Restore OK: {prop} = {value}")
                else:
                    print(f"[F40] Restore WARN: {prop} → {result.get('message','')}")
            except Exception as e:
                print(f"[F40] Restore ERR: {prop} → {e}")
        time.sleep(0.5)  # pausa tra i set per non sovraccaricare TOKUPIC


def restart_tokupic() -> bool:
    """Riavvia TOKUPIC e aspetta che sia pronto."""
    import subprocess
    global _tokupic_ok, _tokupic_recovering
    _tokupic_recovering = True
    log_warn("Riavvio TOKUPIC in corso...")
    _tokupic_ok = False
    try:
        # Termina eventuali istanze esistenti
        subprocess.run(["taskkill", "/F", "/IM", "TokuPic.exe"],
                       capture_output=True)
        time.sleep(2)
        # Riavvia TOKUPIC con gRPC
        subprocess.Popen([TOKUPIC_EXE, "--p", str(TOKUPIC_PORT)],
                         creationflags=subprocess.CREATE_NEW_CONSOLE)
        log_info(f"TOKUPIC avviato ({TOKUPIC_EXE})")
        print(f"[F40] Attendo {TOKUPIC_START_DELAY}s avvio iniziale...")
        time.sleep(TOKUPIC_START_DELAY)
        return _wait_tokupic_ready()
    except Exception as e:
        print(f"[F40] ERRORE riavvio TOKUPIC: {e}")
        return False


def _write_header_sync(width: int, height: int, session: str, linux_path: str,
                       device_id: str, frame_time_ms: int = None,
                       integration_time_ms: int = None, n_frames: int = None):
    """Scrive header .hdr su Linux se non esiste già."""
    try:
        import paramiko, datetime
        key  = paramiko.Ed25519Key.from_private_key_file(r"C:\Users\Utente1\.ssh\f40_key")
        ssh  = paramiko.SSHClient()
        ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        ssh.connect("192.168.149.102", port=22, username="xlabsrv2",
                    pkey=key, timeout=10)
        sftp = ssh.open_sftp()
        try:
            sftp.stat(linux_path)
        except FileNotFoundError:
            sftp.mkdir(linux_path)
        hdr_path = f"{linux_path}/{session}.hdr"
        try:
            sftp.stat(hdr_path)
        except FileNotFoundError:
            now = datetime.datetime.now()
            ft  = frame_time_ms       or _frame_time_ms
            it  = integration_time_ms or _integration_time_ms
            nf  = n_frames            or round(it / ft)
            hdr = (
                f"detector=F40\ndevice_id={device_id}\n"
                f"width={width}\nheight={height}\n"
                f"dtype=uint16\nbyteorder=little\n"
                f"frame_time_ms={ft}\nintegration_time_ms={it}\nn_frames={nf}\n"
                f"gain_mode={_device_settings.get('Gain Mode','?')}\n"
                f"binning_mode={_device_settings.get('Binning Mode','?')}\n"
                f"date={now.strftime('%Y-%m-%d')}\ntime={now.strftime('%H:%M:%S')}\n"
            )
            with sftp.open(hdr_path, 'w') as f:
                f.write(hdr)
            log_info(f"Header scritto: {hdr_path}")
        sftp.close()
        ssh.close()
    except Exception as e:
        log_error(f"Scrittura header fallita: {e}")


def _do_dat_transfer_sync(dat_bytes: bytes, width: int, height: int,
                          session: str, linux_path: str, filename: str,
                          device_id: str,
                          frame_time_ms: int = None,
                          integration_time_ms: int = None,
                          n_frames: int = None):
    """Trasferimento SFTP sincrono — blocca fino al completamento."""
    try:
        import paramiko, datetime
        key  = paramiko.Ed25519Key.from_private_key_file(
            r"C:\Users\Utente1\.ssh\f40_key")
        ssh  = paramiko.SSHClient()
        ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        ssh.connect("192.168.149.102", port=22,
                    username="xlabsrv2", pkey=key, timeout=10)
        sftp = ssh.open_sftp()
        try:
            sftp.stat(linux_path)
        except FileNotFoundError:
            sftp.mkdir(linux_path)
        hdr_path = f"{linux_path}/{session}.hdr"
        try:
            sftp.stat(hdr_path)
        except FileNotFoundError:
            now = datetime.datetime.now()
            ft  = frame_time_ms       or _frame_time_ms
            it  = integration_time_ms or _integration_time_ms
            nf  = n_frames            or round(it / ft)
            hdr = (
                f"detector=F40\ndevice_id={device_id}\n"
                f"width={width}\nheight={height}\n"
                f"dtype=uint16\nbyteorder=little\n"
                f"frame_time_ms={ft}\nintegration_time_ms={it}\nn_frames={nf}\n"
                f"gain_mode={_device_settings.get('Gain Mode','?')}\n"
                f"binning_mode={_device_settings.get('Binning Mode','?')}\n"
                f"date={now.strftime('%Y-%m-%d')}\ntime={now.strftime('%H:%M:%S')}\n"
            )
            with sftp.open(hdr_path, 'w') as f:
                f.write(hdr)
            print(f"[F40-FT] Header scritto: {hdr_path}")
        dat_path = f"{linux_path}/{filename}"
        with sftp.open(dat_path, 'wb') as f:
            f.write(dat_bytes)
        print(f"[F40-FT] Trasferito (sync): {dat_path} ({width}x{height})")
        sftp.close()
        ssh.close()
    except Exception as e:
        print(f"[F40-FT] ERRORE trasferimento sync: {e}")


def _queue_dat_transfer(dat_bytes: bytes, width: int, height: int,
                        session: str, linux_path: str, filename: str,
                        device_id: str,
                        frame_time_ms: int = None,
                        integration_time_ms: int = None,
                        n_frames: int = None):
    """Trasferisce direttamente bytes .dat su Linux via SFTP."""
    import threading
    def _do():
        try:
            import paramiko, datetime
            key  = paramiko.Ed25519Key.from_private_key_file(
                r"C:\Users\Utente1\.ssh\f40_key")
            ssh  = paramiko.SSHClient()
            ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
            ssh.connect("192.168.149.102", port=22,
                        username="xlabsrv2", pkey=key, timeout=10)
            sftp = ssh.open_sftp()
            # Crea directory se non esiste
            try:
                sftp.stat(linux_path)
            except FileNotFoundError:
                sftp.mkdir(linux_path)
            # Scrivi header se non esiste
            hdr_path = f"{linux_path}/{session}.hdr"
            try:
                sftp.stat(hdr_path)
            except FileNotFoundError:
                now = datetime.datetime.now()
                ft  = frame_time_ms       or _frame_time_ms
                it  = integration_time_ms or _integration_time_ms
                nf  = n_frames            or round(it / ft)
                hdr = (
                    f"detector=F40\n"
                    f"device_id={device_id}\n"
                    f"width={width}\n"
                    f"height={height}\n"
                    f"dtype=uint16\n"
                    f"byteorder=little\n"
                    f"frame_time_ms={ft}\n"
                    f"integration_time_ms={it}\n"
                    f"n_frames={nf}\n"
                    f"gain_mode={_device_settings.get('Gain Mode','?')}\n"
                    f"binning_mode={_device_settings.get('Binning Mode','?')}\n"
                    f"date={now.strftime('%Y-%m-%d')}\n"
                    f"time={now.strftime('%H:%M:%S')}\n"
                )
                with sftp.open(hdr_path, 'w') as f:
                    f.write(hdr)
                print(f"[F40-FT] Header scritto: {hdr_path}")
            # Trasferisci .dat
            dat_path = f"{linux_path}/{filename}"
            with sftp.open(dat_path, 'wb') as f:
                f.write(dat_bytes)
            print(f"[F40-FT] Trasferito: {dat_path} ({width}x{height})")
            sftp.close()
            ssh.close()
        except Exception as e:
            print(f"[F40-FT] ERRORE trasferimento diretto: {e}")
    threading.Thread(target=_do, daemon=True, name="F40-DatTransfer").start()


def get_device_id():
    global _device_id
    if _device_id is None:
        result = json.loads(_grpc_call(get_first_device_id))
        if result.get("success"):
            _device_id = result["identifier"]
            print(f"[F40] Device ID: {_device_id}")
        else:
            print(f"[F40] WARN: impossibile ottenere device ID: {result}")
    return _device_id


def _uptime_str():
    if _start_time is None:
        return "0s"
    secs = int(time.time() - _start_time)
    h, r = divmod(secs, 3600)
    m, s = divmod(r, 60)
    return f"{h}h{m:02d}m{s:02d}s"


# ---------------------------------------------------------------------------
# Threading HTTP server con keep-alive
# ---------------------------------------------------------------------------
class ThreadingHTTPServer(ThreadingMixIn, TCPServer):
    allow_reuse_address = True
    daemon_threads = True
    timeout = 10  # secondi timeout per connessione


class F40Handler(BaseHTTPRequestHandler):

    # HTTP/1.0 — compatibile con StreamDevice (6 header fissi)
    protocol_version = "HTTP/1.0"

    def log_message(self, format, *args):
        print(f"[F40] {self.address_string()} {format % args}")

    def _send(self, code: int, body: bytes):
        global _request_count, _error_count, _last_error
        _request_count += 1
        if code >= 400:
            _error_count += 1
            try:
                _last_error = json.loads(body).get("message", "")
            except Exception:
                pass
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def setup(self):
        """Imposta timeout sul socket di ogni connessione."""
        super().setup()
        self.connection.settimeout(10)

    def _read_body(self) -> dict:
        length = int(self.headers.get("Content-Length", 0))
        if length == 0:
            return {}
        try:
            raw = self.rfile.read(length)
            if not raw:
                return {}
            raw = raw.strip()
            end = raw.rfind(b'}')
            if end >= 0:
                raw = raw[:end+1]
            return json.loads(raw)
        except Exception:
            return {}

    def _ok(self, data: dict) -> bytes:
        return (json.dumps({**data, "success": True}) + "\n").encode()

    def _err(self, msg: str) -> bytes:
        return (json.dumps({"success": False, "message": str(msg)}) + "\n").encode()

    # ----------------------------------------------------------------
    # GET
    # ----------------------------------------------------------------
    def do_GET(self):
        global _tokupic_ok, _last_tokupic_check
        path = urllib.parse.urlparse(self.path).path.rstrip("/")

        # Durante il recovery rispondi immediatamente senza chiamare gRPC
        # per evitare timeout curl nel devF40.c
        if _tokupic_recovering:
            if path == "/snap/status":
                self._send(200, b"running\n")
                return
            elif path == "/diag/snap_running":
                self._send(200, b"1\n")
                return
            elif path in ("/diag/tokupic_ok", "/ping"):
                self._send(200, (json.dumps({"success": False, "message": "recovering"}) + "\n").encode())
                return
            elif path.startswith("/diag/") or path.startswith("/ready/") or path.startswith("/property/"):
                self._send(503, (json.dumps({"success": False, "message": "TOKUPIC recovering"}) + "\n").encode())
                return

        dev  = get_device_id()

        try:
            # Diagnostica
            if path == "/ping":
                body = json.dumps({
                    "success":        True,
                    "server_version": SERVER_VERSION,
                    "uptime":         _uptime_str(),
                    "requests":       _request_count,
                    "errors":         _error_count,
                    "last_error":     _last_error,
                    "tokupic_ok":     _tokupic_ok,
                    "device_id":      dev or "",
                }) + "\n"
                self._send(200, body.encode())

            elif path == "/diag/version":
                self._send(200, (SERVER_VERSION + "\n").encode())

            elif path == "/diag/uptime":
                self._send(200, (_uptime_str() + "\n").encode())

            elif path == "/diag/requests":
                self._send(200, (str(_request_count) + "\n").encode())

            elif path == "/diag/errors":
                self._send(200, (str(_error_count) + "\n").encode())

            elif path == "/diag/last_error":
                self._send(200, ((_last_error or "none") + "\n").encode())

            elif path == "/diag/last_image":
                self._send(200, ((_last_image_id or "none") + "\n").encode())

            elif path == "/diag/retry_done":
                self._send(200, (("1" if _retry_done else "0") + "\n").encode())

            elif path == "/diag/frame_current":
                st = get_acq_status()
                self._send(200, (str(st["frame_cur"]) + "\n").encode())

            elif path == "/diag/frame_total":
                st = get_acq_status()
                self._send(200, (str(st["frame_tot"]) + "\n").encode())

            elif path == "/diag/tokupic_ready":
                # Risposta immediata basata sulla cache
                self._send(200, (("1" if _tokupic_ok else "0") + "\n").encode())

            elif path == "/diag/snap_running":
                self._send(200, (("1" if _snap_running else "0") + "\n").encode())

            # GET /snap/status → risposta locale, NO grpc_lock
            elif path == "/snap/status":
                if _snap_running:
                    st = get_acq_status()
                    i  = st["frame_cur"]
                    n  = st["frame_tot"]
                    self._send(200, (f"running ({i}/{n})\n").encode())
                else:
                    img = _last_image_id or "none"
                    self._send(200, (f"done:{img}\n").encode())

            elif path == "/diag/tokupic_ok":
                now = time.time()
                # Aggiorna solo ogni 60s e solo se snap non in corso
                if not _snap_running and (now - _last_tokupic_check) > 300:
                    try:
                        result = json.loads(_grpc_call(ping))
                        _tokupic_ok = result.get("success", False)
                    except Exception:
                        _tokupic_ok = False
                    _last_tokupic_check = time.time()
                self._send(200, (("1" if _tokupic_ok else "0") + "\n").encode())

            # Device
            elif path == "/device":
                result = json.loads(_grpc_call(get_first_device_id))
                self._send(200, (json.dumps(result) + "\n").encode())

            elif path == "/device/model":
                result = json.loads(_grpc_call(scan_devices))
                model = result["devices"][0]["model"] if result.get("success") else ""
                self._send(200, (model + "\n").encode())

            elif path == "/device/serial":
                result = json.loads(_grpc_call(scan_devices))
                serial = result["devices"][0]["serial"] if result.get("success") else ""
                self._send(200, (serial + "\n").encode())

            elif path == "/device/id":
                self._send(200, ((dev or "") + "\n").encode())

            # Properties
            elif path.startswith("/property/"):
                name = urllib.parse.unquote(path.split("/property/", 1)[1])
                if not dev:
                    self._send(503, self._err("Device non disponibile"))
                    return
                # Se snap in corso usa cache per non disturbare TOKUPIC
                if _snap_running and name in _prop_cache:
                    self._send(200, (json.dumps(_prop_cache[name]) + "\n").encode())
                    return
                result = json.loads(_grpc_call(get_device_property, dev, name))
                _prop_cache[name] = result  # aggiorna cache
                self._send(200, (json.dumps(result) + "\n").encode())

            elif path == "/properties":
                if not dev:
                    self._send(503, self._err("Device non disponibile"))
                    return
                result = json.loads(get_device_properties(dev))
                self._send(200, (json.dumps(result) + "\n").encode())

            # Measurements
            elif path == "/measurements":
                result = json.loads(_grpc_call(get_measurements))
                self._send(200, (json.dumps(result) + "\n").encode())

            # GET /ready/any → true se almeno una misura è completata
            elif path == "/ready/any":
                # Non chiamare gRPC durante snap
                if _snap_running:
                    self._send(200, (json.dumps({
                        "success": True, "ready": False
                    }) + "\n").encode())
                    return
                result = json.loads(_grpc_call(get_measurements))
                ready = False
                if result.get("success"):
                    for m in result.get("measurements", []):
                        if not m["is_measurement_in_progress"]:
                            ready = True
                            break
                self._send(200, (json.dumps({
                    "success": True,
                    "ready":   ready
                }) + "\n").encode())

            elif path.startswith("/ready/"):
                raw_id   = path.split("/ready/", 1)[1]
                image_id = _last_image_id if raw_id == "last" else raw_id
                if not image_id:
                    self._send(200, (json.dumps({
                        "success": True, "ready": False, "image_id": ""
                    }) + "\n").encode())
                    return
                result = json.loads(_grpc_call(get_measurements))
                ready  = False
                if result.get("success"):
                    for m in result.get("measurements", []):
                        if m["identifier"] == image_id:
                            ready = not m["is_measurement_in_progress"]
                            break
                self._send(200, (json.dumps({
                    "success":  True,
                    "ready":    ready,
                    "image_id": image_id
                }) + "\n").encode())

            else:
                self._send(404, self._err(f"Endpoint non trovato: {path}"))

        except Exception as e:
            self._send(500, self._err(str(e)))

    # ----------------------------------------------------------------
    # POST
    # ----------------------------------------------------------------
    def do_POST(self):
        global _last_image_id, _session_filepath, _session_dataout
        global _frame_time_ms, _integration_time_ms, _snap_running
        path = urllib.parse.urlparse(self.path).path.rstrip("/")
        body = self._read_body()
        dev  = get_device_id()

        try:
            if path.startswith("/property/"):
                name  = urllib.parse.unquote(path.split("/property/", 1)[1])
                value = str(body.get("value", ""))
                if not dev:
                    self._send(503, self._err("Device non disponibile"))
                    return
                result = json.loads(set_device_property(dev, name, value))
                if result.get("success") and name in _device_settings:
                    _device_settings[name] = value
                    log_info(f"Set {name} = {value} OK")
                    # Aggiorna integration_time_ms se cambia Integration Time
                    if name == "Integration Time":
                        try:
                            _integration_time_ms = int(value)
                            log_info(f"Integration time totale: {_integration_time_ms}ms = {round(_integration_time_ms/_frame_time_ms)} frame")
                        except ValueError:
                            pass
                self._send(200, (json.dumps(result) + "\n").encode())

            elif path == "/snap":
                if not dev:
                    self._send(503, self._err("Device non disponibile"))
                    return
                if _snap_running:
                    self._send(503, self._err("Snap già in corso"))
                    return
                # Risponde immediatamente per evitare timeout StreamDevice
                self._send(200, (json.dumps({
                    "success": True,
                    "image_identifier": "",
                    "message": "Snap avviato"
                }) + "\n").encode())
                # Avvia accumulatore frame
                def _on_acc_error(msg):
                    global _snap_running, _tokupic_ok
                    log_error(f"Accumulo errore: {msg}")
                    _tokupic_ok = False
                    _snap_running = False

                # Cattura i valori correnti al momento dell'avvio
                _cur_frame_time       = _frame_time_ms
                _cur_integration_time = _integration_time_ms
                _cur_n_frames         = max(1, round(_cur_integration_time / _cur_frame_time))

                # Cattura filepath e dataout al momento dell'avvio
                _cur_filepath = _session_filepath
                _cur_dataout  = _session_dataout

                def _on_acc_done(dat_bytes, width, height):
                    global _last_image_id, _snap_running, _tokupic_ok, _last_tokupic_check
                    import os
                    _last_image_id = "Measurement_accumulated"
                    _tokupic_ok = True
                    _last_tokupic_check = time.time()
                    log_info(f"Accumulo completato: {_cur_dataout} ({width}x{height}, "
                             f"{len(dat_bytes)//1024//1024}MB)")

                    # Se al momento dello start filepath/dataout erano vuoti, usa i valori attuali
                    eff_filepath = _cur_filepath or _session_filepath
                    eff_dataout  = _cur_dataout  or _session_dataout
                    if eff_filepath and eff_dataout:
                        session     = eff_filepath.rstrip("/").split("/")[-1]
                        linux_path  = f"/home/xlabsrv2/{eff_filepath}"
                        linux_file  = f"{linux_path}/{eff_dataout}"
                        local_file  = os.path.join(TEMP_DIR, eff_dataout)

                        # 1) Scrivi header su Linux (sincrono, piccolo)
                        _write_header_sync(width, height, session, linux_path,
                                           dev or "",
                                           frame_time_ms       = _cur_frame_time,
                                           integration_time_ms = _cur_integration_time,
                                           n_frames            = _cur_n_frames)

                        # 2) Salva .dat in locale (sincrono, veloce — disco locale)
                        try:
                            with open(local_file, "wb") as f:
                                f.write(dat_bytes)
                            log_info(f"File salvato in locale: temp\\{eff_dataout}")
                        except Exception as e:
                            log_error(f"Salvataggio locale fallito: {e}")

                        # 3) Accoda trasferimento SFTP asincrono
                        queue_transfer(local_file, linux_file)

                    # snap_running = False SUBITO — il scan può procedere
                    _snap_running = False

                _snap_running = True
                started = start_accumulation(
                    device_id           = dev,
                    frame_time_ms       = _cur_frame_time,
                    integration_time_ms = _cur_integration_time,
                    on_done             = _on_acc_done,
                    on_error            = _on_acc_error,
                )
                if not started:
                    _snap_running = False
                    log_error(f"Accumulo non avviato — già in corso! dataout={_session_dataout}")
                    self._send(503, self._err("Accumulo già in corso"))

            elif path == "/record":
                if not dev:
                    self._send(503, self._err("Device non disponibile"))
                    return
                num_frames  = int(body.get("num_frames",  10))
                buffer_size = int(body.get("buffer_size", 100))
                result = json.loads(record(dev, num_frames, buffer_size))
                if result.get("success"):
                    _last_image_id = result.get("image_identifier", "")
                self._send(200, (json.dumps(result) + "\n").encode())

            elif path == "/stop":
                if not dev:
                    self._send(503, self._err("Device non disponibile"))
                    return
                result = json.loads(stop_acquisition(dev))
                self._send(200, (json.dumps(result) + "\n").encode())

            elif path == "/stop_all":
                result = json.loads(_grpc_call(stop_all_acquisitions))
                self._send(200, (json.dumps(result) + "\n").encode())

            elif path == "/save":
                image_id  = body.get("image_id",  "")
                file_path = body.get("file_path", "")
                if not image_id or not file_path:
                    self._send(400, self._err("Richiesti image_id e file_path"))
                    return
                result = json.loads(save_measurement(image_id, file_path))
                self._send(200, (json.dumps(result) + "\n").encode())

            elif path == "/remove":
                image_id = body.get("image_id", "")
                if not image_id:
                    self._send(400, self._err("Richiesto image_id"))
                    return
                result = json.loads(_grpc_call(remove_measurement, image_id))
                self._send(200, (json.dumps(result) + "\n").encode())

            # GET /transfer/last/<session>/<filename>
            # es. GET /transfer/last/temp%2Fdata%2Ffoglia_1/proj_0001.dat
            elif path.startswith("/transfer/last/"):
                parts = path[len("/transfer/last/"):].split("/")
                if len(parts) < 2:
                    self._send(400, self._err("Formato: /transfer/last/<filepath>/<filename>"))
                    return
                filename = parts[-1]
                filepath = "/".join(parts[:-1])
                image_id = _last_image_id or ""
                if not image_id:
                    self._send(400, self._err("Nessuna misura disponibile"))
                    return
                session    = filepath.rstrip("/").split("/")[-1]
                linux_path = f"/home/xlabsrv2/{filepath}"
                queue_transfer(
                    image_id   = image_id,
                    session    = session,
                    filename   = filename,
                    device_id  = dev or "",
                    linux_path = linux_path,
                )
                self._send(200, (json.dumps({
                    "success":  True,
                    "message":  f"Accodato: {linux_path}/{filename}",
                }) + "\n").encode())

            # POST /transfer — accoda trasferimento file
            # body: {filepath: "temp/data/foglia_1", dataout: "proj_0001.dat"}
            elif path == "/transfer":
                filepath = body.get("filepath", "").strip()
                dataout  = body.get("dataout",  "").strip()
                image_id = _last_image_id or ""
                # Default se vuoti
                if not filepath:
                    from datetime import datetime
                    filepath = f"temp/data/default_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
                if not dataout:
                    dataout = "proj_000001.dat"
                if not image_id:
                    self._send(400, self._err("Nessuna misura disponibile"))
                    return
                # Estrai session name (ultimo segmento del path)
                session = filepath.rstrip("/").split("/")[-1]
                # Path completo su Linux: /home/xlabsrv2/{filepath}
                linux_path = f"/home/xlabsrv2/{filepath}"
                queue_transfer(
                    image_id  = image_id,
                    session   = session,
                    filename  = dataout,
                    device_id = dev or "",
                    linux_path = linux_path,
                )
                self._send(200, (json.dumps({
                    "success":  True,
                    "message":  f"Trasferimento accodato: {linux_path}/{dataout}",
                    "image_id": image_id,
                }) + "\n").encode())

            elif path == "/set_integration_time":
                try:
                    _integration_time_ms = int(body.get("value", "20000").strip())
                    log_info(f"Integration time totale: {_integration_time_ms}ms "
                             f"= {round(_integration_time_ms/_frame_time_ms)} frame")
                    self._send(200, (json.dumps({"success": True,
                                                 "n_frames": round(_integration_time_ms/_frame_time_ms)
                                                 }) + "\n").encode())
                except ValueError:
                    self._send(400, self._err("Valore non valido"))

            elif path == "/set_frame_time":
                try:
                    _frame_time_ms = int(body.get("value", "500").strip())
                    _device_settings["Integration Time"] = str(_frame_time_ms)
                    log_info(f"Frame time: {_frame_time_ms}ms")
                    # Manda a TOKUPIC
                    if dev:
                        set_device_property(dev, "Integration Time", str(_frame_time_ms))
                    self._send(200, (json.dumps({"success": True}) + "\n").encode())
                except ValueError:
                    self._send(400, self._err("Valore non valido"))

            elif path == "/set_filepath":
                _session_filepath = body.get("value", "").strip()
                print(f"[F40] Filepath: {_session_filepath}")
                self._send(200, (json.dumps({"success": True}) + "\n").encode())

            elif path == "/set_dataout":
                new_dataout = body.get("value", "").strip()
                if _snap_running:
                    # Ignora aggiornamenti dataout mentre snap è in corso
                    log_warn(f"set_dataout ignorato (snap in corso): {new_dataout}")
                else:
                    _session_dataout = new_dataout
                    print(f"[F40] Dataout: {_session_dataout}")
                self._send(200, (json.dumps({"success": True}) + "\n").encode())

            elif path == "/set_session":
                _session_filepath = body.get("filepath", "").strip()
                _session_dataout  = body.get("dataout",  "").strip()
                print(f"[F40] Session: {_session_filepath}/{_session_dataout}")
                self._send(200, (json.dumps({"success": True}) + "\n").encode())

            elif path == "/restart_tokupic":
                print("[F40] Riavvio TOKUPIC richiesto via HTTP")
                import threading
                def _do_restart():
                    restart_tokupic()
                threading.Thread(target=_do_restart, daemon=True).start()
                self._send(200, (json.dumps({
                    "success": True,
                    "message": f"Riavvio TOKUPIC avviato, attendi {TOKUPIC_RECONNECT_TIMEOUT}s"
                }) + "\n").encode())

            elif path == "/reset_channel":
                print("[F40] Reset canale gRPC richiesto")
                reset_channel()
                self._send(200, (json.dumps({
                    "success": True, "message": "Canale gRPC resettato"
                }) + "\n").encode())

            elif path == "/remove/last":
                if not _last_image_id:
                    self._send(200, (json.dumps({
                        "success": True,
                        "message": "Nessuna misura da rimuovere"
                    }) + "\n").encode())
                    return
                result = json.loads(_grpc_call(remove_measurement, _last_image_id))
                if result.get("success"):
                    print(f"[F40] Removed: {_last_image_id}")
                    _last_image_id = None
                    time.sleep(1.0)
                else:
                    # Misura non trovata — aggiorna comunque last_image_id
                    print(f"[F40] Remove failed, resetting: {_last_image_id}")
                    _last_image_id = None
                self._send(200, (json.dumps(result) + "\n").encode())

            elif path == "/background":
                if not dev:
                    self._send(503, self._err("Device non disponibile"))
                    return
                result = json.loads(acquire_background(dev))
                self._send(200, (json.dumps(result) + "\n").encode())

            elif path == "/shading":
                if not dev:
                    self._send(503, self._err("Device non disponibile"))
                    return
                result = json.loads(acquire_shading(dev))
                self._send(200, (json.dumps(result) + "\n").encode())

            elif path == "/correction":
                if not dev:
                    self._send(503, self._err("Device non disponibile"))
                    return
                use_bg = bool(body.get("background", True))
                use_sh = bool(body.get("shading",    True))
                result = json.loads(set_correction(dev, use_bg, use_sh))
                self._send(200, (json.dumps(result) + "\n").encode())

            else:
                self._send(404, self._err(f"Endpoint non trovato: {path}"))

        except Exception as e:
            self._send(500, self._err(str(e)))


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    _start_time = time.time()

    # Avvia file transfer worker
    import os
    os.makedirs(TEMP_DIR, exist_ok=True)
    log_path = init_logger()
    log_info(f"Log: {log_path}")
    start_transfer_worker()
    print(f"[F40] File transfer worker avviato")

    print(f"[F40] Avvio server HTTP/1.0 (threading) su {HOST}:{PORT}")
    print(f"[F40] Connessione a TOKUPIC su 127.0.0.1:9999 ...")

    result = json.loads(ping())
    if result.get("success"):
        print(f"[F40] TOKUPIC già in esecuzione")
        _tokupic_ok = True
        _last_tokupic_check = time.time()
        dev = get_device_id()
        if dev:
            _restore_settings(dev)
    else:
        print(f"[F40] TOKUPIC non in esecuzione — avvio in background")
        import threading
        def _startup_tokupic():
            # All'avvio non setta recovering — il server risponde normalmente
            # Il flag recovering è solo per i crash durante l'operazione
            global _tokupic_recovering
            _tokupic_recovering = False
            restart_tokupic()
            _tokupic_recovering = False
        threading.Thread(target=_startup_tokupic, daemon=True).start()

    server = ThreadingHTTPServer((HOST, PORT), F40Handler)
    print(f"[F40] Server in ascolto su http://{HOST}:{PORT}")
    print(f"[F40] Test: curl http://192.168.149.110:{PORT}/ping")
    print(f"[F40] Per fermare: Ctrl+C (graceful shutdown)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[F40] Arresto in corso...")
        # Aspetta fine snap asincrono se in corso
        if _snap_running:
            print("[F40] Attendo completamento snap...")
            for _ in range(20):  # max 10s
                if not _snap_running:
                    break
                time.sleep(0.5)
            if _snap_running:
                print("[F40] WARN: snap ancora in corso, arresto forzato")
        # Stop acquisizioni attive su TOKUPIC
        try:
            result = json.loads(stop_all_acquisitions())
            print(f"[F40] Acquisizioni fermate: {result.get('message','')}")
        except Exception as e:
            print(f"[F40] WARN: impossibile fermare acquisizioni: {e}")
        # Aspetta che il worker SFTP svuoti la coda
        try:
            from f40_transfer_worker import _transfer_queue
            if not _transfer_queue.empty():
                log_info(f"Attendo trasferimenti in coda ({_transfer_queue.qsize()} file)...")
                _transfer_queue.join()
                log_info("Coda SFTP svuotata")
        except Exception as e:
            log_warn(f"Impossibile attendere coda SFTP: {e}")
        # Ferma il server HTTP
        server.shutdown()
        server.server_close()
        log_info("Server fermato correttamente")
