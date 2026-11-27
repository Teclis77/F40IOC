/*
 * devF40.c
 * ========
 * EPICS Device Support for F40 detector via HTTP (libcurl).
 * Replaces StreamDevice for all F40 PV communication.
 *
 * Author: D. Hampai - M. Montis
 * Ref 1.0; 2026-11-26
 *
 * Supported record types:
 *   ai, ao, bi, bo, stringin, stringout
 *
 * INP/OUT field format:
 *   @F40 <endpoint> [param]
 *
 * Examples:
 *   field(DTYP, "F40")
 *   field(INP,  "@F40 /diag/version")
 *   field(INP,  "@F40 /property/IntegrationTime value")
 *   field(OUT,  "@F40 POST /snap")
 *   field(OUT,  "@F40 POST /property/IntegrationTime value")
 */

#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <errno.h>

#include <epicsStdlib.h>
#include <epicsString.h>
#include <epicsMutex.h>
#include <epicsThread.h>
#include <errlog.h>
#include <alarm.h>
#include <dbDefs.h>
#include <dbAccess.h>
#include <recGbl.h>
#include <recSup.h>
#include <devSup.h>
#include <aiRecord.h>
#include <aoRecord.h>
#include <biRecord.h>
#include <boRecord.h>
#include <stringinRecord.h>
#include <stringoutRecord.h>
#include <menuFtype.h>
#include <epicsExport.h>

#include <curl/curl.h>

/* ---------------------------------------------------------------------------
 * Configuration
 * --------------------------------------------------------------------------*/
#define F40_SERVER_HOST  "192.168.149.110"
#define F40_SERVER_PORT  8088
#define F40_TIMEOUT_SEC  15L
#define F40_MAX_RESP     4096

/* ---------------------------------------------------------------------------
 * Private data attached to each record
 * --------------------------------------------------------------------------*/
typedef struct {
    char   method[8];     /* "GET" or "POST" */
    char   endpoint[128]; /* e.g. "/property/IntegrationTime" */
    char   json_key[64];  /* key to extract from JSON response, e.g. "value" */
    char   url[256];      /* full URL */
} F40Pvt;

/* ---------------------------------------------------------------------------
 * HTTP response buffer
 * --------------------------------------------------------------------------*/
typedef struct {
    char  *data;
    size_t len;
} RespBuf;

static size_t write_cb(void *ptr, size_t size, size_t nmemb, void *userp)
{
    RespBuf *buf = (RespBuf *)userp;
    size_t   add = size * nmemb;
    if (buf->len + add >= F40_MAX_RESP - 1) add = F40_MAX_RESP - 1 - buf->len;
    memcpy(buf->data + buf->len, ptr, add);
    buf->len += add;
    buf->data[buf->len] = '\0';
    return size * nmemb;
}

/* ---------------------------------------------------------------------------
 * Core HTTP call
 * Returns 0 on success, fills resp_out (caller provides F40_MAX_RESP buf)
 * --------------------------------------------------------------------------*/
