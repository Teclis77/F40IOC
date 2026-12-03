"""
f40_transfer_worker.py
======================
Worker SFTP daemon — gira sempre in background.
Prende file dalla coda (salvati in locale in temp\\) e li trasferisce su Linux via SFTP.
Retry automatico 3 volte con backoff, poi log errore e passa al prossimo.
"""

import os
import time
import queue
import threading
import datetime

import paramiko

from f40_logger import log_info, log_error, log_warn

# ---------------------------------------------------------------------------
# Configurazione
# ---------------------------------------------------------------------------
TEMP_DIR      = r"C:\Software\TokupicRemote\Python\temp"
SSH_HOST      = "192.168.149.102"
SSH_PORT      = 22
SSH_USER      = "xlabsrv2"
SSH_KEY_PATH  = r"C:\Users\Utente1\.ssh\f40_key"
MAX_RETRIES   = 3
RETRY_DELAY_S = 10   # secondi tra retry

# ---------------------------------------------------------------------------
# Coda trasferimenti
# ---------------------------------------------------------------------------
_transfer_queue = queue.Queue()
_worker_thread  = None


def queue_transfer(local_path: str, remote_path: str):
    """
    Accoda un trasferimento.

    Args:
        local_path:  path locale completo (es. C:\\...\\temp\\proj_000001.dat)
        remote_path: path remoto completo (es. /home/xlabsrv2/temp/data/session/proj_000001.dat)
    """
    _transfer_queue.put((local_path, remote_path))
    log_info(f"Transfer accodato: {os.path.basename(local_path)} → {remote_path}")


def start_transfer_worker():
    """Avvia il worker SFTP daemon."""
    global _worker_thread
    if _worker_thread and _worker_thread.is_alive():
        return
    _worker_thread = threading.Thread(
        target=_worker_loop,
        daemon=True,
        name="F40-SFTPWorker"
    )
    _worker_thread.start()
    log_info("Worker SFTP avviato")


def _get_sftp():
    """Apre connessione SFTP e restituisce (ssh, sftp)."""
    key  = paramiko.Ed25519Key.from_private_key_file(SSH_KEY_PATH)
    ssh  = paramiko.SSHClient()
    ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    ssh.connect(SSH_HOST, port=SSH_PORT, username=SSH_USER,
                pkey=key, timeout=15)
    sftp = ssh.open_sftp()
    return ssh, sftp


def _mkdir_remote(sftp, remote_dir: str):
    """Crea directory remota se non esiste."""
    try:
        sftp.stat(remote_dir)
    except FileNotFoundError:
        sftp.mkdir(remote_dir)


def _transfer_file(local_path: str, remote_path: str):
    """Trasferisce un file locale su Linux via SFTP. Raise su errore."""
    ssh, sftp = _get_sftp()
    try:
        remote_dir = remote_path.rsplit("/", 1)[0]
        _mkdir_remote(sftp, remote_dir)
        sftp.put(local_path, remote_path)
        size = os.path.getsize(local_path)
        log_info(f"SFTP OK: {os.path.basename(local_path)} "
                 f"({size // 1024 // 1024}MB) → {remote_path}")
    finally:
        sftp.close()
        ssh.close()


def _worker_loop():
    """Loop infinito del worker SFTP."""
    log_info("Worker SFTP in ascolto...")
    while True:
        try:
            local_path, remote_path = _transfer_queue.get(timeout=5)
        except queue.Empty:
            continue

        if not os.path.exists(local_path):
            log_error(f"File locale non trovato: {local_path}")
            _transfer_queue.task_done()
            continue

        success = False
        for attempt in range(1, MAX_RETRIES + 1):
            try:
                _transfer_file(local_path, remote_path)
                success = True
                break
            except Exception as e:
                log_error(f"SFTP tentativo {attempt}/{MAX_RETRIES} fallito "
                          f"({os.path.basename(local_path)}): {e}")
                if attempt < MAX_RETRIES:
                    time.sleep(RETRY_DELAY_S * attempt)

        if success:
            # Rimuovi file locale dopo trasferimento OK
            try:
                os.remove(local_path)
            except Exception as e:
                log_warn(f"Impossibile rimuovere file locale {local_path}: {e}")
        else:
            log_error(f"SFTP fallito dopo {MAX_RETRIES} tentativi: "
                      f"{os.path.basename(local_path)} NON trasferito — "
                      f"file conservato in {local_path}")

        _transfer_queue.task_done()
