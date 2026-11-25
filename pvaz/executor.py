"""The one interface every cluster and AWS call goes through.

An executor has a single method, run(argv, stdin=None) -> stdout. The real one
runs the program. Tests pass a fake that records each call and answers from
fixtures, so they can check the order of every operation.
"""

import subprocess

DEFAULT_TIMEOUT = 300


class CommandError(Exception):
    def __init__(self, argv, returncode, stderr):
        self.argv = list(argv)
        self.returncode = returncode
        self.stderr = stderr
        super().__init__("%s exited %s: %s" % (" ".join(self.argv[:3]), returncode, stderr.strip()))


class SubprocessExecutor:
    def __init__(self, timeout=DEFAULT_TIMEOUT):
        self.timeout = timeout

    def run(self, argv, stdin=None):
        try:
            done = subprocess.run(argv, input=stdin, capture_output=True, text=True, timeout=self.timeout)
        except FileNotFoundError as exc:
            raise CommandError(argv, 127, str(exc)) from exc
        except subprocess.TimeoutExpired as exc:
            raise CommandError(argv, -1, "timed out after %ss" % self.timeout) from exc
        if done.returncode != 0:
            raise CommandError(argv, done.returncode, done.stderr)
        return done.stdout
