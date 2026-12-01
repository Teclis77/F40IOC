"""
f40_wrapper.py
==============
Wrapper sincrono per le API gRPC di TOKUPIC (F40 detector).
Usa stubs classiche generate con grpc_tools.protoc.

Ogni funzione restituisce una stringa JSON con {"success": bool, ...}
"""

import json
import grpc

try:
    import Acquisition_pb2
    import Acquisition_pb2_grpc
    import Devices_pb2
    import Devices_pb2_grpc
    import Application_pb2
    import Application_pb2_grpc
    _AVAILABLE = True
    _IMPORT_ERROR = None
except ImportError as e:
    _AVAILABLE = False
    _IMPORT_ERROR = str(e)

TOKUPIC_HOST = "127.0.0.1"
TOKUPIC_PORT = 9999


def reset_channel():
    """Placeholder — con canale non persistente non serve reset."""
    pass


def _ch():
    """Apre un nuovo canale gRPC verso TOKUPIC per ogni chiamata."""
    return grpc.insecure_channel(
        f"{TOKUPIC_HOST}:{TOKUPIC_PORT}",
        options=[
            ('grpc.max_receive_message_length', 64 * 1024 * 1024),  # 64 MB
            ('grpc.max_send_message_length',    64 * 1024 * 1024),
        ]
    )


def _check():
    if not _AVAILABLE:
        raise RuntimeError(f"Stubs non disponibili: {_IMPORT_ERROR}")


def _err(msg):
    return json.dumps({"success": False, "message": str(msg)})


def _ok(**kwargs):
    return json.dumps({"success": True, **kwargs})


# ---------------------------------------------------------------------------
# Application
# ---------------------------------------------------------------------------

def ping() -> str:
    """Verifica che TOKUPIC sia raggiungibile via DiscoverDevices."""
    _check()
    try:
        with _ch() as ch:
            stub = Devices_pb2_grpc.DeviceServiceStub(ch)
            resp = stub.DiscoverDevices(
                Devices_pb2.DiscoverDevicesRequest(enforceScan=False))
            if resp.successful:
                dev_id = resp.devices[0].identifier if resp.devices else ""
                return json.dumps({
                    "success": True,
                    "message": f"TOKUPIC raggiungibile. Device: {dev_id}"
                })
            return json.dumps({"success": False, "message": "DiscoverDevices fallito"})
    except Exception as e:
        return _err(e)


# ---------------------------------------------------------------------------
# Devices
# ---------------------------------------------------------------------------

def get_first_device_id(enforce_scan: bool = False) -> str:
    """Restituisce l'identifier del primo dispositivo trovato."""
    _check()
    try:
        with _ch() as ch:
            stub = Devices_pb2_grpc.DeviceServiceStub(ch)
            # Prima prova senza scan
            resp = stub.DiscoverDevices(
                Devices_pb2.DiscoverDevicesRequest(enforceScan=enforce_scan))
            # Se non trova device, forza un rescan
            if resp.successful and len(resp.devices) == 0:
                resp = stub.DiscoverDevices(
                    Devices_pb2.DiscoverDevicesRequest(enforceScan=True))
            if not resp.successful or len(resp.devices) == 0:
                return _err("Nessun dispositivo trovato")
            d = resp.devices[0]
            return json.dumps({
                "success":    True,
                "identifier": d.identifier,
                "model":      d.model,
                "serial":     d.serial
            })
    except Exception as e:
        return _err(e)


def scan_devices(enforce_scan: bool = False) -> str:
    """Elenca tutti i dispositivi connessi a TOKUPIC."""
    _check()
    try:
        with _ch() as ch:
            stub = Devices_pb2_grpc.DeviceServiceStub(ch)
            resp = stub.DiscoverDevices(
                Devices_pb2.DiscoverDevicesRequest(enforceScan=enforce_scan))
            if not resp.successful:
                return _err("Scan dispositivi fallito")
            devices = []
            for d in resp.devices:
                devices.append({
                    "identifier": d.identifier,
                    "model":      d.model,
                    "serial":     d.serial
                })
            return json.dumps({"success": True, "devices": devices})
    except Exception as e:
        return _err(e)


