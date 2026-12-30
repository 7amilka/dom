from unittest.mock import patch
import app as app_mod
from router_client import RouterUnavailableError


def test_podkop_domains_uses_shlex_and_slow_pool(auth_client):
    client, csrf = auth_client
    with patch.object(app_mod.router, "exec_cmd", return_value=("ok", "", 0)) as m:
        r = client.post(
            "/api/podkop/domains",
            json={"action": "add", "domain": "example.com"},
            headers={"X-CSRF-Token": csrf},
        )
        assert r.status_code == 200
        cmd = m.call_args[0][0]
        assert "add_list" in cmd
        assert "podkop.main.user_domains=example.com" in cmd
        assert m.call_args[1].get("slow") is True


def test_adblock_list_validation_and_command(auth_client):
    client, csrf = auth_client
    r_bad = client.post(
        "/api/adblock/list",
        json={"list_type": "allowed", "action": "add", "domain": "bad;rm -rf /"},
        headers={"X-CSRF-Token": csrf},
    )
    assert r_bad.status_code == 400

    with patch.object(app_mod.router, "exec_cmd", return_value=("ok", "", 0)) as m:
        r = client.post(
            "/api/adblock/list",
            json={"list_type": "blocked", "action": "add", "domain": "ads.example.org"},
            headers={"X-CSRF-Token": csrf},
        )
        assert r.status_code == 200
        assert "adblock-fast.config.blocked_domain=ads.example.org" in m.call_args[0][0]
        assert m.call_args[1].get("slow") is True


def test_dhcp_static_rejects_reserved_octets_and_collision(auth_client):
    client, csrf = auth_client
    for bad_ip in ("192.168.1.0", "192.168.1.1", "192.168.1.255"):
        r = client.post(
            "/api/dhcp/static",
            json={"name": "box1", "mac": "aa:bb:cc:dd:ee:01", "ip": bad_ip},
            headers={"X-CSRF-Token": csrf},
        )
        assert r.status_code == 400

    # Existing section -> 409 Conflict unless overwrite=True
    with patch.object(app_mod.router, "exec_cmd", return_value=("host\n", "", 0)):
        r_dup = client.post(
            "/api/dhcp/static",
            json={"name": "box1", "mac": "aa:bb:cc:dd:ee:01", "ip": "192.168.1.50"},
            headers={"X-CSRF-Token": csrf},
        )
        assert r_dup.status_code == 409

    with patch.object(app_mod.router, "exec_cmd", return_value=("ok", "", 0)) as m:
        r_ok = client.post(
            "/api/dhcp/static",
            json={"name": "box1", "mac": "aa:bb:cc:dd:ee:01", "ip": "192.168.1.50", "overwrite": True},
            headers={"X-CSRF-Token": csrf},
        )
        assert r_ok.status_code == 200
        assert "dhcp.box1=host" in m.call_args[0][0]


def test_router_unavailable_returns_json_503(auth_client):
    client, _ = auth_client
    with patch.object(app_mod.router, "exec_cmd", side_effect=RouterUnavailableError("offline")):
        r = client.get("/api/devices")
        assert r.status_code == 503
        data = r.get_json()
        assert data["ok"] is False
        assert "offline" in data["error"]
