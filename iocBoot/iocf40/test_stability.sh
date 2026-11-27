#!/bin/bash
# test_stability.sh
# Simula una presa dati con N acquisizioni e 3s di pausa tra l'una e l'altra
# Uso: ./test_stability.sh [N_snap] [pausa_secondi]

N=${1:-40}
PAUSE=${2:-3}
PV="f40_1_1_1:reqstart"
PV_STATUS="f40_1_1_1:acq_status"
SESSION="test_scan_$(date '+%Y%m%d_%H%M%S')"
FILEPATH="temp/data/${SESSION}"

echo "Session: ${SESSION}"
echo "Path   : /home/xlabsrv2/${FILEPATH}"

# Crea cartella di destinazione su Linux
mkdir -p /home/xlabsrv2/${FILEPATH}

# Setta filepath sulla IOC
caput f40_1_1_1:filepath "${FILEPATH}" > /dev/null 2>&1

echo "================================================"
echo " Test stabilità F40"
echo " Snap da fare   : $N"
echo " Pausa tra snap : ${PAUSE}s"
echo " Inizio         : $(date '+%Y-%m-%d %H:%M:%S')"
echo "================================================"

T_START=$(date +%s)
N_OK=0
N_ERR=0
N_RECOVERY=0

for i in $(seq 1 $N); do
    T_SNAP_START=$(date +%s)
    echo ""
    echo "--- Snap $i/$N --- $(date '+%H:%M:%S') ---"

    # Setta dataout (nome file proiezione)
    DATAOUT=$(printf "proj_%06d.dat" $i)
    caput f40_1_1_1:dataout "${DATAOUT}" > /dev/null 2>&1
    # Reset acq_status a Idle prima di triggerare
    caput f40_1_1_1:acq_status 0 > /dev/null 2>&1
    sleep 0.5
    # Triggera acquisizione
    caput $PV 1 > /dev/null 2>&1

    # Aspetta completamento (acq_status=2=Done o 3=Error)
    TIMEOUT=120
    ELAPSED=0
    while [ $ELAPSED -lt $TIMEOUT ]; do
        STATUS=$(caget -t $PV_STATUS 2>/dev/null)
        if [ "$STATUS" = "Done" ] || [ "$STATUS" = "2" ]; then
            break
        elif [ "$STATUS" = "Error" ] || [ "$STATUS" = "3" ]; then
            echo "  ⚠ Snap $i: ERRORE (acq_status=Error)"
            N_ERR=$((N_ERR+1))
            break
        fi
        sleep 1
        ELAPSED=$((ELAPSED+1))
    done

    T_SNAP_END=$(date +%s)
    T_SNAP=$((T_SNAP_END - T_SNAP_START))

    IMG=$(caget -t f40_1_1_1:last_image_id 2>/dev/null)
    SNAP_ST=$(caget -t $PV_STATUS 2>/dev/null)

    if [ "$STATUS" = "Done" ] || [ "$STATUS" = "2" ]; then
        N_OK=$((N_OK+1))
        echo "  ✓ Snap $i completato in ${T_SNAP}s — $IMG"
    elif [ $ELAPSED -ge $TIMEOUT ]; then
        N_ERR=$((N_ERR+1))
        echo "  ✗ Snap $i: TIMEOUT dopo ${TIMEOUT}s (status=$SNAP_ST)"
    fi

    # Pausa tra snap
    if [ $i -lt $N ]; then
        echo "  Pausa ${PAUSE}s..."
        sleep $PAUSE
    fi
done

T_END=$(date +%s)
T_TOTAL=$((T_END - T_START))

echo ""
echo "================================================"
echo " Test completato: $(date '+%Y-%m-%d %H:%M:%S')"
echo " Durata totale  : ${T_TOTAL}s ($(( T_TOTAL/60 ))m$(( T_TOTAL%60 ))s)"
echo " Snap OK        : $N_OK/$N"
echo " Snap ERR       : $N_ERR"
echo " Tempo medio    : $(( T_TOTAL/N ))s per snap"
echo "================================================"
echo ""
echo "Verifica file trasferiti in /home/xlabsrv2/${FILEPATH}:"
N_FILES=$(ls /home/xlabsrv2/${FILEPATH}/*.dat 2>/dev/null | wc -l)
echo " File .dat : $N_FILES/$N_OK"
ls /home/xlabsrv2/${FILEPATH}/ 2>/dev/null
echo "================================================"
