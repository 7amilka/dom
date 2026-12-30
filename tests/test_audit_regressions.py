"""Regression tests from button-by-button audit: Blueprint imports, UI bindings, ping/speedtest, Wi-Fi/LAN topology."""

import ast
import builtins
import pathlib
import re

import app as app_mod
import auth


def _login_client(monkeypatch):
    client = app_mod.app.test_client()
    token = auth.create_session_token()
    csrf = auth.get_csrf_token_for_session(token)
    client.set_cookie(auth.SESSION_COOKIE, token)
    return client, token, csrf


def test_all_html_buttons_and_actions_bound_in_js():
    root = pathlib.Path(__file__).resolve().parent.parent
    html = (root / "templates" / "index.html").read_text(encoding="utf-8")
    js = (root / "static" / "app.js").read_text(encoding="utf-8")

    # No hardcoded printer.lan href (Pantum rejects Host: printer.lan)
    assert 'href="http://printer.lan/"' not in html
    assert 'id="ctrl-printer-link"' in html

    # Every data-fn in index.html must exist in fnMap and as a JS function
    fns = sorted(set(re.findall(r'data-fn=["\']([^"\']+)["\']', html)))
    assert len(fns) >= 30
    m_map = re.search(r"const\s+fnMap\s*=\s*\{([^}]*)\}", js, re.S)
    assert m_map is not None, "fnMap not found in static/app.js"
    map_keys = set(re.findall(r"\b([A-Za-z_][A-Za-z0-9_]*)\b", m_map.group(1)))
    for fn in fns:
        assert fn in map_keys, f"data-fn={fn} missing from fnMap in static/app.js"
        assert f"function {fn}" in js, f"function {fn} missing in static/app.js"

    # Every data-action in index.html must be handled in static/app.js
    acts = sorted(set(re.findall(r'data-action=["\']([^"\']+)["\']', html)))
    for act in acts:
        assert (f'act === "{act}"' in js) or (f"act === '{act}'" in js), f"Unhandled data-action={act}"


def test_routes_blueprints_have_no_undefined_names_or_missing_app_attrs():
    root = pathlib.Path(__file__).resolve().parent.parent
    bi = set(dir(builtins)) | {"__file__", "__name__", "__doc__", "__package__", "__spec__"}

    class Checker(ast.NodeVisitor):
        def __init__(self):
            self.scopes = [set()]
            self.undef = []

        def define(self, name):
            self.scopes[-1].add(name)

        def bind(self, t):
            if isinstance(t, ast.Name):
                self.define(t.id)
            elif isinstance(t, (ast.Tuple, ast.List)):
                for e in t.elts:
                    self.bind(e)
            elif isinstance(t, ast.Starred):
                self.bind(t.value)

        def collect(self, body):
            for n in body:
                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    self.define(n.name)
                elif isinstance(n, ast.Import):
                    for a in n.names:
                        self.define(a.asname or a.name.split(".")[0])
                elif isinstance(n, ast.ImportFrom):
                    for a in n.names:
                        if a.name != "*":
                            self.define(a.asname or a.name)
                elif isinstance(n, ast.Assign):
                    for t in n.targets:
                        self.bind(t)
                elif isinstance(n, ast.AnnAssign) and n.target:
                    self.bind(n.target)
                elif isinstance(n, (ast.For, ast.AsyncFor)):
                    self.bind(n.target)
                    self.collect(n.body)
                    self.collect(n.orelse)
                elif isinstance(n, ast.While):
                    self.collect(n.body)
                    self.collect(n.orelse)
                elif isinstance(n, (ast.With, ast.AsyncWith)):
                    for it in n.items:
                        if it.optional_vars:
                            self.bind(it.optional_vars)
                    self.collect(n.body)
                elif isinstance(n, ast.If):
                    self.collect(n.body)
                    self.collect(n.orelse)
                elif isinstance(n, ast.Try):
                    self.collect(n.body)
                    self.collect(n.orelse)
                    self.collect(n.finalbody)
                    for h in n.handlers:
                        if h.name:
                            self.define(h.name)
                        self.collect(h.body)

        def visit_Module(self, node):
            self.collect(node.body)
            self.generic_visit(node)

        def visit_FunctionDef(self, node):
            for d in node.decorator_list:
                self.visit(d)
            for d in node.args.defaults + [x for x in node.args.kw_defaults if x]:
                self.visit(d)
            self.scopes.append(set())
            for a in node.args.posonlyargs + node.args.args + node.args.kwonlyargs:
                self.define(a.arg)
            if node.args.vararg:
                self.define(node.args.vararg.arg)
            if node.args.kwarg:
                self.define(node.args.kwarg.arg)
            self.collect(node.body)
            for s in node.body:
                self.visit(s)
            self.scopes.pop()

        visit_AsyncFunctionDef = visit_FunctionDef

        def visit_Lambda(self, node):
            self.scopes.append(set())
            for a in node.args.args + node.args.kwonlyargs:
                self.define(a.arg)
            if node.args.vararg:
                self.define(node.args.vararg.arg)
            if node.args.kwarg:
                self.define(node.args.kwarg.arg)
            self.visit(node.body)
            self.scopes.pop()

        def _comp(self, gens, exprs):
            self.scopes.append(set())
            for g in gens:
                self.visit(g.iter)
                self.bind(g.target)
                for c in g.ifs:
                    self.visit(c)
            for e in exprs:
                self.visit(e)
            self.scopes.pop()

        def visit_ListComp(self, n): self._comp(n.generators, [n.elt])
        def visit_SetComp(self, n): self._comp(n.generators, [n.elt])
        def visit_GeneratorExp(self, n): self._comp(n.generators, [n.elt])
        def visit_DictComp(self, n): self._comp(n.generators, [n.key, n.value])

        def visit_Name(self, node):
            if isinstance(node.ctx, ast.Load):
                if node.id not in bi and not any(node.id in s for s in self.scopes):
                    self.undef.append((node.lineno, node.id))

    for p in sorted((root / "routes").glob("*.py")):
        tree = ast.parse(p.read_text(encoding="utf-8"), str(p))
        chk = Checker()
        chk.visit(tree)
        assert not chk.undef, f"Undefined names in {p.name}: {chk.undef}"
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "app_mod":
                assert hasattr(app_mod, node.attr), f"Missing app_mod.{node.attr} in {p.name}:{node.lineno}"


