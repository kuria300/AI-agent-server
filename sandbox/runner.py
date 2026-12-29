import hmac
import json
import os
import shlex
import signal
import subprocess
import sys
import tempfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import PurePosixPath

WORKSPACE = PurePosixPath("/workspace")
LISTEN_ADDRESS = ("0.0.0.0", 8080)
MAX_REQUEST_BYTES = 4096
MAX_COMMAND_CHARS = 500
MAX_OUTPUT_BYTES = 8192
TIMEOUT_SECONDS = 20


class CommandRejected(Exception):
    pass


class CommandPolicy:
    ALLOWED_BINARIES = frozenset({"ls", "cat", "head", "tail", "grep", "find", "wc", "python", "git", "pip"})
    REQUIRED_SUBCOMMANDS = {
        "git": frozenset({"status", "log", "diff"}),
        "pip": frozenset({"list"}),
    }
    FORBIDDEN_FLAGS = {
        "find": frozenset({"-exec", "-execdir", "-ok", "-okdir", "-delete", "-fprint", "-fprint0", "-fprintf", "-fls"}),
    }
    FORBIDDEN_CHARACTERS = frozenset(";|&$`<>\n\r\\")

    def parse(self, command: str) -> list[str]:
        if not command.strip():
            raise CommandRejected("empty command")
        if len(command) > MAX_COMMAND_CHARS:
            raise CommandRejected(f"command longer than {MAX_COMMAND_CHARS} characters")

        forbidden = sorted(self.FORBIDDEN_CHARACTERS.intersection(command))
        if forbidden:
            raise CommandRejected(f"shell operators are not allowed: {' '.join(repr(c) for c in forbidden)}")

        try:
            args = shlex.split(command)
        except ValueError as error:
            raise CommandRejected(f"could not parse command: {error}") from error

        binary = args[0]
        if binary not in self.ALLOWED_BINARIES:
            raise CommandRejected(f"'{binary}' is not an allowed command; allowed: {', '.join(sorted(self.ALLOWED_BINARIES))}")

        subcommands = self.REQUIRED_SUBCOMMANDS.get(binary)
        if subcommands is not None and (len(args) < 2 or args[1] not in subcommands):
            raise CommandRejected(f"only '{binary} {'|'.join(sorted(subcommands))}' is allowed")

        forbidden_flags = self.FORBIDDEN_FLAGS.get(binary, frozenset())
        for arg in args[1:]:
            if arg in forbidden_flags:
                raise CommandRejected(f"'{binary} {arg}' is not allowed")
            self._check_path(arg)

        return args

    def _check_path(self, arg: str) -> None:
        candidates = [arg]
        if arg.startswith("-") and "=" in arg:
            candidates.append(arg.split("=", 1)[1])

        for candidate in candidates:
            path = PurePosixPath(candidate)
            if ".." in path.parts:
                raise CommandRejected("'..' is not allowed in paths")
            if candidate.startswith("~"):
                raise CommandRejected("home directory paths are not allowed")
            if path.is_absolute() and not (path == WORKSPACE or WORKSPACE in path.parents):
                raise CommandRejected(f"absolute paths must be inside {WORKSPACE}")


class CommandRunner:
    ENVIRONMENT = {
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "HOME": "/tmp",
        "LANG": "C.UTF-8",
        "PYTHONDONTWRITEBYTECODE": "1",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "PIP_DISABLE_PIP_VERSION_CHECK": "1",
        "PIP_NO_INPUT": "1",
    }

    def run(self, args: list[str]) -> dict:
        with tempfile.TemporaryFile() as output:
            process = subprocess.Popen(
                args,
                cwd=WORKSPACE,
                env=self.ENVIRONMENT,
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            timed_out = False
            try:
                exit_code = process.wait(timeout=TIMEOUT_SECONDS)
            except subprocess.TimeoutExpired:
                timed_out = True
                os.killpg(process.pid, signal.SIGKILL)
                exit_code = process.wait()

            size = output.tell()
            output.seek(0)
            text = output.read(MAX_OUTPUT_BYTES).decode("utf-8", errors="replace")

        return {
            "exit_code": exit_code,
            "output": text,
            "truncated": size > MAX_OUTPUT_BYTES,
            "timed_out": timed_out,
        }


class RunnerHandler(BaseHTTPRequestHandler):
    server_version = "kingslanding-sandbox"
    sys_version = ""
    token = ""
    policy = CommandPolicy()
    runner = CommandRunner()

    def do_GET(self) -> None:
        if self.path == "/health":
            self._send(200, {"status": "ok"})
            return
        self._send(404, {"error": "not found"})

    def do_POST(self) -> None:
        if self.path != "/run":
            self._send(404, {"error": "not found"})
            return
        if not self._authorized():
            self._send(401, {"error": "unauthorized"})
            return

        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > MAX_REQUEST_BYTES:
            self._send(413, {"error": f"request body must be 1-{MAX_REQUEST_BYTES} bytes"})
            return

        try:
            body = json.loads(self.rfile.read(length))
            command = body["command"]
            if not isinstance(command, str):
                raise TypeError("command must be a string")
        except (ValueError, KeyError, TypeError) as error:
            self._send(400, {"error": f"invalid request: {error}"})
            return

        try:
            args = self.policy.parse(command)
        except CommandRejected as error:
            print(f"rejected: {command!r} ({error})", flush=True)
            self._send(200, {"command": command, "rejected": True, "error": str(error)})
            return

        result = self.runner.run(args)
        print(f"ran: {command!r} exit={result['exit_code']} timed_out={result['timed_out']}", flush=True)
        self._send(200, {"command": command, "rejected": False, **result})

    def _authorized(self) -> bool:
        header = self.headers.get("Authorization", "")
        supplied = header.removeprefix("Bearer ").encode()
        return bool(self.token) and header.startswith("Bearer ") and hmac.compare_digest(supplied, self.token.encode())

    def _send(self, status: int, payload: dict) -> None:
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, format: str, *args) -> None:
        return


class SandboxServer:
    def __init__(self, token: str):
        RunnerHandler.token = token
        self._server = ThreadingHTTPServer(LISTEN_ADDRESS, RunnerHandler)

    def serve(self) -> None:
        print(f"sandbox runner listening on {LISTEN_ADDRESS[0]}:{LISTEN_ADDRESS[1]}", flush=True)
        self._server.serve_forever()


if __name__ == "__main__":
    sandbox_token = os.environ.pop("SANDBOX_TOKEN", "")
    if len(sandbox_token) < 32:
        sys.exit("SANDBOX_TOKEN must be set (at least 32 characters)")
    SandboxServer(sandbox_token).serve()
