/*
    Task Spooler - a task queue system for the unix user
    Copyright (C) 2007-2009  Lluís Batlle i Rossell

    Please find the license in the provided COPYING file.
*/
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include <stdio.h>
#include <stdarg.h>
#include <sys/time.h>
#include "main.h"


/* maxsize: max buffer size, with '\0' */
int fd_nprintf(int fd, int maxsize, const char *fmt, ...)
{
    va_list ap;
    char *out;
    int size;
    int rest;

    va_start(ap, fmt);

    out = (char *) malloc(maxsize * sizeof(char));
    if (out == 0)
    {
        warning("Not enough memory in fd_nprintf()");
        return -1;
    }

    size = vsnprintf(out, maxsize, fmt, ap);

    rest = size; /* We don't want the last null character */
    while (rest > 0)
    {
        int res;
        res = write(fd, out, rest);
        if (res == -1)
        {
            warning("Cannot write more chars in pinfo_dump");
            break;
        }
        rest -= res;
    }

    free(out);
    va_end(ap);
    return size;
}

char *ints_to_chars(int *array, int n, const char *delim) {
    char *tmp;

    if (array == 0 || n <= 0) {
        /* Some callers ask for one element even when the count is 0 */
        tmp = malloc(1);
        if (tmp != 0)
            tmp[0] = '\0';
        return tmp;
    }
    /* 12 chars per int: enough for "-2147483648". The old n*1 sizing
     * overflowed as soon as an id needed two digits. */
    tmp = malloc(n * 12 + n * strlen(delim) + 1);
    int j = 0;
    for (int i = 0; i < n; i++) {
        j += sprintf(tmp + j, "%d", array[i]);
        if (i < n - 1) {
            strcat(tmp, delim);
            j += strlen(delim);
        }
    }
    return tmp;
}
