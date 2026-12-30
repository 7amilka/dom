import app as app_mod
import monitor


def test_parse_uci_dhcp_hosts_valid_and_malformed():
    sample = """
dhcp.cfg01=dnsmasq
dhcp.laptop=host
dhcp.laptop.name='MyLaptop<script>'
dhcp.laptop.mac='AA:BB:CC:DD:EE:FF'
dhcp.laptop.ip='192.168.1.100'
dhcp.broken=host
dhcp.broken.invalid='x'
garbage line without equals
"""
    hosts = app_mod._parse_uci_dhcp_hosts(sample)
    assert len(hosts) == 2
    by_sec = {h["section"]: h for h in hosts}
    assert by_sec["laptop"]["mac"] == "aa:bb:cc:dd:ee:ff"
    assert by_sec["laptop"]["ip"] == "192.168.1.100"
    assert "<" not in by_sec["laptop"]["name"]
    assert ">" not in by_sec["laptop"]["name"]
    assert by_sec["broken"]["mac"] == ""


def test_parse_assoclist():
    sample = """
AA:BB:CC:DD:EE:01  -52 dBm / -95 dBm (SNR 43)  120 ms ago
	RX: 866.7 MBit/s, VHT-MCS 9
	TX: 780.0 MBit/s, VHT-MCS 8
"""
    res = app_mod._parse_assoclist(sample, "5 ГГц")
    assert "aa:bb:cc:dd:ee:01" in res
    assert res["aa:bb:cc:dd:ee:01"]["signal"] == -52
    assert res["aa:bb:cc:dd:ee:01"]["snr"] == 43
    assert res["aa:bb:cc:dd:ee:01"]["band"] == "5 ГГц"
    assert "866.7" in res["aa:bb:cc:dd:ee:01"]["rx_rate"]


def test_parse_proc_stat_and_net_dev():
    total, idle = app_mod._parse_proc_stat("cpu  100 20 30 400 50 0 0 0")
    assert total == 600
    assert idle == 450

    net = app_mod._parse_net_dev([
        "Inter-|   Receive | Transmit",
        "  wan: 102400 100 0 0 0 0 0 0 204800 50 0 0 0 0 0 0",
        "  br-lan: 5000 10 0 0 0 0 0 0 6000 10 0 0 0 0 0 0",
        "malformed: 1 2 3",
    ])
    assert net["wan"] == {"rx": 102400, "tx": 204800}
    assert net["br-lan"] == {"rx": 5000, "tx": 6000}
    assert "malformed" not in net


def test_private_mac_and_sanitize_hostname():
    assert monitor.is_private_mac("02:11:22:33:44:55") is True
    assert monitor.is_private_mac("da:11:22:33:44:55") is True
    assert monitor.is_private_mac("00:11:22:33:44:55") is False
    assert monitor.is_private_mac("invalid") is False

    cleaned = app_mod._sanitize_hostname("iPhone'\"<img src=x>\x00\n")
    assert "'" not in cleaned and '"' not in cleaned and "<" not in cleaned and ">" not in cleaned
    assert len(app_mod._sanitize_hostname("a" * 200)) == 64