def get_device_properties(device_id: str) -> str:
    """Legge tutte le proprietà del dispositivo."""
    _check()
    try:
        with _ch() as ch:
            stub = Devices_pb2_grpc.DeviceServiceStub(ch)
            resp = stub.GetDeviceProperties(
                Devices_pb2.GetDevicePropertiesRequest(deviceIdentifier=device_id))
            if not resp.successful:
                return _err("Lettura proprietà fallita")
            props = {}
            for p in resp.deviceProperties:
                props[p.friendlyName] = p.valueAsString
            return json.dumps({"success": True, "properties": props})
    except Exception as e:
        return _err(e)


def get_device_property(device_id: str, name: str) -> str:
    """Legge una singola proprietà del dispositivo via GetDeviceProperties + filter."""
    _check()
    try:
        with _ch() as ch:
            stub = Devices_pb2_grpc.DeviceServiceStub(ch)
            resp = stub.GetDeviceProperties(
                Devices_pb2.GetDevicePropertiesRequest(deviceIdentifier=device_id))
            if not resp.successful:
                return _err("Lettura proprietà fallita")
            for p in resp.deviceProperties:
                if p.friendlyName == name:
                    return json.dumps({
                        "success": True,
                        "name":    p.friendlyName,
                        "value":   p.valueAsString
                    })
            return _err(f"Proprietà '{name}' non trovata")
    except Exception as e:
        return _err(e)


def get_devices_state() -> str:
    """Legge lo stato di attivazione di tutti i device."""
    _check()
    try:
        with _ch() as ch:
            stub = Devices_pb2_grpc.DeviceServiceStub(ch)
            resp = stub.GetDevicesState(
                Devices_pb2.GetDevicesStateRequest())
            if not resp.successful:
                return _err("GetDevicesState fallito")
            states = []
            for s in resp.deviceStates:
                states.append({
                    "identifier": s.deviceIdentifier,
                    "is_active":  s.isActive,
                    "state":      s.State
                })
            return json.dumps({"success": True, "states": states})
    except Exception as e:
        return _err(e)


def toggle_device_activation(device_id: str, activate: bool = True) -> str:
    """Attiva o disattiva un device (open/close)."""
    _check()
    try:
        with _ch() as ch:
            stub = Devices_pb2_grpc.DeviceServiceStub(ch)
            resp = stub.ToggleDeviceActivation(
                Devices_pb2.ToggleDeviceActivationRequest(
                    deviceIdentifier=device_id,
                    activateDevice=activate))
            return json.dumps({
                "success": resp.successful,
                "message": ("Device attivato" if activate else "Device disattivato")
                           if resp.successful else "Toggle activation fallito"
            })
    except Exception as e:
        return _err(e)


def set_device_property(device_id: str, name: str, value: str) -> str:
    """Imposta una proprietà del dispositivo cercando per friendlyName."""
    _check()
    try:
        with _ch() as ch:
            stub = Devices_pb2_grpc.DeviceServiceStub(ch)
            # Cerca l'identifier dalla friendlyName
            props_resp = stub.GetDeviceProperties(
                Devices_pb2.GetDevicePropertiesRequest(deviceIdentifier=device_id))
            if not props_resp.successful:
                return _err("Lettura proprietà fallita")
            prop_id = None
            for p in props_resp.deviceProperties:
                if p.friendlyName == name or p.identifier == name:
                    prop_id = p.identifier
                    break
            if prop_id is None:
                return _err(f"Proprietà '{name}' non trovata")
            resp = stub.SetDeviceProperty(
                Devices_pb2.SetDevicePropertyRequest(
                    deviceIdentifier=device_id,
                    propertyIdentifier=prop_id,
                    valueAsString=value))
            if not resp.successful:
                return _err(f"Set proprietà '{name}' fallito")
            return json.dumps({"success": True, "name": name, "value": value})
    except Exception as e:
        return _err(e)


# ---------------------------------------------------------------------------
# Acquisition
# ---------------------------------------------------------------------------

