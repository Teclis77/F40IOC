# SPDX-FileCopyrightText: 2003 Argonne National Laboratory
#
# SPDX-License-Identifier: EPICS

TOP=../..

include $(TOP)/configure/CONFIG
#----------------------------------------
#  ADD MACRO DEFINITIONS AFTER THIS LINE
#=============================

#=============================
# Build the IOC application

PROD_IOC = f40
# f40.dbd will be created and installed
DBD += f40.dbd

# f40.dbd will be made up from these files:
f40_DBD += base.dbd
f40_DBD += devF40.dbd

# Include dbd files from all support applications:
#f40_DBD += xxx.dbd
f40_DBD += stream-base.dbd
f40_DBD += drvAsynIPPort.dbd
f40_DBD += asyn.dbd
f40_DBD += calc.dbd

# Add all the support libraries needed by this IOC
#f40_LIBS += xxx
f40_LIBS += stream
f40_LIBS += asyn
f40_LIBS += calc

# libcurl per devF40 (HTTP nativo)
f40_SYS_LIBS += curl

# f40_registerRecordDeviceDriver.cpp derives from f40.dbd
f40_SRCS += f40_registerRecordDeviceDriver.cpp
f40_SRCS += devF40.c
# Build the main IOC entry point on workstation OSs.
f40_SRCS_DEFAULT += f40Main.cpp
f40_SRCS_vxWorks += -nil-

# Add support from base/src/vxWorks if needed
#f40_OBJS_vxWorks += $(EPICS_BASE_BIN)/vxComLibrary

# To build SNL programs, SNCSEQ must be defined
# in the <top>/configure/RELEASE file
ifneq ($(SNCSEQ),)
	# Build sncf40IOC into f40
	f40_SNCFLAGS += +r
	f40_DBD      += sncf40IOC.dbd
	# A .stt sequence program is *not* pre-processed:
	f40_SRCS     += sncf40IOC.stt
	f40_LIBS     += seq pv
endif

# Link QSRV (pvAccess Server) if available
ifdef EPICS_QSRV_MAJOR_VERSION
f40_LIBS += qsrv
f40_LIBS += $(EPICS_BASE_PVA_CORE_LIBS)
f40_DBD += PVAServerRegister.dbd
f40_DBD += qsrv.dbd
endif

# Finally link to the EPICS Base libraries
f40_LIBS += $(EPICS_BASE_IOC_LIBS)

#===========================

include $(TOP)/configure/RULES
#----------------------------------------
#  ADD RULES AFTER THIS LINE

