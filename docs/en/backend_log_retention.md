# Backend VM log retention

The Workspace backend image checks rsyslog and nginx logs every five minutes.
Each file rotates after it exceeds 64 MiB at a check. Daily rotation also
preserves a usable history for quieter logs. The image retains up to seven rsyslog
archives and fourteen nginx archives per file. The newest archive is compressed
on the next rotation so the writer has time to reopen its log file.

Before each check, the guest measures available space on the log filesystem.
Below 1 GiB available, it removes the oldest compressed rsyslog and nginx
archives on that filesystem until the target is met or those archives run out.
It keeps active logs and the newest uncompressed copy. Persistent journald
storage has its own 256 MiB limit and 1 GiB free-space target.

A file can grow beyond 64 MiB between checks, and disk use outside the log
policies can still bring free space below the target. The logrotate service
records a warning when the available archives cannot restore the target.

After booting the updated backend image, verify the timer and active configuration.
`logrotate --debug` reads the policies without rotating files.

```sh
systemctl list-timers logrotate.timer
systemctl cat logrotate.timer logrotate.service
sudo logrotate --debug /etc/logrotate.conf
systemd-analyze cat-config systemd/journald.conf
journalctl -u logrotate.service
df -h /var/log
```
