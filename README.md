# F40 IOC — EPICS Integration for Hamamatsu F40 Flat Panel Detector

Integration of the Hamamatsu F40 flat panel X-ray detector into an EPICS control system via TOKUPIC gRPC remote interface.

## Architecture

```
F40 Detector (USB-C)
        │
        ▼
TOKUPIC 1.7.1 (Windows 10 Pro, 192.168.149.110, gRPC :9999)
        │
        ▼
Python HTTP Bridge Server (:8088)   ← f40_http_server.py + f40_wrapper.py
        │
        ▼
EPICS Device Support (devF40.c, libcurl)
        │
        ▼
SNL Sequencer (sncf40IOC.stt)
        │
        ▼
Channel Access (CA) → Scan Sequencer / User
        │
        ▼ (SFTP, paramiko)
Linux Storage (/home/xlabsrv2/temp/data/<session>/)
    ├── <session>.hdr     ← ASCII header (once per session)
    ├── proj_000001.dat   ← raw uint16 little-endian
    ├── proj_000002.dat
    └── ...
```

## Known Limitations and Workarounds

### TOKUPIC gRPC Stability

**Issue**: TOKUPIC 1.7.1 becomes unresponsive after a variable number of consecutive gRPC `Snap` calls (typically 10–30), returning `StatusCode.DEADLINE_EXCEEDED`. This occurs even using the official Hamamatsu sample scripts, and is therefore considered a bug in TOKUPIC's internal gRPC session management.

**Workaround implemented**: The Python HTTP bridge server monitors every `Snap` RPC call. On `DEADLINE_EXCEEDED`:
1. TOKUPIC is automatically killed (`taskkill /F /IM TokuPic.exe`)
2. TOKUPIC is restarted (`TokuPic.exe --p 9999`)
3. The server waits for TOKUPIC to become ready (~30s)
4. The `Snap` is automatically retried
5. The EPICS sequencer transparently receives the acquisition result

This recovery is fully automatic and transparent to the scan sequencer. Recovery time is approximately 50 seconds.

> ⚠️ **Note for Hamamatsu support**: The same crash is reproducible with the official `snap.py` sample included in TokupicRemote 1.7.1. The issue appears to be in TOKUPIC's internal handling of consecutive gRPC connections, not in the client code.

---

## Repository Structure

```
f40IOC/
├── README.md
├── linux/                        # EPICS IOC (Linux, xlabsrv2)
│   ├── f40App/
│   │   ├── src/
│   │   │   ├── devF40.c          # EPICS device support (libcurl HTTP client)
│   │   │   ├── devF40.dbd        # Device support registration
│   │   │   ├── sncf40IOC.stt     # SNL sequencer state machine
│   │   │   ├── sncProgram.st     # SNL entry point
│   │   │   ├── sncf40IOC.dbd     # SNL registrar
│   │   │   └── Makefile
│   │   └── Db/
│   │       └── f40.db            # EPICS database
│   ├── iocBoot/
│   │   └── iocf40/
│   │       └── st.cmd            # IOC startup script
│   └── configure/
│       └── RELEASE               # EPICS module paths
└── windows/                      # Python bridge server (Windows 10)
    │                             # Deploy to: C:\Software\TokupicRemote\
    ├── Protos/                   # Hamamatsu gRPC proto files (original)
    │   ├── Acquisition.proto
    │   ├── Application.proto
    │   ├── Common.proto
    │   └── Devices.proto
    └── Python/                   # Python bridge server
        ├── f40_http_server.py    # HTTP/1.0 REST bridge server
        ├── f40_wrapper.py        # gRPC wrapper (grpcio classic stubs)
        ├── f40_file_transfer.py  # Pixel reader + SFTP transfer
        └── setup_f40.bat         # Creates venv and generates betterproto stubs
```

> **Note**: `venv/` and generated stubs (`tokupic/`, `*_pb2.py`) are excluded from the repository. Run `setup_f40.bat` to recreate them on a new machine.