def test_ping_speedtest_services_actions_adblock_podkop_endpoints(monkeypatch):
    client, token, csrf = _login_client(monkeypatch)
    headers = {"X-CSRF-Token": csrf, "Origin": "http://localhost"}

    monkeypatch.setattr(app_mod, "ping_once_ms", lambda host, timeout_ms=1500: 4.2)
    monkeypatch.setattr(app_mod, "tcp_check", lambda host, port, timeout=1.0: True)

    # 1. /api/net/ping
    r = client.get("/api/net/ping")
    assert r.status_code == 200
    data = r.get_json()
    assert data["results"]["router"]["ms"] == 4.2
    assert data["results"]["cf"]["ms"] == 4.2

    # 2. /api/net/speedtest (mocked requests)
    import routes.diagnostics as diag_mod

    class DummyResp:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def raise_for_status(self): pass
        def iter_content(self, chunk_size=131072):
            yield b"0" * 100000

    monkeypatch.setattr(diag_mod.requests, "get", lambda *a, **kw: DummyResp())
    monkeypatch.setattr(diag_mod.requests, "post", lambda *a, **kw: DummyResp())
    r = client.post("/api/net/speedtest", json={}, headers=headers)
    assert r.status_code == 200
    sd = r.get_json()
    assert sd["ok"] is True
    assert sd["result"]["download_mbps"] > 0
    assert sd["result"]["upload_mbps"] > 0

    # 3. /api/services
    app_mod.snapshots.invalidate("services")
    r = client.get("/api/services")
    assert r.status_code == 200
    svcs = {s["id"]: s for s in r.get_json()["services"]}
    assert "printer" in svcs
    assert "printer.lan" not in svcs["printer"]["url"]

    # 4. /api/actions/status (works with empty default config AND with configured printer IP)
    monkeypatch.setattr(diag_mod, "_get_print_queue_count", lambda: 0)
    r = client.get("/api/actions/status")
    assert r.status_code == 200
    assert "printer" in r.get_json()
    orig_cfg = app_mod.load_devices_config()
    orig_cfg["printer"]["ip"] = "10.20.30.125"
    monkeypatch.setattr(app_mod, "load_devices_config", lambda: orig_cfg)
    r = client.get("/api/actions/status")
    assert r.status_code == 200
    act_data = r.get_json()
    assert act_data["printer"]["url"] == "http://10.20.30.125/"
    assert "printer.lan" not in act_data["printer"]["url"]

    # 5. /api/adblock/status & /api/podkop/check
    fake_adblock = (
        "===STAT===\nadblock-fast is blocking 12345 domains\n"
        "===ALLOW===\nexample.com\n"
        "===BLOCK===\nads.example\n"
        "===INT_EN===\n1\n"
        "===NFT===\ntcp dport 53 counter packets 10 bytes 600\nudp dport 53 counter packets 20 bytes 1200\n"
    )
    monkeypatch.setattr(app_mod.router, "exec_cmd", lambda cmd, **kw: (fake_adblock if "adblock-fast" in cmd else "Server: 127.0.0.1\nAddress: 127.0.0.1#53\nName: example.org\nAddress: 198.18.0.10\n", "", 0))
    r = client.get("/api/adblock/status")
    assert r.status_code == 200
    assert r.get_json()["blocked_count"] == 12345
    assert r.get_json()["intercept_total_packets"] == 30

    r = client.post("/api/podkop/check", json={"domain": "example.org"}, headers=headers)
    assert r.status_code == 200
    assert r.get_json()["route"] == "vpn"



