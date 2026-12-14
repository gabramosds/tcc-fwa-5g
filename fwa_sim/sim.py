"""Simulador de kits FWA 5G (CPEs TR-069) para o protótipo de central de monitoramento.

Cada kit é um cliente CWMP independente, com um subconjunto do modelo de dados
TR-181 (Device:2.19), que abre sessões periódicas com o ACS (GenieACS). Os
valores de rádio usam os parâmetros padronizados Device.Cellular.Interface.{i}.
RSRP, RSRQ e RSSI. Uma API HTTP de controle permite injetar eventos usados nos
testes: desligar e religar o kit, alterar o nível de sinal e forçar uma nova
sessão PDU (troca do endereço IPv4).

API de controle (porta 8090):
  GET  /kits                      estado de todos os kits
  POST /kits                      cria kits adicionais {"count": N, "prefix": "SCALE"}
  POST /kits/{serial}/power       {"on": false|true}
  POST /kits/{serial}/signal      {"rsrp": -115, "rsrq": -18}  (null restaura o valor base)
  POST /kits/{serial}/reattach    nova sessão PDU: novo IPv4, sem reinício
  POST /kits/{serial}/inform      força uma sessão imediata (evento 6 CONNECTION REQUEST)
Requisições de conexão do ACS (TR-069 §3.2.2) chegam em /cr/{serial}.
"""
from __future__ import annotations

import asyncio
import logging
import math
import os
import random
import time
import uuid

import aiohttp
import yaml
from aiohttp import web

import cwmp

log = logging.getLogger("fwa-sim")
N_RB = 273  # blocos de recursos em 100 MHz com SCS de 30 kHz (n78)


def _t(v):
    if isinstance(v, bool):
        return "xsd:boolean"
    if isinstance(v, int):
        return "xsd:int"
    return "xsd:string"


