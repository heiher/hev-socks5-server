/*
 ============================================================================
 Name        : hev-main.c
 Author      : hev <git@hev.cc>
 Copyright   : Copyright (c) 2017 - 2026 hev
 Description : Main
 ============================================================================
 */

#include <stdio.h>
#include <signal.h>
#include <string.h>

#include <hev-task.h>
#include <hev-socks5-misc.h>
#include <hev-socks5-logger.h>

#include "hev-misc.h"
#include "hev-compiler.h"
#include "hev-config.h"
#include "hev-config-const.h"
#include "hev-logger.h"
#include "hev-socks5-proxy.h"

#include "hev-main.h"

#ifdef _WIN32
#define WEAK
#else
#define WEAK __attribute__ ((weak))
#endif

static void
show_help (const char *self_path)
{
    printf ("%s CONFIG_PATH\n", self_path);
    printf ("Version: %u.%u.%u %s\n", MAJOR_VERSION, MINOR_VERSION,
            MICRO_VERSION, COMMIT_ID);
}

static void
sigint_handler (int signum)
{
    hev_socks5_proxy_stop ();
}

static int
hev_socks5_server_main_inner (void)
{
    const char *pid_file;
    const char *log_file;
    int log_level;
    int timeout;
    int nofile;
    int res;

    log_file = hev_config_get_misc_log_file ();
    log_level = hev_config_get_misc_log_level ();

    timeout = hev_config_get_misc_connect_timeout ();
    hev_socks5_set_connect_timeout (timeout);
    timeout = hev_config_get_misc_tcp_read_write_timeout ();
    hev_socks5_set_tcp_timeout (timeout);
    timeout = hev_config_get_misc_udp_read_write_timeout ();
    hev_socks5_set_udp_timeout (timeout);
    timeout = hev_config_get_misc_udp_new_timeout ();
    hev_socks5_set_udp_new_timeout (timeout);

    res = hev_config_get_misc_task_stack_size ();
    hev_socks5_set_task_stack_size (res);

    res = hev_config_get_misc_udp_recv_buffer_size ();
    hev_socks5_set_udp_recv_buffer_size (res);

    res = hev_config_get_misc_udp_copy_buffer_nums ();
    hev_socks5_set_udp_copy_buffer_nums (res);

    res = hev_logger_init (log_level, log_file);
    if (res < 0)
        goto exit1;

    res = hev_socks5_logger_init (log_level, log_file);
    if (res < 0)
        goto exit2;

    nofile = hev_config_get_misc_limit_nofile ();
    res = set_limit_nofile (nofile);
    if (res < 0)
        LOG_W ("set limit nofile");

    pid_file = hev_config_get_misc_pid_file ();
    if (pid_file)
        run_as_daemon (pid_file);

    res = hev_socks5_proxy_init ();
    if (res < 0)
        goto exit3;

    hev_socks5_proxy_run ();

    hev_socks5_proxy_fini ();
exit3:
    hev_socks5_logger_fini ();
exit2:
    hev_logger_fini ();
exit1:
    return res;
}

EXPORT_SYMBOL int
hev_socks5_server_main_from_file (const char *config_path)
{
    int res = hev_config_init_from_file (config_path);
    if (res < 0)
        return -1;

    return hev_socks5_server_main_inner ();
}

EXPORT_SYMBOL int
hev_socks5_server_main_from_str (const unsigned char *config_str,
                                 unsigned int config_len)
{
    int res = hev_config_init_from_str (config_str, config_len);
    if (res < 0)
        return -1;

    return hev_socks5_server_main_inner ();
}

EXPORT_SYMBOL void
hev_socks5_server_quit (void)
{
    hev_socks5_proxy_stop ();
}

WEAK int
main (int argc, char *argv[])
{
    int res;

    if (argc < 2 || strcmp (argv[1], "--version") == 0) {
        show_help (argv[0]);
        return -1;
    }

    signal (SIGINT, sigint_handler);

    res = hev_socks5_server_main_from_file (argv[1]);
    if (res < 0)
        return -2;

    return 0;
}
