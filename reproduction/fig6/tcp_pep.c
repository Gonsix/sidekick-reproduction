#define _GNU_SOURCE
#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <linux/netfilter_ipv4.h>
#include <netinet/in.h>
#include <poll.h>
#include <pthread.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/types.h>
#include <unistd.h>

#ifndef SO_ORIGINAL_DST
#define SO_ORIGINAL_DST 80
#endif

#define RING_CAP (512 * 1024)

static volatile sig_atomic_t g_stop = 0;

static void handle_sig(int sig) {
    (void)sig;
    g_stop = 1;
}

typedef struct {
    uint8_t *buf;
    size_t head;
    size_t tail;
    size_t len;
    int eof;
    int shut_wr;
    uint64_t total_fwd;
} ring_t;

typedef struct {
    int in_fd;
    struct sockaddr_in peer;
} conn_arg_t;

static int set_nonblock(int fd) {
    int flags = fcntl(fd, F_GETFL, 0);
    if (flags < 0) return -1;
    return fcntl(fd, F_SETFL, flags | O_NONBLOCK);
}

static size_t ring_write_from_fd(ring_t *r, int fd) {
    size_t total = 0;
    while (r->len < RING_CAP) {
        size_t tail_space = RING_CAP - r->tail;
        size_t free_space = RING_CAP - r->len;
        size_t chunk = free_space < tail_space ? free_space : tail_space;
        ssize_t n = read(fd, r->buf + r->tail, chunk);
        if (n > 0) {
            r->tail = (r->tail + (size_t)n) % RING_CAP;
            r->len += (size_t)n;
            total += (size_t)n;
        } else if (n == 0) {
            r->eof = 1;
            break;
        } else {
            if (errno == EINTR) continue;
            if (errno == EAGAIN || errno == EWOULDBLOCK) break;
            r->eof = 1;
            break;
        }
    }
    return total;
}

static int ring_flush_to_fd(ring_t *r, int fd) {
    while (r->len > 0) {
        size_t head_avail = RING_CAP - r->head;
        size_t chunk = r->len < head_avail ? r->len : head_avail;
        ssize_t n = write(fd, r->buf + r->head, chunk);
        if (n > 0) {
            r->head = (r->head + (size_t)n) % RING_CAP;
            r->len -= (size_t)n;
            r->total_fwd += (uint64_t)n;
        } else if (n < 0) {
            if (errno == EINTR) continue;
            if (errno == EAGAIN || errno == EWOULDBLOCK) return 0;
            return -1;
        }
    }
    return 0;
}

static void *conn_worker(void *arg) {
    conn_arg_t *ca = (conn_arg_t *)arg;
    int in_fd = ca->in_fd;
    struct sockaddr_in peer = ca->peer;
    free(ca);

    struct sockaddr_in orig;
    socklen_t orig_len = sizeof(orig);
    memset(&orig, 0, sizeof(orig));
    if (getsockopt(in_fd, SOL_IP, SO_ORIGINAL_DST, &orig, &orig_len) < 0) {
        perror("getsockopt(SO_ORIGINAL_DST)");
        close(in_fd);
        return NULL;
    }

    int out_fd = socket(AF_INET, SOCK_STREAM, 0);
    if (out_fd < 0) {
        perror("socket(out_fd)");
        close(in_fd);
        return NULL;
    }

    if (connect(out_fd, (struct sockaddr *)&orig, sizeof(orig)) < 0) {
        perror("connect(orig)");
        close(out_fd);
        close(in_fd);
        return NULL;
    }

    if (set_nonblock(in_fd) < 0 || set_nonblock(out_fd) < 0) {
        perror("set_nonblock");
        close(out_fd);
        close(in_fd);
        return NULL;
    }

    ring_t c2s = {0};
    ring_t s2c = {0};
    c2s.buf = (uint8_t *)malloc(RING_CAP);
    s2c.buf = (uint8_t *)malloc(RING_CAP);
    if (!c2s.buf || !s2c.buf) {
        free(c2s.buf);
        free(s2c.buf);
        close(out_fd);
        close(in_fd);
        return NULL;
    }

    while (!g_stop) {
        if (c2s.eof && c2s.len == 0 && !c2s.shut_wr) {
            shutdown(out_fd, SHUT_WR);
            c2s.shut_wr = 1;
        }
        if (s2c.eof && s2c.len == 0 && !s2c.shut_wr) {
            shutdown(in_fd, SHUT_WR);
            s2c.shut_wr = 1;
        }
        if (c2s.shut_wr && s2c.shut_wr) {
            break;
        }

        struct pollfd pfds[2];
        pfds[0].fd = in_fd;
        pfds[0].events = 0;
        pfds[0].revents = 0;
        if (!c2s.eof && c2s.len < RING_CAP) pfds[0].events |= POLLIN;
        if (s2c.len > 0 && !s2c.shut_wr) pfds[0].events |= POLLOUT;

        pfds[1].fd = out_fd;
        pfds[1].events = 0;
        pfds[1].revents = 0;
        if (!s2c.eof && s2c.len < RING_CAP) pfds[1].events |= POLLIN;
        if (c2s.len > 0 && !c2s.shut_wr) pfds[1].events |= POLLOUT;

        int rc = poll(pfds, 2, 1000);
        if (rc < 0) {
            if (errno == EINTR) continue;
            break;
        }
        if (rc == 0) continue;

        if (pfds[0].revents & (POLLIN | POLLHUP | POLLERR)) {
            ring_write_from_fd(&c2s, in_fd);
        }
        if (pfds[1].revents & (POLLIN | POLLHUP | POLLERR)) {
            ring_write_from_fd(&s2c, out_fd);
        }
        if (c2s.len > 0 && !c2s.shut_wr) {
            if (ring_flush_to_fd(&c2s, out_fd) < 0) {
                c2s.eof = 1;
                c2s.len = 0;
                c2s.shut_wr = 1;
            }
        }
        if (s2c.len > 0 && !s2c.shut_wr) {
            if (ring_flush_to_fd(&s2c, in_fd) < 0) {
                s2c.eof = 1;
                s2c.len = 0;
                s2c.shut_wr = 1;
            }
        }
        if ((pfds[0].revents & POLLERR) && c2s.len == 0) c2s.eof = 1;
        if ((pfds[1].revents & POLLERR) && s2c.len == 0) s2c.eof = 1;
    }

    char peer_ip[INET_ADDRSTRLEN], orig_ip[INET_ADDRSTRLEN];
    inet_ntop(AF_INET, &peer.sin_addr, peer_ip, sizeof(peer_ip));
    inet_ntop(AF_INET, &orig.sin_addr, orig_ip, sizeof(orig_ip));
    printf("PEP_CONN peer=%s:%u orig=%s:%u c2s=%llu s2c=%llu\n",
           peer_ip, (unsigned)ntohs(peer.sin_port),
           orig_ip, (unsigned)ntohs(orig.sin_port),
           (unsigned long long)c2s.total_fwd,
           (unsigned long long)s2c.total_fwd);
    fflush(stdout);

    free(c2s.buf);
    free(s2c.buf);
    close(out_fd);
    close(in_fd);
    return NULL;
}

