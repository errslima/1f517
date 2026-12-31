"""Linking the Claude subscription from the admin page.

The official `claude setup-token` command does the OAuth sign-in. It needs a terminal, so it runs here
in a pseudo-terminal: we read the sign-in URL it prints, the owner signs in on claude.ai and pastes back
the code claude.ai shows, we type that code into the command, and it prints a one-year token, which is
saved (mode 0600) in the data directory and passed to every `claude -p` call.
"""

from __future__ import annotations

import fcntl
import os
import re
import select
import struct
import subprocess
import termios
import threading
import time
from pathlib import Path

TOKEN_FILE = "claude-token"
SESSION_MAX_SECONDS = 15 * 60

_TOKEN_RE = re.compile(r"sk-ant-oat\d*-[A-Za-z0-9_\-]{20,}")
_URL_RE = re.compile(r"https://(?:[a-z0-9-]+\.)*(?:claude\.ai|claude\.com|anthropic\.com)/[^\s\x07\x1b]*oauth[^\s\x07\x1b]*")
_ERROR_RE = re.compile(r"(OAuth error:[^\n]*|error:[^\n]*(?:code|token|sign)[^\n]*)", re.I)


def _clean(raw: bytes) -> str:
    """Terminal output to plain text: cursor moves become spaces, other escape sequences go."""
    text = re.sub(rb"\x1b\[(\d*)C", lambda m: b" " * int(m.group(1) or 1), raw)
    text = re.sub(rb"\x1b\[(\d*)G", b" ", text)
    text = re.sub(rb"\x1b\][^\x07\x1b]*(\x07|\x1b\\\\)", b"", text)
    text = re.sub(rb"\x1b\[[0-9;?>=]*[A-Za-z]|\x1b[()][A-Z0-9]|\x1b[78=>]|[\x0e\x0f]", b"", text)
    return text.decode("utf-8", "replace").replace("\r", "\n")


# --- the saved token -----------------------------------------------------------------------------

def token_path(data: Path) -> Path:
    return Path(data) / TOKEN_FILE


def load_token(data: Path) -> str | None:
    """The saved token, else CLAUDE_CODE_OAUTH_TOKEN from the environment, else None."""
    try:
        token = token_path(data).read_text().strip()
        if token:
            return token
    except FileNotFoundError:
        pass
    return os.environ.get("CLAUDE_CODE_OAUTH_TOKEN") or None


def save_secret(path: Path, secret: str) -> None:
    """Write a file that only the service can read."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(secret + "\n")
    os.replace(tmp, path)


def save_token(data: Path, token: str) -> None:
    save_secret(token_path(data), token)


def delete_token(data: Path) -> None:
    token_path(data).unlink(missing_ok=True)


def token_saved_at(data: Path) -> float | None:
    try:
        return token_path(data).stat().st_mtime
    except FileNotFoundError:
        return None


# --- the sign-in session -------------------------------------------------------------------------

class LoginSession:
    """One run of `claude setup-token` in a pseudo-terminal.

    state: starting -> waiting_for_code -> finishing -> done | failed
    """

    def __init__(self, claude: str, home: Path):
        self.claude = claude
        self.home = Path(home)
        self.state = "starting"
        self.url: str | None = None
        self.error: str | None = None
        self.token: str | None = None
        self.started = time.time()
        self._raw = b""
        self._lock = threading.Lock()
        self._changed = threading.Condition(self._lock)
        self._proc: subprocess.Popen | None = None
        self._fd: int | None = None

    # The page polls these.
    @property
    def expired(self) -> bool:
        return time.time() - self.started > SESSION_MAX_SECONDS

    def start(self, timeout: float = 30.0) -> None:
        master, slave = os.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 50, 1000, 0, 0))  # wide: no wrapped URL
        env = {
            "HOME": str(self.home),
            "PATH": "/usr/local/bin:/usr/bin:/bin",
            "TERM": "xterm-256color",
            "BROWSER": "/bin/false",       # no browser here: the CLI prints the URL instead
            "DISABLE_AUTOUPDATER": "1",
            "LANG": "C.UTF-8",
        }
        self.home.mkdir(parents=True, exist_ok=True)
        self._proc = subprocess.Popen([self.claude, "setup-token"], stdin=slave, stdout=slave, stderr=slave,
                                      env=env, cwd=self.home, start_new_session=True, close_fds=True)
        os.close(slave)
        self._fd = master
        threading.Thread(target=self._read, name="claude-setup-token", daemon=True).start()
        with self._changed:
            self._changed.wait_for(lambda: self.url or self.state == "failed", timeout=timeout)
            if not self.url and self.state != "failed":
                self._fail("Claude Code did not show a sign-in link. Try again.")
            elif self.url:
                self.state = "waiting_for_code"

    def submit_code(self, code: str, timeout: float = 60.0) -> None:
        code = code.strip()
        if self.state != "waiting_for_code" or self._fd is None:
            raise RuntimeError("no sign-in is waiting for a code")
        with self._changed:
            self.state = "finishing"
            self._raw_mark = len(self._raw)  # only look for errors in output after the code went in
        os.write(self._fd, code.encode())
        time.sleep(0.3)
        os.write(self._fd, b"\r")
        with self._changed:
            self._changed.wait_for(lambda: self.state in ("done", "failed"), timeout=timeout)
            if self.state == "finishing":
                self._fail("Claude Code did not finish the sign-in in time. Try again.")
        self.close()

    def close(self) -> None:
        if self._proc and self._proc.poll() is None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self._proc.kill()
        if self._fd is not None:
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = None

    def tail(self, chars: int = 400) -> str:
        """The last lines of the command's output, for error messages. Never includes the token."""
        text = " ".join(_clean(self._raw).split())
        return _TOKEN_RE.sub("[token]", text)[-chars:]

    # internals

    def _fail(self, message: str) -> None:
        self.state, self.error = "failed", message

    def _read(self) -> None:
        while True:
            fd = self._fd
            if fd is None:
                return
            try:
                ready, _, _ = select.select([fd], [], [], 1.0)
                chunk = os.read(fd, 65536) if ready else b""
            except OSError:
                chunk = None
            with self._changed:
                if chunk:
                    self._raw += chunk
                    self._scan()
                elif chunk is None or (self._proc and self._proc.poll() is not None):
                    if self.state in ("starting", "waiting_for_code", "finishing"):
                        self._scan()
                        if self.state not in ("done", "failed"):
                            self._fail("Claude Code stopped before the sign-in finished: " + self.tail(300))
                    self._changed.notify_all()
                    return
                self._changed.notify_all()

    def _scan(self) -> None:
        if not self.url:
            m = _URL_RE.search(self._raw.decode("utf-8", "replace"))
            if m:
                self.url = m.group(0)
        if self.state == "finishing":
            text = _clean(self._raw[getattr(self, "_raw_mark", 0):])
            token = _TOKEN_RE.search(text)
            if token:
                self.token, self.state = token.group(0), "done"
                return
            err = _ERROR_RE.search(text)
            if err:
                self._fail(" ".join(err.group(1).split())[:300])