---

## Installation

### Prerequisites

| Component | Version | Notes |
|-----------|---------|-------|
| EPICS Base | 7.0.8.2 | Linux x86_64 |
| synApps | 6.3 | seq (SNCSEQ) required |
| TOKUPIC | 1.7.1 | Windows 10 Pro 64-bit |
| Python | 3.12 | Windows venv |
| grpcio | 1.85.4 | gRPC client |
| paramiko | 5.1.0 | SFTP transfer |

---

### Part 1 — Windows (Python HTTP Bridge)

#### 1.1 Deploy files

Copy the repository `windows/` folder contents to `C:\Software\TokupicRemote\`:

```
C:\Software\TokupicRemote\
├── Protos\         ← from windows/Protos/
└── Python\         ← from windows/Python/
```

#### 1.2 Install Python environment and generate stubs

Run `setup_f40.bat` from `C:\Software\TokupicRemote\Python\`:

```bat
cd C:\Software\TokupicRemote\Python
setup_f40.bat
```

This script:
1. Creates a Python virtual environment (`venv\`)
2. Installs all required packages (`grpcio`, `grpcio-tools`, `paramiko`, `betterproto`, `grpclib`)
3. Generates the classic grpcio stubs (`*_pb2.py`) from the Hamamatsu proto files
4. Generates the betterproto stubs (`tokupic\`) from the Hamamatsu proto files

Or manually:

```bat
cd C:\Software\TokupicRemote\Python
python -m venv venv
venv\Scripts\pip install --upgrade pip
venv\Scripts\pip install grpcio grpcio-tools paramiko
venv\Scripts\pip install "betterproto[compiler]==2.0.0b7"
venv\Scripts\pip install grpclib

REM Generate classic grpcio stubs
venv\Scripts\python -m grpc_tools.protoc -I..\Protos\ --python_out=. --grpc_python_out=. ..\Protos\Acquisition.proto ..\Protos\Application.proto ..\Protos\Common.proto ..\Protos\Devices.proto