static int f40_http(const char *method, const char *url,
                    const char *post_body,
                    char *resp_out)
{
    CURL     *curl;
    CURLcode  res;
    RespBuf   buf;
    char      rbuf[F40_MAX_RESP];
    int       rc = -1;

    buf.data = rbuf;
    buf.len  = 0;
    rbuf[0]  = '\0';

    curl = curl_easy_init();
    if (!curl) return -1;

    curl_easy_setopt(curl, CURLOPT_URL,            url);
    curl_easy_setopt(curl, CURLOPT_TIMEOUT,        F40_TIMEOUT_SEC);
    curl_easy_setopt(curl, CURLOPT_CONNECTTIMEOUT, 5L);
    curl_easy_setopt(curl, CURLOPT_WRITEFUNCTION,  write_cb);
    curl_easy_setopt(curl, CURLOPT_WRITEDATA,      &buf);
    curl_easy_setopt(curl, CURLOPT_HTTP_VERSION,   CURL_HTTP_VERSION_1_0);

    if (strcmp(method, "POST") == 0) {
        curl_easy_setopt(curl, CURLOPT_POST, 1L);
        if (post_body && strlen(post_body) > 0) {
            struct curl_slist *hdrs = NULL;
            hdrs = curl_slist_append(hdrs, "Content-Type: application/json");
            curl_easy_setopt(curl, CURLOPT_HTTPHEADER,   hdrs);
            curl_easy_setopt(curl, CURLOPT_POSTFIELDS,   post_body);
            curl_easy_setopt(curl, CURLOPT_POSTFIELDSIZE,
                             (long)strlen(post_body));
            res = curl_easy_perform(curl);
            curl_slist_free_all(hdrs);
        } else {
            curl_easy_setopt(curl, CURLOPT_POSTFIELDS,    "");
            curl_easy_setopt(curl, CURLOPT_POSTFIELDSIZE, 0L);
            res = curl_easy_perform(curl);
        }
    } else {
        res = curl_easy_perform(curl);
    }

    if (res == CURLE_OK) {
        strncpy(resp_out, rbuf, F40_MAX_RESP - 1);
        resp_out[F40_MAX_RESP - 1] = '\0';
        rc = 0;
    } else {
        errlogPrintf("devF40: curl error: %s\n", curl_easy_strerror(res));
    }

    curl_easy_cleanup(curl);
    return rc;
}

/* ---------------------------------------------------------------------------
 * JSON value extractor
 * Finds "key": "value" or "key": number in a flat JSON string.
 * Returns 0 on success.
 * --------------------------------------------------------------------------*/
static int json_get_string(const char *json, const char *key,
                           char *out, size_t outsz)
{
    char   pattern[128];
    const char *p;
    size_t i;

    /* Try "key": "value" */
    snprintf(pattern, sizeof(pattern), "\"%s\": \"", key);
    p = strstr(json, pattern);
    if (p) {
        p += strlen(pattern);
        for (i = 0; i < outsz - 1 && p[i] && p[i] != '"'; i++)
            out[i] = p[i];
        out[i] = '\0';
        return 0;
    }

    /* Try "key": value (number/bool without quotes) */
    snprintf(pattern, sizeof(pattern), "\"%s\": ", key);
    p = strstr(json, pattern);
    if (p) {
        p += strlen(pattern);
        for (i = 0; i < outsz - 1 && p[i] && p[i] != ',' && p[i] != '}'; i++)
            out[i] = p[i];
        out[i] = '\0';
        return 0;
    }

    return -1;
}

static int json_get_double(const char *json, const char *key, double *out)
{
    char buf[64];
    if (json_get_string(json, key, buf, sizeof(buf)) != 0) return -1;
    *out = atof(buf);
    return 0;
}

static int json_get_bool(const char *json, const char *key, int *out)
{
    char buf[16];
    if (json_get_string(json, key, buf, sizeof(buf)) != 0) return -1;
    *out = (strcmp(buf, "true") == 0 || strcmp(buf, "1") == 0) ? 1 : 0;
    return 0;
}

/* ---------------------------------------------------------------------------
 * Parse INP/OUT string: "@F40 [METHOD] endpoint [json_key]"
 * --------------------------------------------------------------------------*/