def test_bridge_fdb_and_topology_wifi_vs_lan_classification(monkeypatch):
    client, token, _ = _login_client(monkeypatch)

    fake_router_out = "\n".join([
        "===LEASES===",
        "1700000000 aa:bb:cc:dd:ee:01 10.20.30.10 wired-pc *",
        "1700000000 aa:bb:cc:dd:ee:02 10.20.30.20 tv-samsung *",
        "1700000000 aa:bb:cc:dd:ee:03 10.20.30.21 tv-lg *",
        "1700000000 aa:bb:cc:dd:ee:04 10.20.30.22 watch *",
        "===NEIGH===",
        "10.20.30.10 lladdr aa:bb:cc:dd:ee:01 REACHABLE",
        "10.20.30.20 lladdr aa:bb:cc:dd:ee:02 STALE",
        "10.20.30.22 lladdr aa:bb:cc:dd:ee:04 REACHABLE",
        "===DHCP===",
        "dhcp.pc=host",
        "dhcp.pc.name='pc'",
        "dhcp.pc.mac='aa:bb:cc:dd:ee:01'",
        "dhcp.pc.ip='10.20.30.10'",
        "dhcp.samsung=host",
        "dhcp.samsung.name='samsung'",
        "dhcp.samsung.mac='aa:bb:cc:dd:ee:02'",
        "dhcp.samsung.ip='10.20.30.20'",
        "dhcp.lg=host",
        "dhcp.lg.name='lg'",
        "dhcp.lg.mac='aa:bb:cc:dd:ee:03'",
        "dhcp.lg.ip='10.20.30.21'",
        "dhcp.watch=host",
        "dhcp.watch.name='watch'",
        "dhcp.watch.mac='aa:bb:cc:dd:ee:04'",
        "dhcp.watch.ip='10.20.30.22'",
        "===W24===",
        "AA:BB:CC:DD:EE:04  -62 dBm / -92 dBm (SNR 30)  100 ms ago",
        "===W5===",
        "===BRPORTS===",
        "lan4:0x3",
        "phy0-ap0:0x4",
        "phy1-ap0:0x5",
        "===BRMACS===",
        "port no mac addr is local? ageing timer",
        "  3 aa:bb:cc:dd:ee:01 no 0.10",
        "  4 aa:bb:cc:dd:ee:04 no 1.00",
    ])
    monkeypatch.setattr(app_mod.router, "exec_cmd", lambda cmd, **kw: (fake_router_out, "", 0))
    app_mod._invalidate_devices_cache()

    raw = app_mod._fetch_devices_raw()
    by_name = {d["name"]: d for d in raw}
    assert by_name["pc"]["online"] is True and by_name["pc"]["band"] == "LAN / Кабель"
    assert by_name["watch"]["online"] is True and by_name["watch"]["band"] == "2.4 ГГц"
    # Samsung has STALE ARP but is NOT in iwinfo or brctl showmacs -> MUST NOT be LAN!
    assert by_name["samsung"]["online"] is False and by_name["samsung"]["band"] == "Офлайн"
    assert by_name["lg"]["online"] is False and by_name["lg"]["band"] == "Офлайн"

    # Now check /api/topology: neither offline TV should attach to band_lan!
    r = client.get("/api/topology")
    assert r.status_code == 200
    topo = r.get_json()
    parent_by_node = {e["to"]: e["from"] for e in topo["edges"]}
    assert parent_by_node["dev_aabbccddee01"] == "band_lan"
    assert parent_by_node["dev_aabbccddee04"] == "band_24g"
    assert parent_by_node["dev_aabbccddee02"] == "band_offline"
    assert parent_by_node["dev_aabbccddee03"] == "band_offline"

    # Once watch later goes offline, it remembers last_band == 2.4 ГГц and stays under band_24g!
    fake_watch_off = fake_router_out.replace("AA:BB:CC:DD:EE:04  -62 dBm / -92 dBm (SNR 30)  100 ms ago", "").replace("  4 aa:bb:cc:dd:ee:04 no 1.00", "")
    monkeypatch.setattr(app_mod.router, "exec_cmd", lambda cmd, **kw: (fake_watch_off, "", 0))
    app_mod._invalidate_devices_cache()
    r2 = client.get("/api/topology")
    assert r2.status_code == 200
    parent_by_node2 = {e["to"]: e["from"] for e in r2.get_json()["edges"]}
    assert parent_by_node2["dev_aabbccddee04"] == "band_24g"

