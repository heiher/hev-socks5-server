/*
 ============================================================================
 Name        : hev-socket-factory.c
 Author      : hev <git@hev.cc>
 Copyright   : Copyright (c) 2022 - 2026 hev
 Description : Socket Factory
 ============================================================================
 */

#include <string.h>

#include <hev-sys.h>
#ifndef _WIN32
#include <netinet/tcp.h>
#endif

#include <hev-task.h>
#include <hev-task-io.h>
#include <hev-task-io-socket.h>
#include <hev-memory-allocator.h>

#include "hev-misc.h"
#include "hev-logger.h"

#include "hev-socket-factory.h"

struct _HevSocketFactory
{
    struct sockaddr_in6 addr;
    int tcp_fastopen;
    int ipv6_only;
    int fd;
};

HevSocketFactory *
hev_socket_factory_new (const char *addr, const char *port, int ipv6_only,
                        int tcp_fastopen)
{
    HevSocketFactory *self;
    int res;

    LOG_D ("socket factory new");

    self = hev_malloc0 (sizeof (HevSocketFactory));
    if (!self) {
        LOG_E ("socket factory alloc");
        return NULL;
    }

    res = hev_netaddr_resolve (&self->addr, addr, port);
    if (res < 0) {
        LOG_E ("socket factory resolve");
        hev_free (self);
        return NULL;
    }

    self->tcp_fastopen = tcp_fastopen;
    self->ipv6_only = ipv6_only;
    self->fd = -1;

    return self;
}

void
hev_socket_factory_destroy (HevSocketFactory *self)
{
    LOG_D ("socket factory destroy");

    if (self->fd >= 0)
        hev_task_io_close (self->fd);
    hev_free (self);
}

int
hev_socket_factory_get (HevSocketFactory *self)
{
    int qlen = 100;
    int one = 1;
    int res;
    int fd;

    LOG_D ("socket factory get");

    if (self->fd >= 0)
        return hev_task_io_dup (self->fd);

    fd = hev_task_io_socket_socket (AF_INET6, SOCK_STREAM, 0);
    if (fd < 0) {
        LOG_E ("socket factory socket");
        goto exit;
    }

    res = hev_task_io_socket_setsockopt (fd, SOL_SOCKET, SO_REUSEADDR, &one,
                                         sizeof (one));
    if (res < 0) {
        LOG_E ("socket factory reuse");
        goto exit_close;
    }

    res = -1;
#ifdef SO_REUSEPORT
    res = hev_task_io_socket_setsockopt (fd, SOL_SOCKET, SO_REUSEPORT, &one,
                                         sizeof (one));
#endif
    if (res < 0 && self->fd < 0)
        self->fd = hev_task_io_dup (fd);

    res = hev_task_io_socket_setsockopt (fd, IPPROTO_IPV6, IPV6_V6ONLY,
                                         &self->ipv6_only,
                                         sizeof (self->ipv6_only));
    if (res < 0) {
        LOG_E ("socket factory ipv6 only");
        goto exit_close;
    }

    res = hev_task_io_socket_bind (fd, (struct sockaddr *)&self->addr,
                                   sizeof (self->addr));
    if (res < 0) {
        LOG_E ("socket factory bind");
        goto exit_close;
    }

    if (self->tcp_fastopen) {
        res = hev_task_io_socket_setsockopt (fd, IPPROTO_TCP, TCP_FASTOPEN,
                                             &qlen, sizeof (qlen));
        if (res < 0)
            LOG_W ("socket factory fastopen");
    }

    res = hev_task_io_socket_listen (fd, 100);
    if (res < 0) {
        LOG_E ("socket factory listen");
        goto exit_close;
    }

    return fd;

exit_close:
    hev_task_io_close (fd);
exit:
    return -1;
}