static F40Pvt *f40_parse_link(const char *link_str)
{
    F40Pvt *pvt;
    char    tmp[256];
    char   *tok;

    if (!link_str) return NULL;

    /* EPICS strips the leading '@' from INST_IO links */
    if (strncmp(link_str, "@F40 ", 5) == 0)
        link_str += 5;
    else if (strncmp(link_str, "F40 ", 4) == 0)
        link_str += 4;
    else
        return NULL;

    pvt = (F40Pvt *)calloc(1, sizeof(F40Pvt));
    if (!pvt) return NULL;

    strncpy(tmp, link_str, sizeof(tmp) - 1);

    /* Check if first token is a method */
    tok = strtok(tmp, " ");
    if (!tok) { free(pvt); return NULL; }

    if (strcmp(tok, "POST") == 0 || strcmp(tok, "GET") == 0) {
        strncpy(pvt->method, tok, sizeof(pvt->method) - 1);
        tok = strtok(NULL, " ");
        if (!tok) { free(pvt); return NULL; }
        strncpy(pvt->endpoint, tok, sizeof(pvt->endpoint) - 1);
    } else {
        /* Default GET */
        strncpy(pvt->method,   "GET",  sizeof(pvt->method) - 1);
        strncpy(pvt->endpoint, tok,    sizeof(pvt->endpoint) - 1);
    }

    /* Optional JSON key */
    tok = strtok(NULL, " ");
    if (tok) strncpy(pvt->json_key, tok, sizeof(pvt->json_key) - 1);

    snprintf(pvt->url, sizeof(pvt->url), "http://%s:%d%s",
             F40_SERVER_HOST, F40_SERVER_PORT, pvt->endpoint);

    return pvt;
}

/* ===========================================================================
 * ai record — reads a float value
 * INP: @F40 /property/IntegrationTime value
 * INP: @F40 /diag/requests              (plain number, no key)
 * =========================================================================*/
static long ai_init(aiRecord *prec)
{
    F40Pvt *pvt = f40_parse_link(prec->inp.value.instio.string);
    if (!pvt) {
        errlogPrintf("devF40 ai_init: bad link '%s'\n",
                     prec->inp.value.instio.string);
        return -1;
    }
    prec->dpvt = pvt;
    return 0;
}

static long ai_read(aiRecord *prec)
{
    F40Pvt *pvt = (F40Pvt *)prec->dpvt;
    char    resp[F40_MAX_RESP];
    double  val;

    if (!pvt) { recGblSetSevr(prec, READ_ALARM, INVALID_ALARM); return -1; }

    if (f40_http(pvt->method, pvt->url, NULL, resp) != 0) {
        recGblSetSevr(prec, READ_ALARM, INVALID_ALARM);
        return -1;
    }

    if (strlen(pvt->json_key) > 0) {
        if (json_get_double(resp, pvt->json_key, &val) != 0) {
            recGblSetSevr(prec, READ_ALARM, INVALID_ALARM);
            return -1;
        }
    } else {
        /* Plain numeric response (e.g. /diag/requests) */
        val = atof(resp);
    }

    prec->val  = val;
    prec->udf  = 0;
    return 2; /* don't convert */
}

/* ===========================================================================
 * ao record — writes a float value
 * OUT: @F40 POST /property/IntegrationTime value
 * =========================================================================*/
static long ao_init(aoRecord *prec)
{
    F40Pvt *pvt = f40_parse_link(prec->out.value.instio.string);
    if (!pvt) {
        errlogPrintf("devF40 ao_init: bad link '%s'\n",
                     prec->out.value.instio.string);
        return -1;
    }
    /* Default POST for ao */
    if (strcmp(pvt->method, "GET") == 0)
        strncpy(pvt->method, "POST", sizeof(pvt->method) - 1);
    prec->dpvt = pvt;
    return 2;
}

static long ao_write(aoRecord *prec)
{
    F40Pvt *pvt = (F40Pvt *)prec->dpvt;
    char    body[256];
    char    resp[F40_MAX_RESP];

    if (!pvt) { recGblSetSevr(prec, WRITE_ALARM, INVALID_ALARM); return -1; }

    if (strlen(pvt->json_key) > 0)
        snprintf(body, sizeof(body), "{\"%s\": \"%g\"}", pvt->json_key, prec->val);
    else
        body[0] = '\0';

    if (f40_http(pvt->method, pvt->url, body, resp) != 0) {
        recGblSetSevr(prec, WRITE_ALARM, INVALID_ALARM);
        return -1;
    }
    return 0;
}

/* ===========================================================================
 * bi record — reads a boolean (0/1 or false/true)
 * INP: @F40 /diag/tokupic_ok  (plain 0/1 response)
 * INP: @F40 /ready/any ready  (JSON key)
 * =========================================================================*/
