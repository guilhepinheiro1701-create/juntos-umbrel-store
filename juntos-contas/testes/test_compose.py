"""The file Umbrel starts the app from: made from app/, and something Docker takes.

    python3 testes/test_compose.py
"""
import os
import re
import unittest

HERE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")


def read(*path):
    with open(os.path.join(HERE, *path), encoding="utf-8") as f:
        return f.read()


class Compose(unittest.TestCase):
    def setUp(self):
        self.text = read("docker-compose.yml")
        self.services = dict(re.findall(r"^  (\w+):\n((?:    .*\n|\n|  #.*\n)+)", self.text.split("\nservices:\n")[1].split("\nconfigs:\n")[0], re.M))

    def test_no_config_in_a_read_only_container(self):
        # "cannot create config in read-only service": it kept 1.6.0 and 1.7.0 from starting at all.
        self.assertEqual(set(self.services), {"app_proxy", "server", "ts", "quadros", "porta", "tunnel"})
        self.assertIn("read_only: true", self.services["quadros"])
        for name, body in self.services.items():
            self.assertFalse("read_only: true" in body and re.search(r"^    configs:", body, re.M), name)

    def test_carries_what_is_in_app(self):
        flat = lambda s: [x.strip() for x in s.splitlines() if x.strip()]
        whole = "\n".join(flat(self.text.replace("$$", "$")))
        for f in sorted(os.listdir(os.path.join(HERE, "app"))):
            if os.path.isfile(os.path.join(HERE, "app", f)):
                self.assertIn("\n".join(flat(read("app", f))), whole, f)

    def test_one_version(self):
        self.assertIn(f'VERSION = "{re.search(chr(34) + r"([\d.]+)", read("umbrel-app.yml").split("version: ")[1]).group(1)}"', read("app", "contas.py"))


if __name__ == "__main__":
    unittest.main()
