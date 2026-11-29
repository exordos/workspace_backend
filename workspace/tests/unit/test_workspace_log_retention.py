# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0 (the "License").

import gzip
import os
import pathlib
import runpy
import shlex
import shutil
import subprocess
import types

import pytest


IMAGES = pathlib.Path(__file__).parents[3] / "exordos/images"


@pytest.mark.parametrize(
    ("policy_name", "log_name", "archive_count"),
    [
        ("rsyslog", "syslog", 7),
        ("rsyslog", "cron.log", 7),
        ("nginx", "nginx/access.log", 14),
    ],
)
def test_guest_log_rotates_by_size_and_retains_bounded_archives(
    tmp_path, policy_name, log_name, archive_count
):
    logrotate = shutil.which("logrotate")
    if logrotate is None:
        pytest.skip("logrotate is required to exercise the guest retention policy")

    log = tmp_path / log_name
    log.parent.mkdir(exist_ok=True)
    pidfile = tmp_path / "nginx.pid"
    pidfile.write_text("123\n")
    reopen_marker = tmp_path / "reopened"
    reopen = f"echo reopened >> {shlex.quote(str(reopen_marker))}"
    policy = (IMAGES / f"workspace-{policy_name}.logrotate").read_text()

    # Run the shipped policy at a smaller scale, with private paths and no host signals.
    config = tmp_path / "logrotate.conf"
    config.write_text(
        policy.replace("/var/log/", str(tmp_path) + "/")
        .replace("maxsize 64M", "maxsize 1k")
        .replace("create 0640 www-data adm", "create 0640")
        .replace("/usr/lib/rsyslog/rsyslog-rotate", reopen)
        .replace("/etc/logrotate.d/httpd-prerotate", str(tmp_path / "prerotate"))
        .replace("/run/nginx.pid", str(pidfile))
        .replace("/usr/sbin/nginx -s reopen", reopen)
    )
    rotate = [logrotate, "--state", str(tmp_path / "state"), str(config)]

    log.write_bytes(b"small log\n")
    log.chmod(0o640)
    subprocess.run(rotate, check=True)
    assert not reopen_marker.exists()
    assert log.read_bytes() == b"small log\n"

    previous = None
    for index in range(archive_count + 2):
        message = f"Synthetic log entry {index}\n".encode() * 100
        log.write_bytes(message)
        subprocess.run(rotate, check=True)

        assert log.read_bytes() == b""
        assert log.stat().st_mode & 0o777 == 0o640
        assert log.with_suffix(log.suffix + ".1").read_bytes() == message
        if previous is not None:
            with gzip.open(log.with_suffix(log.suffix + ".2.gz")) as archive:
                assert archive.read() == previous
        previous = message

    assert len(list(log.parent.glob(log.name + ".*"))) == archive_count
    assert reopen_marker.read_text().splitlines() == ["reopened"] * (archive_count + 2)


def test_image_installs_log_retention_for_normal_boot():
    installer = (IMAGES / "backend-install.sh").read_text()
    for source, destination in [
        ("workspace-rsyslog.logrotate", "/etc/logrotate.d/rsyslog"),
        ("workspace-nginx.logrotate", "/etc/logrotate.d/nginx"),
        ("workspace-logrotate-timer.conf", "/etc/systemd/system/logrotate.timer.d/"),
        (
            "workspace-logrotate-service.conf",
            "/etc/systemd/system/logrotate.service.d/",
        ),
        (
            "workspace-prune-log-archives.py",
            "/usr/local/bin/workspace-prune-log-archives",
        ),
        ("workspace-journald.conf", "/etc/systemd/journald.conf.d/"),
    ]:
        assert f"/images/{source}" in installer
        assert destination in installer

    assert "systemctl enable logrotate.timer" in installer
    timer = (IMAGES / "workspace-logrotate-timer.conf").read_text()
    assert "OnCalendar=\nOnCalendar=*:0/5\n" in timer

    journal = (IMAGES / "workspace-journald.conf").read_text()
    assert "SystemMaxUse=256M\n" in journal
    assert "SystemKeepFree=1G\n" in journal

    service = (IMAGES / "workspace-logrotate-service.conf").read_text()
    assert "ExecStartPre=-/usr/local/bin/workspace-prune-log-archives\n" in service


@pytest.mark.parametrize("initial_free", [0, 2, 4])
def test_free_space_check_prunes_oldest_owned_archives_only(
    tmp_path, monkeypatch, initial_free
):
    (tmp_path / "nginx").mkdir()
    archives = [
        tmp_path / "syslog.3.gz",
        tmp_path / "nginx" / "error.log.3.gz",
        tmp_path / "cron.log.2.gz",
        tmp_path / "nginx" / "access.log.2.gz",
    ]
    kept = [
        tmp_path / "syslog",
        tmp_path / "syslog.1",
        tmp_path / "nginx" / "access.log.1",
        tmp_path / "application.log.4.gz",
    ]
    for timestamp, path in enumerate(kept + archives):
        path.write_bytes(b"synthetic log")
        os.utime(path, (timestamp, timestamp))
    symlink = tmp_path / "syslog.4.gz"
    symlink.symlink_to(kept[0])

    def free_space(_fd):
        reclaimed = sum(not path.exists() for path in archives)
        return types.SimpleNamespace(f_bavail=initial_free + reclaimed, f_frsize=1)

    monkeypatch.setattr(os, "fstatvfs", free_space)
    module = runpy.run_path(str(IMAGES / "workspace-prune-log-archives.py"))
    module["prune_archives"](tmp_path, min_free_bytes=3)

    assert all(path.exists() for path in kept)
    assert symlink.is_symlink()
    assert [path for path in archives if not path.exists()] == archives[
        : max(3 - initial_free, 0)
    ]
