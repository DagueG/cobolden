/* Runs one COBOL program on one test case under GnuCOBOL.
 *
 *     driver PROGRAM CASEDIR        (the current directory holds the files)
 *
 * CASEDIR/arg.N       argument N, passed BY REFERENCE; written back as argout.N
 * CASEDIR/faults      "FILE VERB COUNT STATUS" lines: that operation fails
 * CASEDIR/reply.NAME.N.K   what argument K holds after the N-th call of the stub NAME
 * CASEDIR/ending      written by the abend routines
 *
 * File operations reach cobtest_fh because programs are compiled with
 * -fcallfh=cobtest_fh.
 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>
#include <gmp.h>
#include <libcob.h>

#define MAX_ARGS 32
#define MAX_FAULTS 256
#define MAX_COUNTS 1024

static char dir[4096];
static unsigned char *arg[MAX_ARGS];
static size_t arg_size[MAX_ARGS];
static int args;

static struct { char file[256], verb[12], status[3]; int count; } fault[MAX_FAULTS];
static int faults;
static struct { char key[272]; int count; } counts[MAX_COUNTS];
static int counted;

/* The clock of a test stands still: COBTEST_TIME is in seconds since 1970. */
int clock_gettime(clockid_t id, struct timespec *t)
{
    const char *fixed = getenv("COBTEST_TIME");
    (void)id;
    t->tv_sec = fixed ? atol(fixed) : 0;
    t->tv_nsec = 0;
    return 0;
}

time_t time(time_t *t)
{
    const char *fixed = getenv("COBTEST_TIME");
    time_t now = fixed ? atol(fixed) : 0;
    if (t) *t = now;
    return now;
}

static int count_of(const char *key)
{
    int i;
    for (i = 0; i < counted; i++)
        if (!strcmp(counts[i].key, key))
            return ++counts[i].count;
    if (counted < MAX_COUNTS) {
        snprintf(counts[counted].key, sizeof counts[counted].key, "%s", key);
        counts[counted++].count = 1;
    }
    return 1;
}

static unsigned char *slurp(const char *name, size_t *size)
{
    char path[4600];
    unsigned char *data;
    long n;
    FILE *f;
    snprintf(path, sizeof path, "%s/%s", dir, name);
    if (!(f = fopen(path, "rb")))
        return NULL;
    fseek(f, 0, SEEK_END);
    n = ftell(f);
    rewind(f);
    data = calloc(1, (size_t)n + 4096);
    *size = fread(data, 1, (size_t)n, f);
    fclose(f);
    return data;
}

static void save(const char *name, const void *data, size_t size)
{
    char path[4600];
    FILE *f;
    snprintf(path, sizeof path, "%s/%s", dir, name);
    if ((f = fopen(path, "wb"))) {
        fwrite(data, 1, size, f);
        fclose(f);
    }
}

static void save_args(void)
{
    char name[32];
    int i;
    for (i = 0; i < args; i++) {
        snprintf(name, sizeof name, "argout.%d", i);
        save(name, arg[i], arg_size[i]);
    }
}

static const char *verb_of(unsigned op)
{
    if (op <= 0x08) return "OPEN";
    if (op >= 0x80 && op <= 0x86) return "CLOSE";
    if ((op >= 0xE1 && op <= 0xE6) || op == 0xF3) return "WRITE";
    if (op == 0xF4) return "REWRITE";
    if (op == 0xF7) return "DELETE";
    if ((op >= 0xE8 && op <= 0xED) || op == 0xFE || op == 0xFF) return "START";
    return "READ";
}

int cobtest_fh(unsigned char *opcode, FCD3 *fcd)
{
    char file[256], key[272];
    const char *verb = verb_of(opcode[1]);
    int i, n = LDCOMPX2(fcd->fnameLen);
    const char *name = fcd->fnamePtr, *slash;
    if (n > 255) n = 255;
    memcpy(file, name, (size_t)n);
    while (n > 0 && (file[n - 1] == ' ' || file[n - 1] == 0)) n--;
    file[n] = 0;
    if ((slash = strrchr(file, '/'))) memmove(file, slash + 1, strlen(slash));
    snprintf(key, sizeof key, "%s %s", file, verb);
    n = count_of(key);
    for (i = 0; i < faults; i++)
        if (fault[i].count == n && !strcmp(fault[i].verb, verb) && !strcmp(fault[i].file, file)) {
            memcpy(fcd->fileStatus, fault[i].status, 2);
            return 0;
        }
    return EXTFH(opcode, fcd);
}

static void abend(int code)
{
    char text[32];
    int n = snprintf(text, sizeof text, "abend %d", code);
    save("ending", text, (size_t)n);
    cob_stop_run(code & 0xFF ? code & 0xFF : 1);
}

static int big_endian(const unsigned char *p)
{
    return (int)((unsigned)p[0] << 24 | (unsigned)p[1] << 16 | (unsigned)p[2] << 8 | p[3]);
}

int CEE3ABD(unsigned char *code, unsigned char *cleanup) { (void)cleanup; abend(code ? big_endian(code) : 0); return 0; }
int ILBOABN0(unsigned char *code) { abend(code ? (code[0] << 8 | code[1]) : 0); return 0; }
int MVSWAIT(unsigned char *t) { (void)t; return 0; }
int ILBOWAT0(unsigned char *t) { (void)t; return 0; }

/* Programs that are called but not provided. STUBS is made by runner.py. */
static int stub(const char *name, int count, unsigned char **p)
{
    char key[272], file[320];
    int k, n;
    snprintf(key, sizeof key, "stub %s", name);
    n = count_of(key);
    for (k = 0; k < count; k++) {
        size_t size;
        unsigned char *data;
        snprintf(file, sizeof file, "reply.%s.%d.%d", name, n, k);
        if (p[k] && (data = slurp(file, &size))) {
            memcpy(p[k], data, size);
            free(data);
        }
    }
    return 0;
}

#define STUB(NAME, ID)                                                                                        \
    int ID(unsigned char *a, unsigned char *b, unsigned char *c, unsigned char *d, unsigned char *e,          \
           unsigned char *f, unsigned char *g, unsigned char *h)                                             \
    {                                                                                                         \
        unsigned char *p[8] = {a, b, c, d, e, f, g, h};                                                       \
        int n = cob_get_global_ptr()->cob_call_params;                                                        \
        return stub(NAME, n > 8 ? 8 : n, p);                                                                  \
    }
#include "stubs.h"

int main(int argc, char **argv)
{
    char name[64];
    FILE *f;
    int code;
    if (argc != 3) return 2;
    snprintf(dir, sizeof dir, "%s", argv[2]);
    while (args < MAX_ARGS) {
        snprintf(name, sizeof name, "arg.%d", args);
        if (!(arg[args] = slurp(name, &arg_size[args]))) break;
        args++;
    }
    snprintf(name, sizeof name, "%s", argv[1]);
    {
        char path[4600];
        snprintf(path, sizeof path, "%s/faults", dir);
        if ((f = fopen(path, "r"))) {
            while (faults < MAX_FAULTS && fscanf(f, "%255s %11s %d %2s", fault[faults].file, fault[faults].verb,
                                                 &fault[faults].count, fault[faults].status) == 4)
                faults++;
            fclose(f);
        }
    }
    atexit(save_args);
    cob_init(1, argv);
    code = cob_call(name, args, (void **)arg);
    cob_stop_run(code);
}
