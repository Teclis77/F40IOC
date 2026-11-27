"""
f40_file_transfer.py
====================
Modulo di trasferimento file F40.
Legge i pixel da TOKUPIC via read_last_frame_as_flat_array,
scrive .dat (raw uint16 little-endian) e .hdr (ASCII),
trasferisce via SFTP su Linux.

Avviato come thread daemon da f40_http_server.py.

Uso standalone:
    venv\Scripts\python.exe f40_file_transfer.py
"""

import os
import json
import time
import struct
import queue
import threading
import datetime
import sys

import paramiko

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from f40_wrapper import read_last_frame_as_flat_array, get_device_property

# ---------------------------------------------------------------------------
# Configurazione SFTP
# ---------------------------------------------------------------------------
SFTP_HOST    = "192.168.149.102"
SFTP_PORT    = 22
SFTP_USER    = "xlabsrv2"
SFTP_KEY     = r"C:\Users\Utente1\.ssh\f40_key"
SFTP_BASEDIR = "/home/xlabsrv2/temp/data"

# ---------------------------------------------------------------------------
# Coda di trasferimento
# ---------------------------------------------------------------------------
_transfer_queue = queue.Queue()
_transfer_lock  = threading.Lock()
_hdr_written    = {}   # {session_path: True} — evita di riscrivere l'header

# ---------------------------------------------------------------------------
# SFTP helper
# ---------------------------------------------------------------------------
def _get_sftp():
    """Apre una connessione SFTP verso Linux."""
    key  = paramiko.Ed25519Key.from_private_key_file(SFTP_KEY)
    ssh  = paramiko.SSHClient()
    ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    ssh.connect(SFTP_HOST, port=SFTP_PORT, username=SFTP_USER, pkey=key,
                timeout=10)
    return ssh, ssh.open_sftp()


def _mkdir_sftp(sftp, path):
    """Crea la directory remota se non esiste."""
    try:
        sftp.stat(path)
    except FileNotFoundError:
        sftp.mkdir(path)


def _write_hdr(sftp, session_path, session_name, width, height,
               device_id, integration_time, gain_mode="?", binning_mode="?"):
    """Scrive il file header della sessione (una volta sola)."""
    hdr_path = f"{session_path}/{session_name}.hdr"
    now      = datetime.datetime.now()
    content  = (
        f"detector=F40\n"
        f"device_id={device_id}\n"
        f"width={width}\n"
        f"height={height}\n"
        f"dtype=uint16\n"
        f"byteorder=little\n"
        f"integration_time={integration_time}\n"
        f"gain_mode={gain_mode}\n"
        f"binning_mode={binning_mode}\n"
        f"date={now.strftime('%Y-%m-%d')}\n"
        f"time={now.strftime('%H:%M:%S')}\n"
    )
    with sftp.open(hdr_path, 'w') as f:
        f.write(content)
    print(f"[F40-FT] Header scritto: {hdr_path}")