static long bi_init(biRecord *prec)
{
    F40Pvt *pvt = f40_parse_link(prec->inp.value.instio.string);
    if (!pvt) {
        errlogPrintf("devF40 bi_init: bad link '%s'\n",
                     prec->inp.value.instio.string);
        return -1;
    }
    prec->dpvt = pvt;
    return 0;
}

static long bi_read(biRecord *prec)
{
    F40Pvt *pvt = (F40Pvt *)prec->dpvt;
    char    resp[F40_MAX_RESP];
    int     val = 0;

    if (!pvt) { recGblSetSevr(prec, READ_ALARM, INVALID_ALARM); return -1; }

    if (f40_http(pvt->method, pvt->url, NULL, resp) != 0) {
        recGblSetSevr(prec, READ_ALARM, INVALID_ALARM);
        return -1;
    }

    if (strlen(pvt->json_key) > 0) {
        json_get_bool(resp, pvt->json_key, &val);
    } else {
        val = (resp[0] == '1') ? 1 : 0;
    }

    prec->rval = val;
    prec->udf  = 0;
    return 0;
}

/* ===========================================================================
 * bo record — sends a command (POST with no body or with value)
 * OUT: @F40 POST /snap
 * OUT: @F40 POST /remove/last
 * OUT: @F40 POST /stop
 * =========================================================================*/
static long bo_init(boRecord *prec)
{
    F40Pvt *pvt = f40_parse_link(prec->out.value.instio.string);
    if (!pvt) {
        errlogPrintf("devF40 bo_init: bad link '%s'\n",
                     prec->out.value.instio.string);
        return -1;
    }
    if (strcmp(pvt->method, "GET") == 0)
        strncpy(pvt->method, "POST", sizeof(pvt->method) - 1);
    prec->dpvt = pvt;
    return 2;
}

static long bo_write(boRecord *prec)
{
    F40Pvt *pvt = (F40Pvt *)prec->dpvt;
    char    body[128];
    char    resp[F40_MAX_RESP];

    if (!pvt) { recGblSetSevr(prec, WRITE_ALARM, INVALID_ALARM); return -1; }

    /* Only send if VAL=1 (avoid spurious calls on VAL=0) */
    if (prec->val == 0) return 0;

    if (strlen(pvt->json_key) > 0)
        snprintf(body, sizeof(body), "{\"%s\": \"%d\"}", pvt->json_key, prec->val);
    else
        body[0] = '\0';

    if (f40_http(pvt->method, pvt->url, body, resp) != 0) {
        recGblSetSevr(prec, WRITE_ALARM, INVALID_ALARM);
        return -1;
    }
    return 0;
}

/* ===========================================================================
 * stringin — reads a string value
 * INP: @F40 /diag/version          (plain text response)
 * INP: @F40 /diag/last_image       (plain text)
 * INP: @F40 /property/GainMode value  (JSON key)
 * INP: @F40 /device/model          (plain text)
 * =========================================================================*/
static long si_init(stringinRecord *prec)
{
    F40Pvt *pvt = f40_parse_link(prec->inp.value.instio.string);
    if (!pvt) {
        errlogPrintf("devF40 si_init: bad link '%s'\n",
                     prec->inp.value.instio.string);
        return -1;
    }
    prec->dpvt = pvt;
    return 0;
}