class Kit:
    def __init__(self, cfg: dict, defaults: dict, acs_url: str, cr_base: str):
        c = {**defaults, **cfg}
        self.id, self.serial = c["id"], c["serial"]
        self.team, self.location = c.get("team", ""), c.get("location", "")
        self.base_rsrp, self.base_rsrq = int(c["rsrp"]), int(c["rsrq"])
        self.override: dict = {}
        self.jitter = int(c.get("rsrp_jitter_db", 2))
        self.acs_url = acs_url
        self.device_id = {"manufacturer": c["manufacturer"], "oui": c["oui"],
                          "product_class": c["product_class"], "serial": self.serial}
        self.powered = True
        self.boot_time = time.time()
        self.boot_seconds = float(c.get("boot_seconds", 20))
        self.pending_events: list[tuple[str, str]] = [("0 BOOTSTRAP", ""), ("1 BOOT", "")]
        self.wakeup = asyncio.Event()
        self.task: asyncio.Task | None = None
        self.session_task: asyncio.Task | None = None
        self.sessions = 0
        self.last_session_end: float | None = None
        self.notification: dict[str, int] = {}
        self.ip = self._new_ip()
        self.bytes_rx = self.bytes_tx = 0
        rw = True
        # caminho -> [valor, tipo xsd, gravável]
        self.params: dict[str, list] = {
            "Device.RootDataModelVersion": ["2.19", "xsd:string", False],
            "Device.DeviceInfo.Manufacturer": [c["manufacturer"], "xsd:string", False],
            "Device.DeviceInfo.ManufacturerOUI": [c["oui"], "xsd:string", False],
            "Device.DeviceInfo.ProductClass": [c["product_class"], "xsd:string", False],
            "Device.DeviceInfo.SerialNumber": [self.serial, "xsd:string", False],
            "Device.DeviceInfo.HardwareVersion": ["SIM-1.0", "xsd:string", False],
            "Device.DeviceInfo.SoftwareVersion": ["1.0.0", "xsd:string", False],
            "Device.DeviceInfo.ProvisioningCode": ["", "xsd:string", rw],
            "Device.DeviceInfo.UpTime": [0, "xsd:unsignedInt", False],
            "Device.ManagementServer.URL": [acs_url, "xsd:string", rw],
            "Device.ManagementServer.Username": ["", "xsd:string", rw],
            "Device.ManagementServer.Password": ["", "xsd:string", rw],
            "Device.ManagementServer.PeriodicInformEnable": [True, "xsd:boolean", rw],
            "Device.ManagementServer.PeriodicInformInterval": [int(c["inform_interval"]), "xsd:unsignedInt", rw],
            "Device.ManagementServer.ParameterKey": ["", "xsd:string", False],
            "Device.ManagementServer.ConnectionRequestURL": [f"{cr_base}/cr/{self.serial}", "xsd:string", False],
            "Device.ManagementServer.ConnectionRequestUsername": ["", "xsd:string", rw],
            "Device.ManagementServer.ConnectionRequestPassword": ["", "xsd:string", rw],
            "Device.Cellular.InterfaceNumberOfEntries": [1, "xsd:unsignedInt", False],
            "Device.Cellular.Interface.1.Enable": [True, "xsd:boolean", rw],
            "Device.Cellular.Interface.1.Status": ["Up", "xsd:string", False],
            "Device.Cellular.Interface.1.Name": ["cellular0", "xsd:string", False],
            "Device.Cellular.Interface.1.Upstream": [True, "xsd:boolean", False],
            "Device.Cellular.Interface.1.SupportedAccessTechnologies": ["LTE,NR", "xsd:string", False],
            "Device.Cellular.Interface.1.PreferredAccessTechnology": ["Auto", "xsd:string", rw],
            "Device.Cellular.Interface.1.CurrentAccessTechnology": [c["access_technology"], "xsd:string", False],
            "Device.Cellular.Interface.1.NetworkInUse": [c["network"], "xsd:string", False],
            "Device.Cellular.Interface.1.RSSI": [0, "xsd:int", False],
            "Device.Cellular.Interface.1.RSRP": [0, "xsd:int", False],
            "Device.Cellular.Interface.1.RSRQ": [0, "xsd:int", False],
            "Device.Cellular.Interface.1.Stats.BytesSent": [0, "xsd:unsignedLong", False],
            "Device.Cellular.Interface.1.Stats.BytesReceived": [0, "xsd:unsignedLong", False],
            "Device.IP.Interface.1.Enable": [True, "xsd:boolean", rw],
            "Device.IP.Interface.1.Status": ["Up", "xsd:string", False],
            "Device.IP.Interface.1.Name": ["wwan0", "xsd:string", False],
            "Device.IP.Interface.1.IPv4Address.1.IPAddress": [self.ip, "xsd:string", False],
            "Device.IP.Interface.1.IPv4Address.1.AddressingType": ["IPCP", "xsd:string", False],
        }
        self._update_dynamic()

    # ------------------------------------------------------------ estado simulado
    @staticmethod
    def _new_ip() -> str:
        # Faixa de CGNAT (RFC 6598), como observado no teste de campo
        return f"100.{random.randint(64, 127)}.{random.randint(0, 255)}.{random.randint(1, 254)}"

    def _update_dynamic(self):
        rsrp = self.override.get("rsrp")
        rsrq = self.override.get("rsrq")
        if rsrp is None:
            rsrp = self.base_rsrp + random.randint(-self.jitter, self.jitter)
        if rsrq is None:
            j = 1 if self.jitter else 0  # RSRQ varia ±1 dB quando há variação de RSRP
            rsrq = self.base_rsrq + random.randint(-j, j)
        rsrp, rsrq = max(-140, min(-44, int(rsrp))), max(-20, min(-3, int(rsrq)))
        # RSRQ = N.RSRP/RSSI (TR-181; TS 38.215) -> RSSI = RSRP - RSRQ + 10 log10(N)
        rssi = max(-117, min(-25, round(rsrp - rsrq + 10 * math.log10(N_RB))))
        p = self.params
        p["Device.Cellular.Interface.1.RSRP"][0] = rsrp
        p["Device.Cellular.Interface.1.RSRQ"][0] = rsrq
        p["Device.Cellular.Interface.1.RSSI"][0] = rssi
        p["Device.DeviceInfo.UpTime"][0] = int(time.time() - self.boot_time)
        self.bytes_rx += random.randint(10**5, 10**7)
        self.bytes_tx += random.randint(10**4, 10**6)
        p["Device.Cellular.Interface.1.Stats.BytesReceived"][0] = self.bytes_rx
        p["Device.Cellular.Interface.1.Stats.BytesSent"][0] = self.bytes_tx
        p["Device.IP.Interface.1.IPv4Address.1.IPAddress"][0] = self.ip

    @property
    def interval(self) -> int:
        return int(self.params["Device.ManagementServer.PeriodicInformInterval"][0])

    def state(self) -> dict:
        p = self.params
        return {"id": self.id, "serial": self.serial, "powered": self.powered, "ip": self.ip,
                "rsrp": p["Device.Cellular.Interface.1.RSRP"][0], "rsrq": p["Device.Cellular.Interface.1.RSRQ"][0],
                "interval": self.interval, "sessions": self.sessions, "last_session_end": self.last_session_end,
                "override": self.override}

    # ------------------------------------------------------------ ciclo de vida
    def start(self):
        self.task = asyncio.create_task(self._loop())

    async def _loop(self):
        await asyncio.sleep(random.uniform(0, 3))  # evita que todos iniciem no mesmo instante
        while True:
            if self.powered:
                events = self.pending_events or [("2 PERIODIC", "")]
                self.pending_events = []
                self.session_task = asyncio.create_task(self._session(events))
                try:
                    await self.session_task
                except asyncio.CancelledError:
                    if not self.powered:
                        pass
                    else:
                        raise
                except Exception as e:  # ACS indisponível: tenta de novo no próximo ciclo
                    log.warning("%s: falha na sessão: %s", self.serial, e)
                    self.pending_events = self.pending_events or events
                finally:
                    self.session_task = None
            self.wakeup.clear()
            if self.pending_events and self.powered:
                continue
            try:
                await asyncio.wait_for(self.wakeup.wait(), timeout=self.interval)
            except asyncio.TimeoutError:
                pass

    async def _session(self, events):
        self._update_dynamic()
        names = ["Device.RootDataModelVersion", "Device.DeviceInfo.HardwareVersion",
                 "Device.DeviceInfo.SoftwareVersion", "Device.DeviceInfo.ProvisioningCode",
                 "Device.ManagementServer.ParameterKey", "Device.ManagementServer.ConnectionRequestURL",
                 "Device.IP.Interface.1.IPv4Address.1.IPAddress"]
        body = cwmp.inform(self.device_id, events, [(n, *self.params[n][:2]) for n in names])
        jar = aiohttp.CookieJar(unsafe=True)
        conn = aiohttp.TCPConnector(limit=1, force_close=False)
        timeout = aiohttp.ClientTimeout(total=60)
        reboot_after = None
        async with aiohttp.ClientSession(cookie_jar=jar, connector=conn, timeout=timeout) as http:
            await self._post(http, cwmp.envelope(uuid.uuid4().hex[:8], body))  # InformResponse
            payload = ""
            while True:
                req = cwmp.parse(await self._post(http, payload))
                if req is None:
                    break
                resp, action = self._handle(req)
                reboot_after = reboot_after or action
                payload = cwmp.envelope(req.id, resp)
        self.sessions += 1
        self.last_session_end = time.time()
        if reboot_after:
            asyncio.create_task(self._reboot(reboot_after))

    async def _post(self, http, payload: str) -> bytes:
        headers = {"Content-Type": 'text/xml; charset="utf-8"'} if payload else {}
        async with http.post(self.acs_url, data=payload.encode(), headers=headers) as r:
            data = await r.read()
            if r.status // 100 != 2:
                raise RuntimeError(f"HTTP {r.status}: {data[:200]!r}")
            return data if r.status != 204 else b""

    # ------------------------------------------------------------ métodos RPC
    def _expand(self, path: str) -> list[str]:
        if path == "" or path.endswith("."):
            return [n for n in self.params if n.startswith(path)]
        return [path] if path in self.params else []

    def _objects(self) -> set[str]:
        objs = set()
        for n in self.params:
            parts = n.split(".")
            for i in range(1, len(parts)):
                objs.add(".".join(parts[:i]) + ".")
        return objs

    def _handle(self, req: cwmp.Request):
        m = req.method
        if m == "GetRPCMethods":
            items = "".join(f"<string>{x}</string>" for x in cwmp.RPC_METHODS)
            return (f'<cwmp:GetRPCMethodsResponse><MethodList soap-enc:arrayType="xsd:string[{len(cwmp.RPC_METHODS)}]">'
                    f"{items}</MethodList></cwmp:GetRPCMethodsResponse>"), None
        if m == "GetParameterValues":
            self._update_dynamic()
            out = []
            for name in req.texts("string"):
                found = self._expand(name)
                if not found:
                    return cwmp.fault(9005, f"Invalid parameter name {name}"), None
                out += [(n, *self.params[n][:2]) for n in found]
            return f"<cwmp:GetParameterValuesResponse>{cwmp.param_list(out)}</cwmp:GetParameterValuesResponse>", None
        if m == "GetParameterNames":
            path = req.first("ParameterPath")
            next_level = req.first("NextLevel").strip().lower() in ("1", "true")
            entries = [(n, self.params[n][2]) for n in self.params] + [(o, False) for o in self._objects()]
            if path and not path.endswith("."):
                res = [(n, w) for n, w in entries if n == path]
            elif next_level:
                depth = path.count(".") if path else 0
                res = [(n, w) for n, w in entries if n.startswith(path) and n != path
                       and n.rstrip(".").count(".") == depth]
            else:
                res = [(n, w) for n, w in entries if n.startswith(path)]
            if not res:
                return cwmp.fault(9005, f"Invalid parameter name {path}"), None
            res.sort()
            inner = "".join(f"<ParameterInfoStruct><Name>{n}</Name><Writable>{str(w).lower()}</Writable>"
                            "</ParameterInfoStruct>" for n, w in res)
            return (f'<cwmp:GetParameterNamesResponse><ParameterList soap-enc:arrayType="cwmp:ParameterInfoStruct[{len(res)}]">'
                    f"{inner}</ParameterList></cwmp:GetParameterNamesResponse>"), None
        if m == "SetParameterValues":
            structs = [e for e in req.el.iter() if e.tag.rsplit("}", 1)[-1] == "ParameterValueStruct"]
            changes = []
            for s in structs:
                name = value = None
                for ch in s:
                    tag = ch.tag.rsplit("}", 1)[-1]
                    if tag == "Name":
                        name = ch.text or ""
                    elif tag == "Value":
                        value = ch.text or ""
                if name not in self.params:
                    return cwmp.fault(9005, f"Invalid parameter name {name}"), None
                if not self.params[name][2]:
                    return cwmp.fault(9008, f"Non-writable parameter {name}"), None
                changes.append((name, value))
            for name, value in changes:
                t = self.params[name][1]
                if t == "xsd:boolean":
                    value = value.strip().lower() in ("1", "true")
                elif t in ("xsd:int", "xsd:unsignedInt", "xsd:unsignedLong"):
                    value = int(value)
                self.params[name][0] = value
            self.params["Device.ManagementServer.ParameterKey"][0] = req.first("ParameterKey")
            return "<cwmp:SetParameterValuesResponse><Status>0</Status></cwmp:SetParameterValuesResponse>", None
        if m == "GetParameterAttributes":
            out = []
            for name in req.texts("string"):
                for n in self._expand(name):
                    out.append(f"<ParameterAttributeStruct><Name>{n}</Name><Notification>{self.notification.get(n, 0)}"
                               '</Notification><AccessList soap-enc:arrayType="xsd:string[0]"></AccessList>'
                               "</ParameterAttributeStruct>")
            return (f'<cwmp:GetParameterAttributesResponse><ParameterList soap-enc:arrayType="cwmp:ParameterAttributeStruct[{len(out)}]">'
                    f"{''.join(out)}</ParameterList></cwmp:GetParameterAttributesResponse>"), None
        if m == "SetParameterAttributes":
            for s in [e for e in req.el.iter() if e.tag.rsplit("}", 1)[-1] == "SetParameterAttributesStruct"]:
                vals = {c.tag.rsplit("}", 1)[-1]: (c.text or "") for c in s}
                if vals.get("NotificationChange", "").lower() in ("1", "true"):
                    for n in self._expand(vals.get("Name", "")):
                        self.notification[n] = int(vals.get("Notification", "0") or 0)
            return "<cwmp:SetParameterAttributesResponse></cwmp:SetParameterAttributesResponse>", None
        if m == "Reboot":
            return "<cwmp:RebootResponse></cwmp:RebootResponse>", ("reboot", req.first("CommandKey"))
        if m == "FactoryReset":
            return "<cwmp:FactoryResetResponse></cwmp:FactoryResetResponse>", ("factory", "")
        return cwmp.fault(9000, f"Method not supported: {m}"), None

    # ------------------------------------------------------------ eventos injetados
    async def _reboot(self, action):
        kind, key = action
        self.powered = False
        await asyncio.sleep(self.boot_seconds)
        self._power_on_state()
        if kind == "reboot":
            self.pending_events = [("1 BOOT", ""), ("M Reboot", key)]
        else:  # factory reset
            self.pending_events = [("0 BOOTSTRAP", ""), ("1 BOOT", "")]
        self.powered = True
        self.wakeup.set()

    def _power_on_state(self):
        self.boot_time = time.time()
        self.ip = self._new_ip()  # religar abre nova sessão PDU, como no teste de campo

    async def power(self, on: bool):
        if not on and self.powered:
            self.powered = False
            if self.session_task:
                self.session_task.cancel()
        elif on and not self.powered:
            await asyncio.sleep(self.boot_seconds)
            self._power_on_state()
            self.pending_events = [("1 BOOT", "")]
            self.powered = True
            self.wakeup.set()

    def reattach(self):
        self.ip = self._new_ip()
        self._update_dynamic()

    def connection_request(self) -> bool:
        if not self.powered:
            return False
        if not self.pending_events:
            self.pending_events = [("6 CONNECTION REQUEST", "")]
        self.wakeup.set()
        return True