int main(int argc, char **argv) {
    int port = 5000;
    if (argc >= 2) {
        port = atoi(argv[1]);
        if (port <= 0 || port > 65535) {
            fprintf(stderr, "invalid port: %s\n", argv[1]);
            return 1;
        }
    }

    signal(SIGPIPE, SIG_IGN);
    struct sigaction sa;
    memset(&sa, 0, sizeof(sa));
    sa.sa_handler = handle_sig;
    sigaction(SIGTERM, &sa, NULL);
    sigaction(SIGINT, &sa, NULL);

    int listen_fd = socket(AF_INET, SOCK_STREAM, 0);
    if (listen_fd < 0) {
        perror("socket(listen)");
        return 1;
    }

    int opt = 1;
    if (setsockopt(listen_fd, SOL_SOCKET, SO_REUSEADDR, &opt, sizeof(opt)) < 0) {
        perror("setsockopt(SO_REUSEADDR)");
        close(listen_fd);
        return 1;
    }

    struct sockaddr_in addr;
    memset(&addr, 0, sizeof(addr));
    addr.sin_family = AF_INET;
    addr.sin_addr.s_addr = htonl(INADDR_ANY);
    addr.sin_port = htons((uint16_t)port);

    if (bind(listen_fd, (struct sockaddr *)&addr, sizeof(addr)) < 0) {
        perror("bind");
        close(listen_fd);
        return 1;
    }
    if (listen(listen_fd, 128) < 0) {
        perror("listen");
        close(listen_fd);
        return 1;
    }

    printf("PEP_LISTEN port=%d\n", port);
    fflush(stdout);

    while (!g_stop) {
        struct pollfd pfd = {.fd = listen_fd, .events = POLLIN, .revents = 0};
        int rc = poll(&pfd, 1, 500);
        if (rc < 0) {
            if (errno == EINTR) continue;
            break;
        }
        if (rc == 0) continue;

        struct sockaddr_in peer;
        socklen_t plen = sizeof(peer);
        int in_fd = accept(listen_fd, (struct sockaddr *)&peer, &plen);
        if (in_fd < 0) {
            if (errno == EINTR) continue;
            perror("accept");
            continue;
        }

        conn_arg_t *ca = (conn_arg_t *)malloc(sizeof(conn_arg_t));
        if (!ca) {
            close(in_fd);
            continue;
        }
        ca->in_fd = in_fd;
        ca->peer = peer;

        pthread_t tid;
        pthread_attr_t attr;
        pthread_attr_init(&attr);
        pthread_attr_setdetachstate(&attr, PTHREAD_CREATE_DETACHED);
        if (pthread_create(&tid, &attr, conn_worker, ca) != 0) {
            close(in_fd);
            free(ca);
        }
        pthread_attr_destroy(&attr);
    }

    close(listen_fd);
    return 0;
}
