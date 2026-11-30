"""
f40_http_server.py
==================
Server HTTP REST per il rivelatore F40.
HTTP/1.1 con keep-alive per evitare disconnect continui su StreamDevice.

Gira su Windows (192.168.149.110:8088) insieme a TOKUPIC.

Avvio:
    venv\Scripts\python.exe f40_http_server.py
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
from f40_file_transfer import start_transfer_worker, queue_transfer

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
_tokupic_ok    = True    # Cache stato TOKUPIC — aggiornata solo ogni 60s
_last_tokupic_check = 0.0
_prop_cache    = {}      # Cache proprietà device — aggiornata solo se snap non in corso

# Cache impostazioni device — riapplicate dopo ogni riavvio TOKUPIC
# I valori vengono aggiornati dalla IOC via POST /property/<name>
# I default qui sotto vengono usati solo se la IOC non ha ancora mandato i valori
_device_settings = {
    "Integration Time": "20000",    # ms — default per misura
    "Gain Mode":        "HighGain", # LowGain / HighGain
    "Binning Mode":     "Binning1x1",
}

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
                        print(f"[F40] TOKUPIC raggiungibile, device: {dev}")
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
    global _tokupic_ok
    print("[F40] Riavvio TOKUPIC...")
    _tokupic_ok = False
    try:
        # Termina eventuali istanze esistenti
        subprocess.run(["taskkill", "/F", "/IM", "TokuPic.exe"],
                       capture_output=True)
        time.sleep(2)
        # Riavvia TOKUPIC con gRPC
        subprocess.Popen([TOKUPIC_EXE, "--p", str(TOKUPIC_PORT)],
                         creationflags=subprocess.CREATE_NEW_CONSOLE)
        print(f"[F40] TOKUPIC avviato ({TOKUPIC_EXE} --p {TOKUPIC_PORT})")
        print(f"[F40] Attendo {TOKUPIC_START_DELAY}s avvio iniziale...")
        time.sleep(TOKUPIC_START_DELAY)
        return _wait_tokupic_ready()
    except Exception as e:
        print(f"[F40] ERRORE riavvio TOKUPIC: {e}")
        return False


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

            elif path == "/diag/tokupic_ready":
                # Risposta immediata basata sulla cache
                self._send(200, (("1" if _tokupic_ok else "0") + "\n").encode())

            elif path == "/diag/snap_running":
                self._send(200, (("1" if _snap_running else "0") + "\n").encode())

            # GET /snap/status → risposta locale, NO grpc_lock
            elif path == "/snap/status":
                if _snap_running:
                    self._send(200, b"running\n")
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
        global _last_image_id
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
                    print(f"[F40] Setting salvato: {name} = {value}")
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
                # Esegui snap in thread separato
                import threading
                def _do_snap():
                    global _last_image_id, _snap_running, _tokupic_ok, _last_tokupic_check
                    _snap_running = True
                    snap_timeout = 120  # secondi max per uno snap (>integration_time)
                    try:
                        import signal
                        print(f"[F40] Snap thread avviato (timeout {snap_timeout}s)")
                        raw = snap(dev)
                        print(f"[F40] Snap raw result: {raw}")
                        result = json.loads(raw)
                        if result.get("success"):
                            _last_image_id = result.get("image_identifier", "")
                            _tokupic_ok = True
                            _last_tokupic_check = time.time()
                            print(f"[F40] Snap OK: {_last_image_id}")
                        else:
                            print(f"[F40] Snap ERR: {result.get('message','')}")
                            _tokupic_ok = False
                            # Riavvio completo TOKUPIC — ToggleActivation non basta
                            print("[F40] Riavvio completo TOKUPIC...")
                            if restart_tokupic():
                                # Retry snap dopo riavvio
                                _device_id = None
                                new_dev = get_device_id()
                                if new_dev:
                                    print(f"[F40] Retry snap dopo riavvio (device={new_dev})...")
                                    _snap_status = "running"  # segnala al sequencer che lo snap è ripartito
                                    raw2 = snap(new_dev)
                                    result2 = json.loads(raw2)
                                    if result2.get("success"):
                                        _last_image_id = result2.get("image_identifier", "")
                                        _tokupic_ok = True
                                        _last_tokupic_check = time.time()
                                        print(f"[F40] Snap retry OK: {_last_image_id}")
                                    else:
                                        print(f"[F40] Snap retry ERR: {result2.get('message','')}")
                            else:
                                print("[F40] ERRORE: impossibile riavviare TOKUPIC")
                    except Exception as e:
                        _tokupic_ok = False
                        print(f"[F40] Snap EXCEPTION: {type(e).__name__}: {e}")
                        # Verifica se TOKUPIC è ancora vivo
                        print("[F40] Verifica connessione TOKUPIC...")
                        if not _wait_tokupic_ready(timeout=10):
                            print("[F40] TOKUPIC non risponde — riavvio automatico")
                            restart_tokupic()
                    finally:
                        print(f"[F40] Snap thread terminato, _last_image_id={_last_image_id}")
                        _snap_running = False
                threading.Thread(target=_do_snap, daemon=True).start()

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
        threading.Thread(target=restart_tokupic, daemon=True).start()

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
        # Ferma il server HTTP
        server.shutdown()
        server.server_close()
        print("[F40] Server fermato correttamente")
