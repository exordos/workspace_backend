#!/usr/bin/python3
# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0 (the "License").

import contextlib
import os
import re
import sys


MIN_FREE_BYTES = 1024**3
DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
RSYSLOG_ARCHIVE = re.compile(
    r"(?:syslog|kern\.log|auth\.log|cron\.log|daemon\.log|"
    r"user\.log|mail\.log|messages)\.[1-9][0-9]*\.gz"
)
NGINX_ARCHIVE = re.compile(r".+\.log\.[1-9][0-9]*\.gz")


def available_bytes(directory_fd):
    usage = os.fstatvfs(directory_fd)
    return usage.f_bavail * usage.f_frsize


def prune_archives(log_directory, min_free_bytes=MIN_FREE_BYTES):
    with contextlib.ExitStack() as stack:
        log_fd = os.open(log_directory, DIRECTORY_FLAGS)
        stack.callback(os.close, log_fd)

        if available_bytes(log_fd) >= min_free_bytes:
            return

        directories = [(log_fd, RSYSLOG_ARCHIVE)]
        try:
            nginx_fd = os.open("nginx", DIRECTORY_FLAGS, dir_fd=log_fd)
        except FileNotFoundError:
            pass
        else:
            stack.callback(os.close, nginx_fd)
            if os.fstat(nginx_fd).st_dev == os.fstat(log_fd).st_dev:
                directories.append((nginx_fd, NGINX_ARCHIVE))

        archives = []
        for directory_fd, pattern in directories:
            with os.scandir(directory_fd) as entries:
                for entry in entries:
                    if not pattern.fullmatch(entry.name):
                        continue
                    with contextlib.suppress(FileNotFoundError):
                        if entry.is_file(follow_symlinks=False):
                            mtime = entry.stat(follow_symlinks=False).st_mtime_ns
                            archives.append((mtime, entry.name, directory_fd))

        for _, name, directory_fd in sorted(archives):
            with contextlib.suppress(FileNotFoundError):
                os.unlink(name, dir_fd=directory_fd)
            if available_bytes(log_fd) >= min_free_bytes:
                return

        print("Log filesystem remains below the free-space target.", file=sys.stderr)


if __name__ == "__main__":
    prune_archives("/var/log")
