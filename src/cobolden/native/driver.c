/* Runs one COBOL program on one test case under GnuCOBOL.
 *
 *     driver PROGRAM CASEDIR        (the current directory holds the files)
 *
 * CASEDIR/arg.N       argument N, passed BY REFERENCE; written back as argout.N
 * CASEDIR/faults      "FILE VERB COUNT STATUS" lines: that operation fails
 * CASEDIR/reply.NAME.N.K   what argument K holds after the N-th call of the stub NAME
 * CASEDIR/ending      written by the abend routines
 *
 * File operations reach cobolden_fh because programs are compiled with
 * -fcallfh=cobolden_fh.
 */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <time.h>
#include <unistd.h>
#include <gmp.h>
#include <libcob.h>

#define MAX_ARGS 32
#define MAX_AREAS 128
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

/* The clock of a test stands still: COBOLDEN_TIME is in seconds since 1970. */
int clock_gettime(clockid_t id, struct timespec *t)
{
    const char *fixed = getenv("COBOLDEN_TIME");
    (void)id;
    t->tv_sec = fixed ? atol(fixed) : 0;
    t->tv_nsec = 0;
    return 0;
}

time_t time(time_t *t)
{
    const char *fixed = getenv("COBOLDEN_TIME");
    time_t now = fixed ? atol(fixed) : 0;
    if (t) *t = now;
    return now;
}

/* Nothing is written, moved or started outside the folder of the test,
 * whatever the program does: libcob finds these before those of libc. */
static char root[4096]; /* the folder that holds CASEDIR */

static int inside(const char *path)
{
    char folder[PATH_MAX], full[PATH_MAX], *end;
    size_t size = strlen(root);
    int before = errno; /* libcob looks at it after a success too */
    if (!size) return 1; /* not started yet */
    if (!path || snprintf(folder, sizeof folder, "%s", path) >= (int)sizeof folder) return 0;
    end = strrchr(folder, '/');
    if (end) end[end == folder] = 0;
    if (!realpath(end ? folder : ".", full)) return 0;
    errno = before;
    return !strncmp(full, root, size) && (!full[size] || full[size] == '/');
}

#define REAL(NAME) ((__typeof__(&NAME))dlsym(RTLD_NEXT, #NAME))
#define REFUSE(PATH, RESULT) if (!inside(PATH)) { errno = EACCES; return RESULT; }

#define FOPEN(NAME)                                                                                           \
    FILE *NAME(const char *path, const char *mode)                                                            \
    {                                                                                                         \
        if (strpbrk(mode, "wa+")) REFUSE(path, NULL)                                                          \
        return REAL(NAME)(path, mode);                                                                        \
    }
FOPEN(fopen)
FOPEN(fopen64)

#define OPEN(NAME)                                                                                            \
    int NAME(const char *path, int flags, ...)                                                                \
    {                                                                                                         \
        va_list rest;                                                                                         \
        int mode;                                                                                             \
        va_start(rest, flags);                                                                                \
        mode = va_arg(rest, int);                                                                             \
        va_end(rest);                                                                                         \
        if ((flags & O_ACCMODE) != O_RDONLY || flags & (O_CREAT | O_TRUNC)) REFUSE(path, -1)                  \
        return REAL(NAME)(path, flags, mode);                                                                 \
    }
OPEN(open)
OPEN(open64)

int unlink(const char *path) { REFUSE(path, -1) return REAL(unlink)(path); }
int rmdir(const char *path) { REFUSE(path, -1) return REAL(rmdir)(path); }
int mkdir(const char *path, mode_t mode) { REFUSE(path, -1) return REAL(mkdir)(path, mode); }
int rename(const char *from, const char *to) { REFUSE(from, -1) REFUSE(to, -1) return REAL(rename)(from, to); }
int system(const char *command) { (void)command; errno = EPERM; return -1; }
FILE *popen(const char *command, const char *mode) { (void)command; (void)mode; errno = EPERM; return NULL; }
pid_t fork(void) { errno = EPERM; return -1; }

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
        save(name, arg[i] ? arg[i] : (unsigned char *)"", arg[i] ? arg_size[i] : 0);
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

int cobolden_fh(unsigned char *opcode, FCD3 *fcd)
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

/* A CALL without USING leaves these pointers undefined. */
static int given(void) { return cob_get_global_ptr()->cob_call_params > 0; }

int CEE3ABD(unsigned char *code, unsigned char *cleanup) { (void)cleanup; abend(given() && code ? big_endian(code) : 0); return 0; }
int ILBOABN0(unsigned char *code) { abend(given() && code ? (code[0] << 8 | code[1]) : 0); return 0; }
static int stub(const char *name, int count, unsigned char **p);

int MVSWAIT(unsigned char *t) { return stub("MVSWAIT", given(), &t); }
int ILBOWAT0(unsigned char *t) { return stub("ILBOWAT0", given(), &t); }

/* EXEC CICS and EXEC SQL. CASEDIR/exec.N holds the answer to the N-th one:
 * its rank in the source (5 digits), then the code to return, the number of
 * areas and, for each, its size and what to store there (-1: nothing).
 * What the program showed goes to CASEDIR/seen.N. */
int CTEXEC(unsigned char *id, ...)
{
    unsigned char *p[MAX_AREAS];
    va_list rest;
    static int rank;
    char name[64], path[4600], head[16];
    unsigned char *data, *at;
    int code, count, q, store;
    size_t size;
    FILE *out;
    va_start(rest, id);
    count = cob_get_global_ptr()->cob_call_params - 1;
    for (q = 0; q < MAX_AREAS; q++) p[q] = q < count ? va_arg(rest, unsigned char *) : NULL;
    va_end(rest);
    snprintf(name, sizeof name, "exec.%d", ++rank);
    if (!(data = slurp(name, &size)) || memcmp(data, id, 5)) {
        snprintf(head, sizeof head, "desync %.5s", (char *)id);
        save("ending", head, strlen(head));
        cob_stop_run(98);
    }
    snprintf(path, sizeof path, "%s/seen.%d", dir, rank);
    out = fopen(path, "wb");
    memcpy(&code, data + 5, 4);
    memcpy(&count, data + 9, 4);
    /* Areas may overlap: everything is shown before anything is stored. */
    for (store = 0; store < 2; store++) {
        at = data + 13;
        for (q = 0; q < count && q < MAX_AREAS; q++) {
            int width, answer;
            memcpy(&width, at, 4);
            memcpy(&answer, at + 4, 4);
            at += 8;
            if (!store && out) fwrite(p[q], 1, (size_t)width, out);
            if (store && answer >= 0) memcpy(p[q], at, (size_t)answer);
            if (answer >= 0) at += answer;
        }
    }
    if (out) fclose(out);
    free(data);
    return code;
}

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
        /* pass.* says how many bytes to look at. */
        snprintf(file, sizeof file, "pass.%s.%d.%d", name, n, k);
        if (p[k] && (data = slurp(file, &size))) {
            snprintf(file, sizeof file, "passed.%s.%d.%d", name, n, k);
            save(file, (char *)p[k], size);
            free(data);
        }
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
    {
        char parent[4200];
        snprintf(parent, sizeof parent, "%s/..", dir);
        if (!realpath(parent, root)) return 2;
    }
    while (args < MAX_ARGS) {
        snprintf(name, sizeof name, "arg.%d", args);
        if (!(arg[args] = slurp(name, &arg_size[args]))) break;
        if (!arg_size[args]) arg[args] = NULL; /* no communication area */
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
