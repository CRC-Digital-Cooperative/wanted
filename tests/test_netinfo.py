import unittest
from unittest import mock
from wanted import netinfo

class NetInfoTest(unittest.TestCase):
    def run_with(self, rows, cli=""):
        with mock.patch.object(netinfo, "_ip_cmd_addrs", return_value=rows), \
             mock.patch.object(netinfo, "_tailscale_cli_ip", return_value=cli), \
             mock.patch.object(netinfo.shutil, "which", return_value=None):
            return netinfo.addresses(8787)

    def test_lan_and_tailscale_interface(self):
        r = self.run_with([("lo", "127.0.0.1"), ("wlp2s0", "192.168.1.42"), ("docker0", "172.17.0.1"),
                           ("tailscale0", "100.101.102.103"), ("enp3s0", "169.254.3.3")])
        self.assertEqual([l["url"] for l in r["lan"]], ["http://192.168.1.42:8787/"])
        self.assertEqual(r["tailscale"]["url"], "http://100.101.102.103:8787/")
        self.assertTrue(r["tailscale"]["installed"])

    def test_tailscale_from_cli(self):
        r = self.run_with([("wlp2s0", "10.0.0.5")], cli="100.64.1.2")
        self.assertEqual(r["tailscale"]["ip"], "100.64.1.2")

    def test_no_tailscale(self):
        r = self.run_with([("wlp2s0", "10.0.0.5")])
        self.assertEqual(r["tailscale"], {"ip": "", "url": "", "installed": False})

    def test_public_ip_not_listed(self):
        r = self.run_with([("eth0", "8.8.8.8")])
        self.assertEqual(r["lan"], [])

if __name__ == "__main__":
    unittest.main()
