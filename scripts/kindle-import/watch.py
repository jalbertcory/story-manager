"""Watch macOS USB attachments and run one import for each Kindle connection."""

import subprocess
import time

from kindle_import import main as import_books
from kindle_usb import connected

POLL_SECONDS = 15


def watch(detect, run_import, sleep=time.sleep, clock=time.monotonic):
    previous = frozenset()
    next_attempt = 0
    delay = 60
    print("Waiting for a Kindle USB connection.", flush=True)
    while True:
        devices = detect()
        if devices != previous:
            previous = devices
            next_attempt = 0
            delay = 60
        if devices and clock() >= next_attempt:
            if run_import() == 0:
                next_attempt = float("inf")
            else:
                print(f"Import incomplete. Retrying in {delay} seconds while connected.", flush=True)
                next_attempt = clock() + delay
                delay = min(delay * 2, 600)
        sleep(POLL_SECONDS)


def notify_imported(titles):
    message = titles[0] if len(titles) == 1 else f"{len(titles)} books imported, including {titles[0]}"
    script = 'on run argv\n display notification (item 1 of argv) with title "Kindle import complete"\nend run'
    try:
        subprocess.run(["/usr/bin/osascript", "-e", script, "--", message], check=True, timeout=10)
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"Could not show import notification: {exc}", flush=True)


def import_connected():
    print(time.strftime("%Y-%m-%d %H:%M:%S — Kindle connected, checking exports."), flush=True)
    # The process requesting local-network access must survive a denied first
    # connection so macOS can present the permission prompt (Apple TN3179).
    titles = []
    result = import_books(["--attached"], on_imported=titles.append)
    if titles:
        notify_imported(titles)
    return result


if __name__ == "__main__":
    watch(connected, import_connected)