static long si_read(stringinRecord *prec)
{
    F40Pvt *pvt = (F40Pvt *)prec->dpvt;
    char    resp[F40_MAX_RESP];
    char    val[MAX_STRING_SIZE];
    size_t  i;

    if (!pvt) { recGblSetSevr(prec, READ_ALARM, INVALID_ALARM); return -1; }

    if (f40_http(pvt->method, pvt->url, NULL, resp) != 0) {
        recGblSetSevr(prec, READ_ALARM, INVALID_ALARM);
        return -1;
    }

    if (strlen(pvt->json_key) > 0) {
        if (json_get_string(resp, pvt->json_key, val, sizeof(val)) != 0) {
            recGblSetSevr(prec, READ_ALARM, INVALID_ALARM);
            return -1;
        }
    } else {
        /* Plain text response — strip trailing whitespace/newline */
        strncpy(val, resp, sizeof(val) - 1);
        val[sizeof(val) - 1] = '\0';
        for (i = strlen(val); i > 0 && (val[i-1] == '\n' || val[i-1] == '\r'
                                        || val[i-1] == ' '); i--)
            val[i-1] = '\0';
    }

    strncpy(prec->val, val, MAX_STRING_SIZE - 1);
    prec->val[MAX_STRING_SIZE - 1] = '\0';
    prec->udf = 0;
    return 0;
}

/* ===========================================================================
 * stringout — writes a string value
 * OUT: @F40 POST /save file_path
 * =========================================================================*/
static long so_init(stringoutRecord *prec)
{
    F40Pvt *pvt = f40_parse_link(prec->out.value.instio.string);
    if (!pvt) {
        errlogPrintf("devF40 so_init: bad link '%s'\n",
                     prec->out.value.instio.string);
        return -1;
    }
    if (strcmp(pvt->method, "GET") == 0)
        strncpy(pvt->method, "POST", sizeof(pvt->method) - 1);
    prec->dpvt = pvt;
    return 0;
}

static long so_write(stringoutRecord *prec)
{
    F40Pvt *pvt = (F40Pvt *)prec->dpvt;
    char    body[512];
    char    resp[F40_MAX_RESP];

    if (!pvt) { recGblSetSevr(prec, WRITE_ALARM, INVALID_ALARM); return -1; }

    if (strlen(pvt->json_key) > 0)
        snprintf(body, sizeof(body), "{\"%s\": \"%s\"}", pvt->json_key, prec->val);
    else
        body[0] = '\0';

    if (f40_http(pvt->method, pvt->url, body, resp) != 0) {
        recGblSetSevr(prec, WRITE_ALARM, INVALID_ALARM);
        return -1;
    }
    return 0;
}

/* ===========================================================================
 * Device Support Tables
 * =========================================================================*/
typedef struct {
    long      number;
    DEVSUPFUN report;
    DEVSUPFUN init;
    DEVSUPFUN init_record;
    DEVSUPFUN get_ioint_info;
    DEVSUPFUN read_write;
    DEVSUPFUN special_linconv;
} dset6;

static dset6 devAiF40 = {
    6, NULL, NULL, (DEVSUPFUN)ai_init, NULL,
    (DEVSUPFUN)ai_read, NULL
};
epicsExportAddress(dset, devAiF40);

static dset6 devAoF40 = {
    6, NULL, NULL, (DEVSUPFUN)ao_init, NULL,
    (DEVSUPFUN)ao_write, NULL
};
epicsExportAddress(dset, devAoF40);

typedef struct {
    long      number;
    DEVSUPFUN report;
    DEVSUPFUN init;
    DEVSUPFUN init_record;
    DEVSUPFUN get_ioint_info;
    DEVSUPFUN read_write;
} dset5;

static dset5 devBiF40 = {
    5, NULL, NULL, (DEVSUPFUN)bi_init, NULL, (DEVSUPFUN)bi_read
};
epicsExportAddress(dset, devBiF40);

static dset5 devBoF40 = {
    5, NULL, NULL, (DEVSUPFUN)bo_init, NULL, (DEVSUPFUN)bo_write
};
epicsExportAddress(dset, devBoF40);

static dset5 devSiF40 = {
    5, NULL, NULL, (DEVSUPFUN)si_init, NULL, (DEVSUPFUN)si_read
};
epicsExportAddress(dset, devSiF40);

static dset5 devSoF40 = {
    5, NULL, NULL, (DEVSUPFUN)so_init, NULL, (DEVSUPFUN)so_write
};
epicsExportAddress(dset, devSoF40);