REM Generate betterproto stubs
set PATH=%PATH%;C:\Software\TokupicRemote\Python\venv\Scripts
venv\Scripts\python -m grpc_tools.protoc -I..\Protos\ --python_betterproto_out=tokupic2 ..\Protos\Acquisition.proto ..\Protos\Application.proto ..\Protos\Common.proto ..\Protos\Devices.proto
xcopy /E /I tokupic2\tokupic tokupic
rmdir /S /Q tokupic2
```

#### 1.3 Configure SSH key for SFTP

The file transfer module uses SFTP with key authentication to copy `.dat` files to the Linux storage server.

```bat
mkdir %USERPROFILE%\.ssh
ssh-keygen -t ed25519 -f %USERPROFILE%\.ssh\f40_key
```

Press Enter twice (no passphrase). Then copy the public key to Linux:

```bash
# On Linux:
cat >> ~/.ssh/authorized_keys << 'EOF'
<paste content of C:\Users\Utente1\.ssh\f40_key.pub here>
EOF
chmod 600 ~/.ssh/authorized_keys
```

Test (should work without password prompt):

```bat
ssh -i %USERPROFILE%\.ssh\f40_key xlabsrv2@192.168.149.102 echo "SSH OK"
```

#### 1.4 Configuration

Edit `f40_http_server.py` to match your environment:

```python
TOKUPIC_HOST = "127.0.0.1"   # TOKUPIC runs on same Windows machine
TOKUPIC_PORT = 9999
HOST = "0.0.0.0"
PORT = 8088
TOKUPIC_EXE  = r"C:\Program Files\Hamamatsu\TokuPic\TokuPic.exe"
```

Edit `f40_file_transfer.py`:

```python
SFTP_HOST    = "192.168.149.102"   # Linux server IP
SFTP_PORT    = 22
SFTP_USER    = "xlabsrv2"
SFTP_KEY     = r"C:\Users\Utente1\.ssh\f40_key"
SFTP_BASEDIR = "/home/xlabsrv2/temp/data"
```

#### 1.5 Start the server

```bat
cd C:\Software\TokupicRemote\Python
venv\Scripts\python.exe f40_http_server.py
```

The server will:
1. Check if TOKUPIC is running
2. If not, start `TokuPic.exe --p 9999` automatically
3. Wait for TOKUPIC to initialize (~12s)
4. Discover the F40 device
5. Start listening on port 8088

---

### Part 2 — Linux (EPICS IOC)

#### 2.1 Prerequisites

Ensure the following are defined in `configure/RELEASE`:

```makefile
EPICS_BASE = /path/to/epics/base
SNCSEQ     = /path/to/seq
```

#### 2.2 Build

```bash
cd /home/xlabsrv2/epics/IOCs/f40
make
```

The build requires:
- `libcurl` (device support HTTP client)
- `seq` (SNL sequencer)

#### 2.3 Database

Copy `f40.db` to `db/`:

```bash
cp linux/f40App/Db/f40.db /home/xlabsrv2/epics/IOCs/f40/db/
```

#### 2.4 Start the IOC

```bash
cd /home/xlabsrv2/epics/IOCs/f40/iocBoot/iocf40
./st.cmd
```

The IOC starts the SNL sequencer with:

```
seq sncf40IOC, "user=f40_1, card=1, axis=1, server=xlabsrv2"
```

---

## EPICS PV Reference

### Acquisition control

| PV | Type | Description |
|----|------|-------------|
| `f40_1_1_1:reqstart` | bo | Set to 1 to trigger acquisition |
| `f40_1_1_1:reqabort` | bo | Set to 1 to abort waiting states |
| `f40_1_1_1:acq_status` | mbbi | 0=Idle, 1=Acquiring, 2=Done, 3=Error |
| `f40_1_1_1:ready` | bi | 1=ready for new acquisition |
| `f40_1_1_1:busy` | stringin | Acquisition in progress flag |
| `f40_1_1_1:type` | ai | Detector type (2=integrating) |

### File output

| PV | Type | Description |
|----|------|-------------|
| `f40_1_1_1:filepath` | stringout | Session folder (set by scan sequencer) |
| `f40_1_1_1:dataout` | stringout | Output filename (set by scan sequencer) |
| `f40_1_1_1:last_image_id` | stringin | Last TOKUPIC measurement identifier |

### Diagnostics

| PV | Type | Description |
|----|------|-------------|
| `f40_1_1_1:fpga_temp` | ai | FPGA temperature (°C) |
| `f40_1_1_1:board_temp` | ai | Board temperature (°C) |
| `f40_1_1_1:req_temp` | bo | Trigger temperature readback |
| `f40_1_1_1:snap_status` | stringin | Raw snap status from HTTP server |
| `f40_1_1_1:snap_running` | bi | 1=snap in progress |
| `f40_1_1_1:tokupic_ok` | bi | 1=TOKUPIC reachable |
| `f40_1_1_1:snl_status` | stringin | SNL sequencer status |

### Device info

| PV | Type | Description |
|----|------|-------------|
| `f40_1:model` | stringin | Detector model |
| `f40_1:serial` | stringin | Serial number |
| `f40_1:device_id` | stringin | TOKUPIC device identifier |

---

## Output Data Format

Each acquisition produces:

### `.dat` file — raw image data

- Format: raw binary, uint16, little-endian
- Size: `width × height × 2` bytes (e.g. 2758 × 3708 × 2 = ~20 MB for F40)
- No header

### `.hdr` file — session metadata (written once per session)

```
detector=F40
device_id=Chain_4253280470
width=2758
height=3708
dtype=uint16
byteorder=little
integration_time=300
gain_mode=LowGain
binning_mode=Binning1x1
date=2026-11-27
time=14:38:36
```

### Reading in Python

```python
import numpy as np
with open('proj_000001.dat', 'rb') as f:
    data = np.frombuffer(f.read(), dtype='<u2').reshape(3708, 2758)
