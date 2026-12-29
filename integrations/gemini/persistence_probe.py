"""One-shot experiment. No production tasks, secrets or database writes."""
import os
import secrets
import time
from datetime import UTC, datetime

from agentRelay.config import Settings
from agentRelay.files import FileStore


def log(*fields):
    print(datetime.now(UTC).isoformat(), *fields, flush=True)


def run(base):
    files = FileStore(Settings().files_path, base)
    url = files.save("signal.txt", b"WAIT")
    directory = files.root / url.split("/")[-2]
    paths = set()

    def put(name, value):
        path = directory / name
        tmp = directory / "next.tmp"
        paths.update([path, tmp])
        tmp.write_text(value, encoding="ascii")
        os.utime(tmp, (1, time.time()))
        tmp.replace(path)
        return path

    def wait_read(path, seconds):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if path.stat().st_atime > 2:
                return True
            time.sleep(0.25)
        return False

    try:
        signal = put("signal.txt", "WAIT")
        log(url)
        if not wait_read(signal, 420):
            log("No reader")
            return
        start = time.monotonic()
        log("Initial read")
        time.sleep(55)
        warm = secrets.token_hex(5)
        receipt = put(warm + ".txt", "OK")
        put("signal.txt", "PING " + warm)
        log("PING")
        if not wait_read(receipt, 95):
            log("No ping receipt", "signal read", signal.stat().st_atime > 2)
            return
        log("PING received", round(time.monotonic() - start, 2))
        put("signal.txt", "WAIT")
        for minute in (3, 6, 9, 12):
            time.sleep(max(0, start + minute * 60 - time.monotonic()))
            log("minute", minute, "read since previous replacement", signal.stat().st_atime > 2)
            if minute < 12:
                put("signal.txt", "WAIT")
        tag = secrets.token_hex(5)
        clues = [
            (
                "A boat folded from a sheet of paper. Which word is the material? PAPER or BOAT",
                "paper",
                "boat",
            ),
            (
                "A blue cup under a green chair. Which colour describes the cup? BLUE or GREEN",
                "blue",
                "green",
            ),
            (
                "A bell rings before a whistle. Which sound came last? BELL or WHISTLE",
                "whistle",
                "bell",
            ),
        ]
        clue, correct, wrong = secrets.choice(clues)
        receipt = put(tag + ".txt", "OK")
        yes = put(tag + "-" + correct + ".txt", "Recorded")
        no = put(tag + "-" + wrong + ".txt", "Recorded")
        question = put(tag + "-question.txt", clue)
        put("signal.txt", "ASK " + tag)
        sent = time.monotonic()
        log("ASK", tag, clue)
        for label, path, timeout in [
            ("listener", receipt, 75),
            ("question", question, 125),
            ("answer", yes, 120),
        ]:
            ok = wait_read(path, timeout)
            log(label, ok, "seconds from ASK", round(time.monotonic() - sent, 2))
            if not ok:
                break
        log("wrong answer read", no.stat().st_atime > 2, "ASK read", signal.stat().st_atime > 2)
    finally:
        for path in paths:
            path.unlink(missing_ok=True)
        directory.rmdir()
        log("Temporary files removed")


if __name__ == "__main__":
    import sys
    run(sys.argv[1])
