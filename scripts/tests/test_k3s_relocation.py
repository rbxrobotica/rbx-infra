"""Only synthetic inventories and a local profile are used."""

import copy
import importlib.util
import io
import json
from pathlib import Path
from contextlib import redirect_stdout, redirect_stderr
import tempfile
import unittest
from unittest.mock import patch

import yaml


path = Path(__file__).resolve().parents[2] / "bootstrap/scripts/check_k3s_relocation.py"
spec = importlib.util.spec_from_file_location("relocation", path)
relocation = importlib.util.module_from_spec(spec)
spec.loader.exec_module(relocation)


class Relocation(unittest.TestCase):
    def setUp(self):
        self.ref = {"tiger": "192.0.2.1", "altaica": "192.0.2.2", "sumatrae": "192.0.2.3"}
        self.defaults = {"k3s_server_ip": self.ref["tiger"], "k3s_init_host": "tiger"}
        self.hosts = {n: {"ansible_host": ip, "k3s_cluster_init": n == "tiger"}
                      for n, ip in self.ref.items()}

    def result(self):
        return relocation.compare(self.hosts, self.defaults, self.ref)

    def test_unchanged_declarations(self):
        self.assertEqual(self.result(), "match")

    def test_same_set_swapped_names(self):
        self.ref["sumatrae"], self.ref["altaica"] = self.ref["altaica"], self.ref["sumatrae"]
        self.assertEqual(self.result(), "guest_address")

    def test_addresses_must_be_distinct(self):
        self.ref["sumatrae"] = self.ref["altaica"]
        self.assertEqual(self.result(), "addresses")

    def test_membership_exact(self):
        self.hosts["other"] = copy.copy(self.hosts["tiger"])
        self.assertEqual(self.result(), "membership")
        del self.hosts["other"], self.ref["altaica"]
        self.assertEqual(self.result(), "membership")

    def test_init_identity(self):
        self.defaults["k3s_init_host"] = "altaica"
        self.assertEqual(self.result(), "init_host")

    def test_roles_must_be_explicit_booleans(self):
        for bad in (True, None, 0, "false"):
            with self.subTest(bad=bad):
                self.hosts["altaica"]["k3s_cluster_init"] = bad
                self.assertEqual(self.result(), "init_role")

    def test_console_cannot_replace_join_endpoint(self):
        self.defaults["k3s_server_ip"] = "192.0.2.99"
        self.assertEqual(self.result(), "join_address")

    def test_files_and_duplicates(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            inv = root / "inventory/hosts.yml"
            defaults = root / "group_vars/all/main.yml"
            ref = root / "voters.json"
            inv.parent.mkdir()
            defaults.parent.mkdir(parents=True)
            inv.write_text(yaml.safe_dump({"all": {"children": {"k3s_server": {"hosts": self.hosts}}}}))
            defaults.write_text(yaml.safe_dump(self.defaults))
            ref.write_text(json.dumps(self.ref))
            self.assertEqual(relocation.check(ref, root), "match")
            ref.write_text('{"tiger":"192.0.2.9",' + json.dumps(self.ref)[1:])
            self.assertEqual(relocation.check(ref, root), "input")
            ref.write_text(json.dumps(self.ref))
            defaults.write_text(defaults.read_text() + "k3s_init_host: tiger\n")
            self.assertEqual(relocation.check(ref, root), "input")

    def test_no_echo_of_bad_content_or_path(self):
        with tempfile.TemporaryDirectory() as folder:
            ref = Path(folder) / "sensitive-path"
            for content in ('{"bad":"sensitive-value"', '{"tiger":"sensitive-value"}', "null"):
                ref.write_text(content)
                out = io.StringIO()
                with patch("sys.argv", ["check", "--voters", str(ref)]), redirect_stdout(out), redirect_stderr(out):
                    self.assertEqual(relocation.main(), 1)
                self.assertNotIn("sensitive", out.getvalue())
                self.assertTrue(json.loads(out.getvalue())["live_checks_required"])


if __name__ == "__main__":
    unittest.main()