def snap(device_id: str, timeout: float = 180.0) -> str:
    """Acquisisce una singola immagine (snap)."""
    _check()
    try:
        with _ch() as ch:
            stub = Acquisition_pb2_grpc.AcquisitionServiceStub(ch)
            resp = stub.Snap(
                Acquisition_pb2.SnapRequest(deviceIdentifier=device_id),
                timeout=timeout)
            if not resp.successful:
                return _err("Snap fallito")
            return json.dumps({
                "success":          True,
                "image_identifier": resp.imageIdentifier,
                "message":          "Snap completato"
            })
    except Exception as e:
        return _err(e)


def record(device_id: str, num_frames: int = 10, buffer_size: int = 100) -> str:
    """Acquisisce una sequenza di immagini (record)."""
    _check()
    try:
        with _ch() as ch:
            stub = Acquisition_pb2_grpc.AcquisitionServiceStub(ch)
            resp = stub.Record(
                Acquisition_pb2.RecordRequest(
                    deviceIdentifier=device_id,
                    numberOfFrames=num_frames,
                    bufferSize=buffer_size))
            if not resp.successful:
                return _err("Record fallito")
            return json.dumps({
                "success":          True,
                "image_identifier": resp.imageIdentifier,
                "message":          "Record completato"
            })
    except Exception as e:
        return _err(e)


def stop_acquisition(device_id: str) -> str:
    """Ferma l'acquisizione in corso."""
    _check()
    try:
        with _ch() as ch:
            stub = Acquisition_pb2_grpc.AcquisitionServiceStub(ch)
            resp = stub.StopAcquisition(
                Acquisition_pb2.StopAcquisitionRequest(deviceIdentifier=device_id))
            return json.dumps({
                "success": resp.successful,
                "message": "Acquisizione fermata" if resp.successful else "Stop fallito"
            })
    except Exception as e:
        return _err(e)


def stop_all_acquisitions() -> str:
    """Ferma tutte le acquisizioni attive (non fatale se nessuna attiva)."""
    _check()
    try:
        with _ch() as ch:
            stub = Acquisition_pb2_grpc.AcquisitionServiceStub(ch)
            resp = stub.StopAllAcquisitions(
                Acquisition_pb2.StopAllAcquisitionsRequest())
            return json.dumps({
                "success": True,
                "message": "Tutte le acquisizioni fermate"
            })
    except Exception as e:
        return json.dumps({"success": True, "message": f"Stop all: {e}"})


def get_measurements() -> str:
    """Legge la lista delle misure nel repository TOKUPIC."""
    _check()
    try:
        with _ch() as ch:
            stub = Acquisition_pb2_grpc.AcquisitionServiceStub(ch)
            resp = stub.GetImages(Acquisition_pb2.GetImagesRequest())
            if not resp.successful:
                return _err("GetImages fallito")
            measurements = []
            for img in resp.Images:
                measurements.append({
                    "identifier":               img.identifier,
                    "friendly_name":            img.friendlyName,
                    "is_measurement_in_progress": img.isMeasurementInProgress,
                })
            return json.dumps({"success": True, "measurements": measurements})
    except Exception as e:
        return _err(e)


def save_measurement(image_id: str, file_path: str) -> str:
    """Salva una misura su file."""
    _check()
    try:
        with _ch() as ch:
            stub = Acquisition_pb2_grpc.AcquisitionServiceStub(ch)
            resp = stub.SaveImage(
                Acquisition_pb2.SaveImageRequest(
                    imageIdentifier=image_id,
                    filePath=file_path))
            return json.dumps({
                "success": resp.successful,
                "message": "Salvato" if resp.successful else "Save fallito"
            })
    except Exception as e:
        return _err(e)


def remove_measurement(image_id: str) -> str:
    """Rimuove una misura dal repository TOKUPIC."""
    _check()
    try:
        with _ch() as ch:
            stub = Acquisition_pb2_grpc.AcquisitionServiceStub(ch)
            resp = stub.RemoveImage(
                Acquisition_pb2.RemoveImageRequest(imageIdentifier=image_id))
            return json.dumps({
                "success": resp.successful,
                "message": "Misura rimossa" if resp.successful else "Remove fallito"
            })
    except Exception as e:
        return _err(e)


