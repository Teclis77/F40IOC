#!../../bin/linux-x86_64/f40

#################################################
# ###                                       ### #
# ### IOC startup script for F40 detector   ### #
# ### StreamDevice → HTTP server            ### #
# ###                                       ### #
# ### author: D. Hampai - M. Montis         ### #
# ###                                       ### #
# ### Ref 1.0; 2026-11-24                   ### #
#################################################

< envPaths

cd "${TOP}"

#now via curl
#	epicsEnvSet("STREAM_PROTOCOL_PATH", "${TOP}/db")

## Register all support components
dbLoadDatabase "dbd/f40.dbd"
f40_registerRecordDeviceDriver pdbbase

## Configure TCP port to F40 HTTP server on Windows
## 192.168.149.110:8088
#
#now via curl
#	drvAsynIPPortConfigure("F40_HTTP", "192.168.149.110:8088", 0, 0, 0)

## Optional: set longer timeout for slow acquisitions
#
#now via curl
#	asynSetOption("F40_HTTP", 0, "disconnectOnReadTimeout", "Y")

## Load F40 records
dbLoadRecords("db/f40.db", "DETECTOR=f40_1, CARD=1, AXIS=1, PORT=F40_HTTP")

cd "${TOP}/iocBoot/${IOC}"
iocInit

## Show connected ports
#now via curl
#	asynReport 1

## Start F40 SNL sequencer
seq sncf40IOC, "user=f40_1, card=1, axis=1, server=xlabsrv2"