def _transfer_worker():
    """Thread worker che processa la coda di trasferimento."""
    print("[F40-FT] Worker avviato")
    while True:
        try:
            task = _transfer_queue.get(timeout=1)
        except queue.Empty:
            continue

        if task is None:
            print("[F40-FT] Worker terminato")
            break

        image_id     = task["image_id"]
        session      = task["session"]      # es. "foglia_1"
        filename     = task["filename"]     # es. "proj_0001.dat"
        device_id    = task.get("device_id", "")
        session_path = task.get("linux_path", f"{SFTP_BASEDIR}/{session}")

        try:
            # 1. Leggi pixels da TOKUPIC
            print(f"[F40-FT] Lettura pixels: {image_id}")
            raw = read_last_frame_as_flat_array(image_id)
            result = json.loads(raw)
            if not result.get("success"):
                print(f"[F40-FT] ERRORE lettura pixels: {result.get('message','')}")
                _transfer_queue.task_done()
                continue

            pixels = result["pixels"]
            width  = result["width"]
            height = result["height"]

            # 2. Converti in bytes uint16 little-endian
            dat_bytes = struct.pack(f"<{len(pixels)}H", *pixels)

            # 3. Connetti SFTP
            ssh, sftp = _get_sftp()

            try:
                # 4. Crea directory sessione se non esiste
                _mkdir_sftp(sftp, session_path)

                # 5. Scrivi header se non ancora scritto per questa sessione
                if session not in _hdr_written:
                    # Leggi proprietà per l'header
                    def _get_prop(name):
                        try:
                            r = json.loads(get_device_property(device_id, name))
                            return r.get("value", "?") if r.get("success") else "?"
                        except Exception:
                            return "?"
                    integration_time = _get_prop("Integration Time")
                    gain_mode        = _get_prop("Gain Mode")
                    binning_mode     = _get_prop("Binning Mode")
                    _write_hdr(sftp, session_path, session, width, height,
                               device_id, integration_time, gain_mode, binning_mode)
                    _hdr_written[session] = True

                # 6. Trasferisci .dat
                dat_path = f"{session_path}/{filename}"
                with sftp.open(dat_path, 'wb') as f:
                    f.write(dat_bytes)
                print(f"[F40-FT] Trasferito: {dat_path} ({width}x{height}, {len(pixels)} px)")

            finally:
                sftp.close()
                ssh.close()

        except Exception as e:
            print(f"[F40-FT] ERRORE trasferimento: {e}")

        _transfer_queue.task_done()


def start_transfer_worker():
    """Avvia il thread worker di trasferimento."""
    t = threading.Thread(target=_transfer_worker, daemon=True, name="F40-FileTransfer")
    t.start()
    return t


def queue_transfer(image_id: str, session: str, filename: str,
                   device_id: str = "", linux_path: str = ""):
    """
    Accoda un trasferimento file.

    Args:
        image_id:   identifier TOKUPIC (es. "Measurement_1_ABC...")
        session:    nome sessione (es. "foglia_1") — usato per l'header
        filename:   nome file .dat (es. "proj_0001.dat")
        device_id:  identifier device F40
        linux_path: path completo su Linux (es. "/home/xlabsrv2/temp/data/foglia_1")
    """
    if not linux_path:
        linux_path = f"{SFTP_BASEDIR}/{session}"
    _transfer_queue.put({
        "image_id":   image_id,
        "session":    session,
        "filename":   filename,
        "device_id":  device_id,
        "linux_path": linux_path,
    })
    print(f"[F40-FT] Accodato: {linux_path}/{filename} ({image_id})")


def stop_transfer_worker():
    """Ferma il worker gracefully."""
    _transfer_queue.put(None)


# ---------------------------------------------------------------------------
# Test standalone
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    import sys
    sys.path.insert(0, '.')
    from f40_wrapper import get_first_device_id, get_measurements

    print("[F40-FT] Test standalone")

    # Avvia worker
    worker = start_transfer_worker()

    # Ottieni device
    dev_raw = json.loads(get_first_device_id())
    if not dev_raw.get("success"):
        print("ERRORE: device non trovato")
        sys.exit(1)
    dev_id = dev_raw["identifier"]
    print(f"[F40-FT] Device: {dev_id}")

    # Usa l'ultima misura disponibile in TOKUPIC
    meas_raw = json.loads(get_measurements())
    if not meas_raw.get("success") or not meas_raw.get("measurements"):
        print("ERRORE: nessuna misura disponibile in TOKUPIC")
        print("Fai prima uno snap manuale da TOKUPIC")
        sys.exit(1)

    # Prende la prima misura disponibile
    meas = meas_raw["measurements"][0]
    image_id = meas["identifier"]
    print(f"[F40-FT] Uso misura esistente: {image_id}")

    # Accoda trasferimento
    queue_transfer(
        image_id  = image_id,
        session   = "test_f40",
        filename  = "proj_0001.dat",
        device_id = dev_id
    )

    # Aspetta completamento
    _transfer_queue.join()
    print("[F40-FT] Test completato")
    stop_transfer_worker()
