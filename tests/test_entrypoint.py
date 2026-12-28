"""Tests for service supervision in entrypoint.sh."""
import pathlib
import re
import subprocess
import unittest

ENTRYPOINT = pathlib.Path(__file__).resolve().parent.parent / "entrypoint.sh"


class SupervisionTest(unittest.TestCase):
    def test_any_stopped_service_is_detected(self):
        function = re.search(r"^services_running\(\) \{\n.*?^\}\n", ENTRYPOINT.read_text(), re.M | re.S).group()
        script = function + """
registry_pid=$$ nginx_pid=$$ inventory_pid=$$
services_running || exit 10
true & dead=$!
wait "$dead"
for name in registry_pid nginx_pid inventory_pid; do
    declare "$name=$dead"
    if services_running; then echo "$name"; fi
    declare "$name=$$"
done
"""
        result = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=10)
        self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)

    def test_image_stop_signal_is_handled(self):
        # The Nginx base image sets SIGQUIT, which Bash ignores until Docker kills it.
        dockerfile = (ENTRYPOINT.parent / "Dockerfile").read_text()
        self.assertRegex(dockerfile, r"(?m)^STOPSIGNAL SIGTERM$")
        self.assertRegex(ENTRYPOINT.read_text(), r"(?m)^trap '[^']+' TERM$")


if __name__ == "__main__":
    unittest.main()