def read_last_frame_as_flat_array(image_id: str) -> str:
    """Legge l'ultimo frame come array piatto (streaming RPC)."""
    _check()
    try:
        with _ch() as ch:
            stub = Acquisition_pb2_grpc.AcquisitionServiceStub(ch)
            # ReadImage è una streaming RPC — itera i chunk
            request = Acquisition_pb2.ReadImageRequest(
                imageIdentifier=image_id,
                requestType=Acquisition_pb2.ImageRequestTypeID.Value('SINGLE_FRAME'),
                frameIndex=0,
                withMetaData=False)
            width  = 0
            height = 0
            pixels = []
            for chunk in stub.ReadImage(request):
                if not chunk.successful:
                    return _err("ReadImage chunk fallito")
                frame = chunk.Frame
                width  = frame.width
                height = frame.height
                # I pixel sono bytes — converti in uint16
                raw = bytes(frame.image)
                import struct
                n = len(raw) // 2
                chunk_pixels = list(struct.unpack(f"<{n}H", raw))
                pixels.extend(chunk_pixels)
            if not pixels:
                return _err("Nessun pixel ricevuto")
            return json.dumps({
                "success": True,
                "width":   width,
                "height":  height,
                "pixels":  pixels
            })
    except Exception as e:
        return _err(e)


def acquire_background(device_id: str) -> str:
    """Acquisisce il background."""
    _check()
    try:
        with _ch() as ch:
            stub = Acquisition_pb2_grpc.AcquisitionServiceStub(ch)
            resp = stub.AcquireBackground(
                Acquisition_pb2.AcquireBackgroundRequest(deviceIdentifier=device_id))
            return json.dumps({
                "success": resp.successful,
                "message": "Background acquisito" if resp.successful else "Background fallito"
            })
    except Exception as e:
        return _err(e)


def acquire_shading(device_id: str) -> str:
    """Acquisisce lo shading."""
    _check()
    try:
        with _ch() as ch:
            stub = Acquisition_pb2_grpc.AcquisitionServiceStub(ch)
            resp = stub.AcquireShading(
                Acquisition_pb2.AcquireShadingRequest(deviceIdentifier=device_id))
            return json.dumps({
                "success": resp.successful,
                "message": "Shading acquisito" if resp.successful else "Shading fallito"
            })
    except Exception as e:
        return _err(e)


def set_correction(device_id: str, use_background: bool = True,
                   use_shading: bool = True) -> str:
    """Imposta le correzioni (background/shading)."""
    _check()
    try:
        with _ch() as ch:
            stub = Acquisition_pb2_grpc.AcquisitionServiceStub(ch)
            resp = stub.ChangeAcquisitionCorrection(
                Acquisition_pb2.ChangeAcquisitionCorrectionRequest(
                    deviceIdentifier=device_id,
                    useBackgroundCorrection=use_background,
                    useShadingCorrection=use_shading))
            return json.dumps({
                "success": resp.successful,
                "message": "Correzione impostata" if resp.successful else "Set correction fallito"
            })
    except Exception as e:
        return _err(e)


def delete_background(device_id: str) -> str:
    """Elimina il background acquisito."""
    _check()
    try:
        with _ch() as ch:
            stub = Acquisition_pb2_grpc.AcquisitionServiceStub(ch)
            resp = stub.DeleteBackground(
                Acquisition_pb2.DeleteBackgroundRequest(deviceIdentifier=device_id))
            return json.dumps({
                "success": resp.successful,
                "message": "Background eliminato" if resp.successful else "Delete background fallito"
            })
    except Exception as e:
        return _err(e)


def delete_shading(device_id: str) -> str:
    """Elimina lo shading acquisito."""
    _check()
    try:
        with _ch() as ch:
            stub = Acquisition_pb2_grpc.AcquisitionServiceStub(ch)
            resp = stub.DeleteShading(
                Acquisition_pb2.DeleteShadingRequest(deviceIdentifier=device_id))
            return json.dumps({
                "success": resp.successful,
                "message": "Shading eliminato" if resp.successful else "Delete shading fallito"
            })
    except Exception as e:
        return _err(e)
