"""
f40_accumulator.py
==================
Acquisisce N frame da TOKUPIC (con integration_time = frame_time ms ciascuno),
li somma in uint32, calcola la media uint16 e produce il file .dat finale.

Gestisce automaticamente i crash di TOKUPIC riprendendo dal frame corrente.

Chiamato dal f40_http_server.py come thread separato.
"""

import json
import time
import struct
import threading

from f40_wrapper import (
    get_first_device_id,
    set_device_property,
    snap,
    read_last_frame_as_flat_array,
    remove_measurement,
)

# ---------------------------------------------------------------------------
# Stato globale accumulatore
# ---------------------------------------------------------------------------
_acq_lock       = threading.Lock()
_acq_running    = False
_acq_frame_cur  = 0
_acq_frame_tot  = 0
_acq_status     = "idle"   # "idle" | "running" | "done" | "error"
_acq_result_dat = None     # bytes del file .dat finale


def get_acq_status() -> dict:
    """Restituisce lo stato corrente dell'accumulatore."""
    return {
        "running":    _acq_running,
        "frame_cur":  _acq_frame_cur,
        "frame_tot":  _acq_frame_tot,
        "status":     _acq_status,
        "has_result": _acq_result_dat is not None,
    }


def get_acq_result() -> bytes:
    """Restituisce il file .dat finale (bytes) se disponibile."""
    return _acq_result_dat


