"""
f40_logger.py
=============
Logger centralizzato per il sistema F40.
Crea un nuovo file di log ad ogni avvio del server HTTP.
Formato: Log\\YYYYMMDD_HHMMSS_f40.log
"""

import os
import datetime
import threading

_log_lock = threading.Lock()
_log_file = None
_log_path = None

LOG_DIR = r"C:\Software\TokupicRemote\Python\Log"


def init_logger():
    """Inizializza il logger — crea un nuovo file di log."""
    global _log_file, _log_path

    os.makedirs(LOG_DIR, exist_ok=True)
    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    _log_path = os.path.join(LOG_DIR, f"{ts}_f40.log")
    _log_file = open(_log_path, "w", encoding="utf-8", buffering=1)  # line-buffered
    _write("INFO", f"Log avviato: {_log_path}")
    return _log_path


def _write(level: str, msg: str):
    ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] [{level:<5}] {msg}\n"
    with _log_lock:
        if _log_file:
            _log_file.write(line)
        # Stampa anche su console (senza le GET di polling)
        print(line, end="")


def log_info(msg: str):
    _write("INFO", msg)


def log_error(msg: str):
    _write("ERROR", msg)


def log_warn(msg: str):
    _write("WARN", msg)


def close_logger():
    global _log_file
    if _log_file:
        _write("INFO", "Logger chiuso")
        _log_file.close()
        _log_file = None