```

### Reading in MATLAB

```matlab
fid = fopen('proj_000001.dat', 'rb');
data = fread(fid, [2758 3708], 'uint16', 0, 'l')';
fclose(fid);
```

---

## Scan Sequencer Integration

The F40 IOC is designed to work with the vitruvio scan sequencer. The scan sequencer expects the following PVs on each detector (mapped via `detector_command` waveform):

| Index | Command | F40 PV | Notes |
|-------|---------|--------|-------|
| 0 | reqstart | `f40_1_1_1:reqstart` | Trigger acquisition |
| 1 | reqdata | `f40_1_1_1:reqdata` | Unused (placeholder) |
| 2 | data | `f40_1_1_1:data` | Unused (placeholder) |
| 3 | reqready | `f40_1_1_1:reqready` | Unused (placeholder) |
| 4 | ready | `f40_1_1_1:ready` | 1=ready for new acquisition |
| 5 | type | `f40_1_1_1:type` | Fixed value 2 (integrating detector) |
| 6 | busy | `f40_1_1_1:busy` | Acquisition busy flag |
| 7 | dataout | `f40_1_1_1:dataout` | Output filename (set by scan) |
| 8 | filepath | `f40_1_1_1:filepath` | Session path (set by scan) |

---

## HTTP Server API Reference

The Python HTTP bridge server exposes the following endpoints:

### GET endpoints

| Endpoint | Response | Description |
|----------|----------|-------------|
| `/ping` | JSON | TOKUPIC reachability check |
| `/snap/status` | text | `running` or `done:Measurement_X_...` |
| `/diag/snap_running` | text | `0` or `1` |
| `/diag/tokupic_ok` | text | `0` or `1` |
| `/diag/version` | text | Server version |
| `/diag/uptime` | text | Server uptime (seconds) |
| `/diag/last_image` | text | Last image identifier |
| `/diag/errors` | text | Error count |
| `/ready/any` | JSON | F40 ready status |
| `/property/<name>` | JSON | Device property value |
| `/properties` | JSON | All device properties |
| `/measurements` | JSON | List of measurements in TOKUPIC |
| `/device` | JSON | Device info |

### POST endpoints

| Endpoint | Description |
|----------|-------------|
| `/snap` | Trigger async acquisition |
| `/remove/last` | Remove last measurement from TOKUPIC |
| `/transfer` | Queue file transfer to Linux (body: `{filepath, dataout}`) |
| `/restart_tokupic` | Force TOKUPIC restart |
| `/reset_channel` | Reset gRPC channel |
| `/background` | Acquire background |
| `/shading` | Acquire shading |
| `/correction` | Apply correction |

---

## Troubleshooting

### TOKUPIC not starting

Check that `TokuPic.exe` is at the configured path and that the gRPC port (9999) is not blocked by the firewall.

### SFTP transfer failing

Verify the SSH key is correctly installed:
```bat
ssh -i %USERPROFILE%\.ssh\f40_key xlabsrv2@192.168.149.102 echo OK
```

### IOC cannot connect to HTTP server

Verify the Windows firewall allows inbound connections on port 8088, and that the server IP (`192.168.149.110`) is reachable from Linux:
```bash
curl http://192.168.149.110:8088/ping
```

### Acquisition stuck in `waiting snap done`

TOKUPIC may have crashed. The server will automatically restart it. Wait ~50 seconds for recovery, or trigger a manual restart:
```bash
curl -X POST http://192.168.149.110:8088/restart_tokupic
```

---

## Authors

- EPICS IOC and Python bridge: xlabf team
- F40 detector and TOKUPIC: Fairchild Imaging / Hamamatsu Photonics Deutschland GmbH

## License

Internal use only.