def _do_accumulate(device_id: str, frame_time_ms: int, n_frames: int,
                   on_done=None, on_error=None):
    """
    Thread worker che esegue l'accumulo dei frame.

    Args:
        device_id:    identifier TOKUPIC
        frame_time_ms: integration time per singolo frame (ms)
        n_frames:     numero di frame da acquisire
        on_done:      callback(dat_bytes) chiamata al completamento
        on_error:     callback(msg) chiamata in caso di errore
    """
    global _acq_running, _acq_frame_cur, _acq_frame_tot, _acq_status, _acq_result_dat

    _acq_running   = True
    _acq_frame_cur = 0
    _acq_frame_tot = n_frames
    _acq_status    = "running"
    _acq_result_dat = None

    width = height = 0
    sum_array = None   # uint32 array, inizializzato al primo frame

    # Setta integration time per singolo frame
    r = json.loads(set_device_property(device_id, "Integration Time",
                                       str(frame_time_ms)))
    if not r.get("success"):
        print(f"[F40-ACC] ERRORE set integration time: {r.get('message','')}")
        _acq_status  = "error"
        _acq_running = False
        if on_error:
            on_error(f"Set integration time fallito: {r.get('message','')}")
        return

    print(f"[F40-ACC] Avvio accumulo: {n_frames} frame × {frame_time_ms}ms")

    i = 0
    max_retries = 3
    while i < n_frames:
        retries = 0
        frame_ok = False

        while retries < max_retries and not frame_ok:
            try:
                # Snap
                snap_raw = json.loads(snap(device_id,
                                           timeout=frame_time_ms / 1000.0 * 3 + 10))
                if not snap_raw.get("success"):
                    raise RuntimeError(f"Snap fallito: {snap_raw.get('message','')}")

                img_id = snap_raw["image_identifier"]

                # Leggi pixel
                frame_raw = json.loads(read_last_frame_as_flat_array(img_id))
                if not frame_raw.get("success"):
                    raise RuntimeError(f"Read pixels fallito: {frame_raw.get('message','')}")

                pixels = frame_raw["pixels"]
                w      = frame_raw["width"]
                h      = frame_raw["height"]

                # Inizializza sum_array al primo frame
                if sum_array is None:
                    width  = w
                    height = h
                    sum_array = [0] * (w * h)
                    print(f"[F40-ACC] Dimensioni: {w}x{h} = {w*h} pixel")

                # Somma
                for k in range(len(pixels)):
                    sum_array[k] += pixels[k]

                # Cancella da TOKUPIC
                remove_measurement(img_id)

                i += 1
                _acq_frame_cur = i
                print(f"[F40-ACC] Frame {i}/{n_frames} OK")
                frame_ok = True

            except Exception as e:
                retries += 1
                print(f"[F40-ACC] ERRORE frame {i+1} (tentativo {retries}/{max_retries}): {e}")

                if retries < max_retries:
                    # Recovery TOKUPIC
                    print(f"[F40-ACC] Recovery TOKUPIC...")
                    _tokupic_recovery(device_id, frame_time_ms)
                    # Riaggiorna device_id dopo recovery
                    dev_raw = json.loads(get_first_device_id())
                    if dev_raw.get("success"):
                        device_id = dev_raw["identifier"]
                else:
                    print(f"[F40-ACC] ERRORE: troppi tentativi su frame {i+1}")
                    _acq_status  = "error"
                    _acq_running = False
                    if on_error:
                        on_error(f"Troppi errori su frame {i+1}")
                    return

    # Calcola media uint16
    print(f"[F40-ACC] Calcolo media ({width}x{height})...")
    mean_pixels = [min(65535, v // n_frames) for v in sum_array]

    # Serializza in bytes uint16 little-endian
    dat_bytes = struct.pack(f"<{len(mean_pixels)}H", *mean_pixels)
    print(f"[F40-ACC] File .dat: {len(dat_bytes)} bytes")

    _acq_result_dat = dat_bytes
    _acq_status     = "done"
    _acq_running    = False

    print(f"[F40-ACC] Accumulo completato: {n_frames} frame, {width}x{height}")

    if on_done:
        on_done(dat_bytes, width, height)


def _tokupic_recovery(device_id: str, frame_time_ms: int):
    """Recovery TOKUPIC durante accumulo — riavvio e reimpostazione parametri."""
    import subprocess
    import time as _time

    TOKUPIC_EXE  = r"C:\Program Files\Hamamatsu\TokuPic\TokuPic.exe"
    TOKUPIC_PORT = 9999

    print("[F40-ACC] Riavvio TOKUPIC...")
    subprocess.run(["taskkill", "/F", "/IM", "TokuPic.exe"], capture_output=True)
    _time.sleep(2)
    subprocess.Popen([TOKUPIC_EXE, "--p", str(TOKUPIC_PORT)],
                     creationflags=subprocess.CREATE_NEW_CONSOLE)
    _time.sleep(12)

    # Aspetta che TOKUPIC sia pronto
    from f40_wrapper import ping, toggle_device_activation
    for _ in range(40):
        try:
            r = json.loads(ping())
            if r.get("success"):
                dev_raw = json.loads(get_first_device_id())
                if dev_raw.get("success"):
                    dev = dev_raw["identifier"]
                    json.loads(toggle_device_activation(dev, True))
                    _time.sleep(2)
                    # Reimpostazione parametri
                    json.loads(set_device_property(dev, "Integration Time",
                                                   str(frame_time_ms)))
                    json.loads(set_device_property(dev, "Gain Mode", "HighGain"))
                    json.loads(set_device_property(dev, "Binning Mode", "Binning1x1"))
                    print(f"[F40-ACC] TOKUPIC recuperato, device: {dev}")
                    return
        except Exception:
            pass
        _time.sleep(3)

    print("[F40-ACC] WARN: TOKUPIC recovery timeout")


def start_accumulation(device_id: str, frame_time_ms: int,
                       integration_time_ms: int,
                       on_done=None, on_error=None) -> bool:
    """
    Avvia l'accumulo in un thread separato.

    Args:
        device_id:          identifier TOKUPIC
        frame_time_ms:      durata singolo frame (ms, es. 500)
        integration_time_ms: tempo totale acquisizione (ms, es. 20000)
        on_done:            callback(dat_bytes, width, height)
        on_error:           callback(msg)

    Returns:
        True se avviato, False se già in corso
    """
    global _acq_running

    with _acq_lock:
        if _acq_running:
            return False

    n_frames = max(1, round(integration_time_ms / frame_time_ms))
    print(f"[F40-ACC] Pianificazione: {integration_time_ms}ms / {frame_time_ms}ms = {n_frames} frame")

    t = threading.Thread(
        target=_do_accumulate,
        args=(device_id, frame_time_ms, n_frames, on_done, on_error),
        daemon=True,
        name="F40-Accumulator"
    )
    t.start()
    return True


# ---------------------------------------------------------------------------
# Test standalone
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    import sys
    sys.path.insert(0, '.')

    print("[F40-ACC] Test standalone — 3 frame × 500ms")

    dev_raw = json.loads(get_first_device_id())
    if not dev_raw.get("success"):
        print("ERRORE: device non trovato")
        sys.exit(1)

    dev = dev_raw["identifier"]
    print(f"Device: {dev}")

    done_event = threading.Event()
    result = {}

    def on_done(dat_bytes, width, height):
        result["dat"]    = dat_bytes
        result["width"]  = width
        result["height"] = height
        print(f"[F40-ACC] DONE: {len(dat_bytes)} bytes, {width}x{height}")
        done_event.set()

    def on_error(msg):
        print(f"[F40-ACC] ERROR: {msg}")
        done_event.set()

    start_accumulation(
        device_id          = dev,
        frame_time_ms      = 500,
        integration_time_ms = 1500,  # 3 frame
        on_done            = on_done,
        on_error           = on_error,
    )

    done_event.wait(timeout=120)

    if "dat" in result:
        # Salva file di test
        with open("test_output.dat", "wb") as f:
            f.write(result["dat"])
        print(f"[F40-ACC] Salvato test_output.dat")
        import struct
        pixels = struct.unpack(f"<{len(result['dat'])//2}H", result["dat"])
        print(f"[F40-ACC] Min={min(pixels)} Max={max(pixels)} Mean={sum(pixels)//len(pixels)}")
    else:
        print("[F40-ACC] Nessun risultato")
