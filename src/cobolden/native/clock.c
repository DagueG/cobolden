/* Loaded before a translated program: the clock stands at the date and time
 * that the COBOL program saw when its test was recorded. */

#define _GNU_SOURCE
#include <dlfcn.h>
#include <stdlib.h>
#include <sys/time.h>
#include <time.h>

static int stopped(time_t *seconds, long *hundredths)
{
    const char *text = getenv("COBOLDEN_CLOCK");
    char *end;
    if (!text)
        return 0;
    *seconds = strtoll(text, &end, 10);
    *hundredths = *end == '.' ? strtol(end + 1, NULL, 10) : 0;
    return 1;
}

int clock_gettime(clockid_t id, struct timespec *out)
{
    static int (*real)(clockid_t, struct timespec *);
    time_t s;
    long h;
    if ((id == CLOCK_REALTIME || id == CLOCK_REALTIME_COARSE) && stopped(&s, &h)) {
        out->tv_sec = s;
        out->tv_nsec = h * 10000000;
        return 0;
    }
    if (!real)
        real = (int (*)(clockid_t, struct timespec *))dlsym(RTLD_NEXT, "clock_gettime");
    return real(id, out);
}

int gettimeofday(struct timeval *restrict out, void *restrict zone)
{
    struct timespec t;
    (void)zone;
    clock_gettime(CLOCK_REALTIME, &t);
    out->tv_sec = t.tv_sec;
    out->tv_usec = t.tv_nsec / 1000;
    return 0;
}

time_t time(time_t *out)
{
    struct timespec t;
    clock_gettime(CLOCK_REALTIME, &t);
    if (out)
        *out = t.tv_sec;
    return t.tv_sec;
}