# ---------------------------------------------------------------- aplicação
class Simulator:
    def __init__(self):
        self.acs_url = os.environ.get("ACS_URL", "http://127.0.0.1:7547/")
        port = int(os.environ.get("CONTROL_PORT", "8090"))
        self.port = port
        self.cr_base = f"http://{os.environ.get('CR_HOST', '127.0.0.1')}:{port}"
        with open(os.environ.get("KITS_FILE", "kits.yaml"), encoding="utf8") as f:
            cfg = yaml.safe_load(f)
        self.defaults = cfg.get("defaults", {})
        self.kits: dict[str, Kit] = {}
        for k in cfg["kits"]:
            self.add(k)

    def add(self, cfg: dict) -> Kit:
        kit = Kit(cfg, self.defaults, self.acs_url, self.cr_base)
        self.kits[kit.serial] = kit
        return kit

    def kit(self, request) -> Kit:
        k = self.kits.get(request.match_info["serial"])
        if not k:
            raise web.HTTPNotFound(text="kit não encontrado")
        return k

    async def h_list(self, request):
        return web.json_response([k.state() for k in self.kits.values()])

    async def h_create(self, request):
        body = await request.json()
        n, prefix = int(body.get("count", 1)), body.get("prefix", "SCALE")
        base = body.get("rsrp", -80)
        start = sum(1 for s in self.kits if s.startswith(prefix)) + 1
        created = []
        for i in range(start, start + n):
            kit = self.add({"id": f"{prefix}-{i:03d}", "serial": f"{prefix}{i:04d}", "team": "Teste de escala",
                            "location": "Simulado", "rsrp": base, "rsrq": -12})
            kit.start()
            created.append({"serial": kit.serial, "created_at": time.time()})
        return web.json_response(created)

    async def h_power(self, request):
        k, body = self.kit(request), await request.json()
        t = time.time()
        asyncio.create_task(k.power(bool(body["on"])))
        return web.json_response({"serial": k.serial, "on": bool(body["on"]), "t": t})

    async def h_signal(self, request):
        k, body = self.kit(request), await request.json()
        k.override = {key: body.get(key) for key in ("rsrp", "rsrq") if body.get(key) is not None}
        k._update_dynamic()
        return web.json_response({"serial": k.serial, "override": k.override, "t": time.time()})

    async def h_reattach(self, request):
        k = self.kit(request)
        old = k.ip
        k.reattach()
        return web.json_response({"serial": k.serial, "old_ip": old, "new_ip": k.ip, "t": time.time()})

    async def h_inform(self, request):
        k = self.kit(request)
        return web.json_response({"serial": k.serial, "accepted": k.connection_request(), "t": time.time()})

    async def h_cr(self, request):
        k = self.kits.get(request.match_info["serial"])
        if not k or not k.connection_request():
            raise web.HTTPServiceUnavailable()
        return web.Response(text="")

    async def run(self):
        app = web.Application()
        app.add_routes([
            web.get("/kits", self.h_list), web.post("/kits", self.h_create),
            web.post("/kits/{serial}/power", self.h_power), web.post("/kits/{serial}/signal", self.h_signal),
            web.post("/kits/{serial}/reattach", self.h_reattach), web.post("/kits/{serial}/inform", self.h_inform),
            web.get("/cr/{serial}", self.h_cr), web.post("/cr/{serial}", self.h_cr),
        ])
        runner = web.AppRunner(app)
        await runner.setup()
        await web.TCPSite(runner, "0.0.0.0", self.port).start()
        log.info("simulador com %d kits; ACS %s; controle na porta %d", len(self.kits), self.acs_url, self.port)
        for k in self.kits.values():
            k.start()
        await asyncio.Event().wait()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    asyncio.run(Simulator().run())
