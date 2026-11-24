"""Set only the desk's API credentials in the existing service EnvironmentFile."""

import fcntl
import getpass
import os
import re
import stat
import tempfile
import warnings
from pathlib import Path
from uuid import UUID

ROOT = Path(__file__).resolve().parent.parent
KEYS = ("ORATS_API_TOKEN", "UNUSUAL_WHALES_API_KEY")
ASSIGNMENT = re.compile(rb"^[ \t]*(?:export[ \t]+)?(" + b"|".join(k.encode() for k in KEYS) + rb")[ \t]*=")


def valid(name: str, value: str) -> bool:
    if name == KEYS[0]:
        return re.fullmatch(r"[A-Za-z0-9._~-]{8,256}", value) is not None
    if name == KEYS[1]:
        try:
            return str(UUID(value)) == value.lower() and UUID(value).int != 0
        except ValueError:
            return False
    return False


def replacement(data: bytes, keys: dict[str, str]) -> bytes:
    # Reject multiline files rather than accidentally editing within another
    # variable's quoted value. Support standard one-line dotenv assignments.
    kept = []
    for line in data.splitlines(keepends=True):
        text = line.strip()
        if text and not text.startswith(b"#"):
            if not re.fullmatch(rb"(?:export[ \t]+)?[A-Za-z_][A-Za-z_0-9]*[ \t]*=.*", text):
                raise ValueError("unsupported EnvironmentFile layout")
            value = text.split(b"=", 1)[1].strip()
            if value.endswith(b"\\") or (
                value[:1] in (b"'", b'"')
                and not re.fullmatch(rb"""(['"])(?:[^'"\\]|\\.|(?!\1)['"])*\1[ \t]*(?:#.*)?""", value)
            ):
                raise ValueError("unsupported EnvironmentFile layout")
        if not ASSIGNMENT.match(line):
            kept.append(line)
    out = b"".join(kept)
    if out and not out.endswith(b"\n"):
        out += b"\n"
    return out + b"".join(f"{k}={keys[k]}\n".encode("ascii") for k in KEYS)


def install(path: Path, keys: dict[str, str]) -> None:
    if set(keys) != set(KEYS) or not all(valid(k, v) for k, v in keys.items()):
        raise ValueError("invalid credential format")
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as old:
        info = os.fstat(old.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.geteuid():
            raise ValueError("unsafe EnvironmentFile")
        fcntl.flock(old, fcntl.LOCK_EX)
        data = replacement(old.read(), keys)
        tmp = None
        try:
            with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".env.options-", delete=False) as new:
                tmp = Path(new.name)
                os.fchmod(new.fileno(), 0o600)
                new.write(data)
                new.flush()
                os.fsync(new.fileno())
            current = path.lstat()
            if (current.st_dev, current.st_ino) != (info.st_dev, info.st_ino):
                raise ValueError("EnvironmentFile changed")
            tmp.replace(path)
            tmp = None
            directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            if tmp is not None:
                tmp.unlink(missing_ok=True)


def main() -> int:
    os.umask(0o077)
    try:
        if os.geteuid() != 0:
            raise PermissionError
        # getpass otherwise falls back to echoed stdin on some terminals.
        with open("/dev/tty", "r+") as tty, warnings.catch_warnings():
            if not os.isatty(tty.fileno()):
                raise OSError
            warnings.simplefilter("error", getpass.GetPassWarning)
            keys = {}
            for name in KEYS:
                value = getpass.getpass(f"{name}: ", stream=tty)
                confirm = getpass.getpass(f"Confirm {name}: ", stream=tty)
                if not valid(name, value) or value != confirm:
                    raise ValueError
                keys[name] = value
        install(ROOT / ".env", keys)
    except (EOFError, KeyboardInterrupt, OSError, ValueError, getpass.GetPassWarning):
        print("Options credentials were not confirmed. Contact the lead; do not share the keys.")
        return 1
    print("Options credentials stored. No service was restarted.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
